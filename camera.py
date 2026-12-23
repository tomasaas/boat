"""The USB camera: H.264 video for the GUI, shared by every viewer. ipcamera.py builds on it.

    camera = Camera(load_config()["camera"])
    for chunk in camera.subscribe():   # init segment + keyframe, then one MP4 fragment per frame
        send(chunk)
    camera.configure(new_config)       # ffmpeg restarts with the new settings within 0.5 s
    camera.close()

ffmpeg runs only while the camera is on and somebody watches, and stops IDLE_STOP s after the
last viewer leaves, so no video crosses 4G unless it is shown. The Pi 5 has no H.264 encoder in
hardware, so libx264 encodes in software, at the lowest CPU priority: the motors come first.
- Nothing waits for the next frame: drop_to() instead of ffmpeg's fps filter, and FLV from ffmpeg,
  wrapped as MP4 here, because its own MP4 muxer holds each frame until the one after it arrives.
- PIXEL_BUDGET caps the fps per resolution (1440p: 15 fps), so the Pi isn't asked for too much.
- The bitrate follows from resolution and fps (kbps()), so the picture stays sharp without tuning.
- If too few frames arrive while the CPU is full, the resolution steps down one notch.
- If the Pi gets hot, the video falls back to 480p until it has cooled down.
- If ffmpeg dies, or sends nothing for STALL s, it is restarted; the motors don't notice, it's a
  separate process.
- Each camera has its own ffmpeg and its own guards, so one failing never touches the other. If the
  Pi was too slow while both ran, the resolution goes back up when the other one stops.
Without a USB camera it shows ffmpeg's test pattern (simulated). Without ffmpeg there's no video.
"""
import glob
import logging
import os
import queue
import shutil
import struct
import subprocess
import threading
import time

# Height -> size. All four are MJPEG modes of the camera, which sends 15 or 30 fps.
RESOLUTIONS = {480: (640, 480), 720: (1280, 720), 1080: (1920, 1080), 1440: (2560, 1440)}
PIXEL_BUDGET = 1920 * 1080 * 30  # pixels/s the Pi decodes and encodes with CPU to spare
BASE_KBPS = 450                  # bitrate at 480p 15 fps; the rest scales from this
IDLE_STOP = 5                    # s without viewers before ffmpeg stops
STALL = 12                       # s without a frame before ffmpeg is restarted
WINDOW = 10                      # s between fps measurements
SLOW = 0.8                       # less than this share of the frames = too slow...
BUSY = 0.15                      # ...and the CPU is to blame if less than this share was idle
HOT, COOL = 80, 70               # °C: 480p from HOT until below COOL (the Pi 5 throttles at 85)
FFMPEG = shutil.which("ffmpeg")
NICE = shutil.which("nice") if os.name == "posix" else None
log = logging.getLogger("camera")


def max_fps(height):
    """Highest fps within PIXEL_BUDGET. Over 15 means decoding all 30 frames the camera sends,
    so anything between 15 and 30 rounds down to 15."""
    w, h = RESOLUTIONS[height]
    fps = PIXEL_BUDGET // (w * h)
    return 30 if fps >= 30 else min(fps, 15)


def kbps(w, h, fps):
    """Bitrate for a sharp picture. Grows with pixels/s to the power 0.75, since bigger pictures
    compress better per pixel: 480p 15 fps 450 kbit/s, 1080p 30 fps 3170, 1440p 15 fps 2900."""
    return round(BASE_KBPS * (w * h * fps / (640 * 480 * 15)) ** 0.75)


def find_device(device=""):
    """The configured device, else the first USB camera, else None (test pattern)."""
    if device:
        return device
    found = sorted(glob.glob("/dev/v4l/by-id/*-video-index0"))
    return found[0] if found else None


def drop_to(fps):
    """Filter that drops frames down to fps at once. (The fps filter waits for the next frame first.)
    The 0.25 keeps the choice steady when the timestamps wobble and the camera sends twice the fps."""
    return f"select='isnan(prev_selected_t)+gt(floor(t*{fps}+0.25),floor(prev_selected_t*{fps}+0.25))'"


def box(kind, *parts):
    data = b"".join(parts)
    return struct.pack(">I4s", 8 + len(data), kind) + data


def full(kind, flags, *parts, version=0):
    """A box with version and flags."""
    return box(kind, struct.pack(">I", version << 24 | flags), *parts)


def mp4_init(w, h, avcc):
    """ftyp + moov: one H.264 track, times in ms, no duration (= live, which browsers buffer less)."""
    matrix = struct.pack(">9I", 0x10000, 0, 0, 0, 0x10000, 0, 0, 0, 0x40000000)
    avc1 = box(b"avc1", bytes(6), struct.pack(">H", 1), bytes(16), struct.pack(">HHII", w, h, 0x480000, 0x480000),
               bytes(4), struct.pack(">H", 1), bytes(32), struct.pack(">Hh", 24, -1), box(b"avcC", avcc))
    stbl = box(b"stbl", full(b"stsd", 0, struct.pack(">I", 1), avc1), full(b"stts", 0, bytes(4)),
               full(b"stsc", 0, bytes(4)), full(b"stsz", 0, bytes(8)), full(b"stco", 0, bytes(4)))
    minf = box(b"minf", full(b"vmhd", 1, bytes(8)),
               box(b"dinf", full(b"dref", 0, struct.pack(">I", 1), full(b"url ", 1))), stbl)
    mdia = box(b"mdia", full(b"mdhd", 0, struct.pack(">IIIIHH", 0, 0, 1000, 0, 0x55C4, 0)),
               full(b"hdlr", 0, bytes(4), b"vide", bytes(13)), minf)
    tkhd = full(b"tkhd", 3, struct.pack(">IIIII", 0, 0, 1, 0, 0), bytes(16), matrix, struct.pack(">II", w << 16, h << 16))
    mvhd = full(b"mvhd", 0, struct.pack(">IIIIIH", 0, 0, 1000, 0, 0x10000, 0x100), bytes(10), matrix, bytes(24),
                struct.pack(">I", 2))
    mvex = box(b"mvex", full(b"trex", 0, struct.pack(">5I", 1, 1, 0, 0, 0)))
    return box(b"ftyp", b"iso5", bytes(4), b"iso5iso6mp41") + box(b"moov", mvhd, box(b"trak", tkhd, mdia), mvex)


def mp4_frame(seq, ms, duration, key, frame):
    """moof + mdat with one frame."""
    def moof(offset):
        return box(b"moof", full(b"mfhd", 0, struct.pack(">I", seq)), box(
            b"traf", full(b"tfhd", 0x20000, struct.pack(">I", 1)),
            full(b"tfdt", 0, struct.pack(">Q", ms), version=1),
            full(b"trun", 0x701, struct.pack(">IIIII", 1, offset, duration, len(frame),
                                             0x2000000 if key else 0x1010000))))
    return moof(len(moof(0)) + 8) + box(b"mdat", frame)


def codec_of(init):
    """'avc1.PPCCLL' (profile, constraints, level) for MediaSource, from the avcC box."""
    i = init.find(b"avcC") + 5  # skip the box type and the version byte
    return "avc1." + init[i:i + 3].hex()


def read_temp():
    """CPU temperature in °C, or None (not a Pi)."""
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as f:
            return int(f.read()) / 1000
    except (OSError, ValueError):
        return None


def cpu_times():
    """(idle, total) CPU time since boot, or None (not Linux)."""
    try:
        with open("/proc/stat") as f:
            t = [int(x) for x in f.readline().split()[1:]]
        return t[3] + t[4], sum(t)  # idle + iowait
    except (OSError, ValueError, IndexError):
        return None


def test_pattern(w, h, rate):
    return ["-re", "-f", "lavfi", "-i", f"testsrc2=size={w}x{h}:rate={rate}"]


def halt(proc):
    proc.terminate()
    try:
        proc.wait(2)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


class Viewer:
    """One /video connection. Holds 1 s of frames; a slower connection skips ahead."""

    def __init__(self, fps):
        self.queue = queue.Queue(maxsize=max(4, fps))
        self.need_key = True  # nothing is sent until a keyframe, which goes with the init segment

    def send(self, init, fragment, key):
        if self.need_key:
            if not key:
                return
            fragment = init + fragment
        try:
            self.queue.put_nowait(fragment)
            self.need_key = False
        except queue.Full:  # 4G too slow: drop the backlog and go on from the next keyframe
            self.clear()
            self.need_key = True

    def end(self):
        self.clear()
        self.queue.put_nowait(None)

    def clear(self):
        try:
            while True:
                self.queue.get_nowait()
        except queue.Empty:
            pass


class Camera:
    name = "Camera"                  # in the log
    sizes = RESOLUTIONS
    max_fps = staticmethod(max_fps)
    all = []                         # every open camera: they share the CPU

    def __init__(self, config):
        self.config = config
        self.lock = threading.Lock()
        self.viewers = set()
        self.proc = None         # the running ffmpeg
        self.args = None         # its command line
        self.init = None         # its init segment (ftyp + moov)
        self.started = 0.0
        self.next_start = 0.0    # no start before this, if ffmpeg keeps failing
        self.last_viewer = 0.0
        self.step_down = 0       # resolution notches down because the Pi was too slow
        self.slow = None         # why, for the GUI
        self.shared = False      # another camera ran when we stepped down
        self.wanted = False      # on and watched, also while ffmpeg restarts
        self.failed = False      # ffmpeg stopped by itself, and no video since
        self.last_frame = 0.0
        self.hot = False
        self.temp = None
        self.frames = 0          # frames since the measuring window started
        self.window = 0.0        # when it started, 0 = no video yet
        self.cpu = None          # cpu_times() then
        self.actual_fps = None
        self.closed = False
        Camera.all.append(self)
        threading.Thread(target=self._supervise, daemon=True).start()

    def configure(self, config):
        """New settings (dict from clean_config). The supervisor restarts ffmpeg if needed."""
        with self.lock:
            if config != self.config:
                self.step_down, self.slow = 0, None
            self.config = config

    def subscribe(self):
        """Yields the video for one viewer: init segment + keyframe, then one fragment per frame.
        Ends when the camera is turned off or restarts with new settings. Yields nothing if the
        camera is off or not ready, or there's no ffmpeg."""
        if not (self.config["on"] and FFMPEG and self.ready()):
            return
        viewer = Viewer(self.mode()[1])
        with self.lock:
            self.viewers.add(viewer)
            self.last_viewer = time.monotonic()
        try:
            while True:
                chunk = viewer.queue.get(timeout=15)
                if chunk is None:
                    return
                yield chunk
        except queue.Empty:
            log.warning("%s: no video from ffmpeg for 15 s", self.name)
        finally:
            with self.lock:
                self.viewers.discard(viewer)

    def ready(self):
        """False = don't start ffmpeg. The USB camera always has a picture: its own or the test pattern."""
        return True

    def connected(self):
        """True if the camera is there."""
        device = find_device(self.config["device"])
        return device is not None and os.path.exists(device)

    def simulated(self):
        return find_device(self.config["device"]) is None

    def error(self):
        """Why there's no video, for the GUI, or None."""
        return "Kameraet gir ingen video." if self.failed else None

    def source(self, height, fps):
        """(description, ffmpeg input arguments, video filters) for this mode."""
        w, h = self.sizes[height]
        rate = 15 if fps <= 15 else 30  # what the camera sends
        filters = [drop_to(fps)] if fps < rate else []
        device = find_device(self.config["device"])
        if device:
            return device, ["-f", "v4l2", "-input_format", "mjpeg", "-video_size", f"{w}x{h}",
                            "-framerate", str(rate), "-i", device], filters
        return "test pattern", test_pattern(w, h, rate), filters

    def mode(self):
        """(height, fps) to send now: the config, stepped down if the Pi is too slow or too hot."""
        fps = self.config["fps"]
        if self.hot:
            return min(self.sizes), min(15, fps)
        heights = sorted(self.sizes)
        height = heights[max(0, heights.index(self.config["height"]) - self.step_down)]
        return height, min(fps, self.max_fps(height))

    def status(self):
        with self.lock:
            height, fps = self.mode()
            w, h = self.sizes[height]
            if self.hot:
                degraded = f"Pi-en er {self.temp:.0f} °C. Videoen er satt ned til {height}p til den er under {COOL} °C."
            else:
                degraded = self.slow
            return {
                "on": self.config["on"],
                "available": FFMPEG is not None,
                "simulated": self.simulated(),
                "connected": self.connected(),
                "error": self.error(),
                "running": self.proc is not None,
                "viewers": len(self.viewers),
                "width": w, "height": h, "fps": fps, "kbps": kbps(w, h, fps),
                "actual_fps": None if self.actual_fps is None else round(self.actual_fps, 1),
                "temp": self.temp,
                "degraded": degraded,
                "max_fps": {height: self.max_fps(height) for height in self.sizes},
                "sizes": self.sizes,
            }

    def close(self):
        self.closed = True
        Camera.all.remove(self)
        with self.lock:
            proc = self._stop() if self.proc else None
        if proc:
            halt(proc)

    def command(self):
        height, fps = self.mode()
        w, h = self.sizes[height]
        _, src, filters = self.source(height, fps)
        rate = kbps(w, h, fps)
        return ([NICE, "-n", "19"] if NICE else []) + [
            FFMPEG, "-hide_banner", "-loglevel", "error", "-threads", "2", *src,
            *(["-vf", ",".join(filters)] if filters else []),
            "-an", "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency", "-threads", "2",
            "-pix_fmt", "yuv420p", "-g", str(2 * fps), "-x264-params", f"fps={fps}",
            # bufsize = half a second: a keyframe can't hold up the frames behind it for longer than that
            "-b:v", f"{rate}k", "-maxrate", f"{rate}k", "-bufsize", f"{rate // 2}k", "-fps_mode", "passthrough",
            "-f", "flv", "-flvflags", "no_duration_filesize+no_metadata+no_sequence_end", "-flush_packets", "1", "-"]

    def _supervise(self):
        """Every 0.5 s: start ffmpeg when wanted, stop it when not, restart it on new settings."""
        while not self.closed:
            time.sleep(0.5)
            stopped = None
            try:
                temp = read_temp()
                with self.lock:
                    self._check_temp(temp)
                    now = time.monotonic()
                    if self.viewers:
                        self.last_viewer = now
                    self.wanted = want = (bool(FFMPEG) and self.config["on"] and self.ready()
                                          and not self.closed and now - self.last_viewer < IDLE_STOP)
                    if self.step_down and self.shared and not self._others():
                        self.step_down, self.slow = 0, None  # the CPU is ours again
                    if self.proc and (not want or self.args != self.command()):
                        stopped = self._stop()
                    elif self.proc and now - self.last_frame > STALL:
                        log.warning("%s: no frames for %d s, restarting ffmpeg", self.name, STALL)
                        self.failed, self.next_start = True, now + 2
                        stopped = self._stop()
                    elif want and not self.proc and now >= self.next_start:
                        self._start()
                    elif self.proc:
                        self._measure(now)
                if stopped:
                    halt(stopped)
            except Exception:
                log.exception("%s supervisor", self.name)

    def _others(self):
        return any(c.wanted for c in Camera.all if c is not self)

    def _start(self):
        self.args = self.command()
        height, fps = self.mode()
        log.info("%s on: %dp %d fps %d kbit/s from %s", self.name, height, fps,
                 kbps(*self.sizes[height], fps), self.source(height, fps)[0])
        self.started = self.last_frame = time.monotonic()
        self.init, self.window, self.frames, self.actual_fps = None, 0.0, 0, None
        try:
            self.proc = subprocess.Popen(self.args, stdin=subprocess.DEVNULL,
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except OSError as e:
            log.error("Can't start ffmpeg: %s", e)
            self.next_start = self.started + 10
            return
        threading.Thread(target=self._read, args=(self.proc, height, fps), daemon=True).start()
        threading.Thread(target=self._log, args=(self.proc,), daemon=True).start()

    def _stop(self):
        """Ends every viewer and returns the ffmpeg to halt() outside the lock."""
        log.info("%s off", self.name)
        proc, self.proc, self.init, self.actual_fps = self.proc, None, None, None
        for viewer in self.viewers:
            viewer.end()
        return proc

    def _read(self, proc, height, fps):
        """Reads ffmpeg's FLV, where each tag is the H.264 header or one whole frame. The header becomes
        the init segment and each frame an MP4 fragment, which goes to every viewer."""
        seq, last, duration = 0, -1, round(1000 / fps)
        out = proc.stdout
        out.read(9 + 4)  # FLV header
        while True:
            head = out.read(11)
            if len(head) < 11:
                break
            size = int.from_bytes(head[1:4], "big")
            ms = head[7] << 24 | int.from_bytes(head[4:7], "big")
            tag = out.read(size + 4)[:size]  # 4: the tag's size again
            if len(tag) < size:
                break
            if head[0] != 9 or size < 5:  # not video
                continue
            if tag[1] == 0:  # the avcC header
                with self.lock:
                    if self.proc is proc:
                        self.init = mp4_init(*self.sizes[height], tag[5:])
                        self.window, self.cpu = time.monotonic(), cpu_times()
            elif tag[1] == 1:
                key = tag[0] >> 4 == 1
                seq, last = seq + 1, max(ms, last + 1)
                fragment = mp4_frame(seq, last, duration, key, tag[5:])
                with self.lock:
                    if self.proc is proc and self.init:
                        self.frames += 1
                        self.last_frame = time.monotonic()
                        self.failed = False
                        for viewer in self.viewers:
                            viewer.send(self.init, fragment, key)
        code = proc.wait()
        with self.lock:
            if self.proc is not proc:
                return  # stopped by _supervise
            ran = time.monotonic() - self.started
            delay = 2 if ran > 10 else 10
            log.warning("%s: ffmpeg stopped (exit code %s) after %.0f s, restarting in %d s",
                        self.name, code, ran, delay)
            self.failed = True
            self._stop()
            self.next_start = time.monotonic() + delay

    def _log(self, proc):
        for line in proc.stderr:
            log.warning("%s: ffmpeg: %s", self.name, self.redact(line.decode(errors="replace").rstrip()))

    def redact(self, line):
        return line

    def _measure(self, now):
        """Every WINDOW s: fps actually sent. Too few with a full CPU = step the resolution down."""
        if not self.window or now - self.window < WINDOW:
            return
        self.actual_fps = self.frames / (now - self.window)
        cpu = cpu_times()
        busy = cpu and self.cpu and cpu[1] > self.cpu[1] and \
            (cpu[0] - self.cpu[0]) / (cpu[1] - self.cpu[1]) < BUSY
        self.frames, self.window, self.cpu = 0, now, cpu
        height, fps = self.mode()
        if self.actual_fps >= SLOW * fps:
            if not self.step_down:
                self.slow = None
        elif not busy:
            self.slow = f"Kameraet sender bare {self.actual_fps:.0f} av {fps} fps (lite lys?)."
        elif height == min(self.sizes):
            self.slow = f"Pi-en klarer bare {self.actual_fps:.0f} av {fps} fps, selv i {height}p."
        else:
            self.step_down += 1
            self.shared = self._others()
            self.slow = (f"Pi-en klarte bare {self.actual_fps:.0f} av {fps} fps i {height}p. "
                         f"Videoen er satt ned til {self.mode()[0]}p.")
            log.warning("%s: only %.1f of %d fps at %dp with the CPU full: down to %dp",
                        self.name, self.actual_fps, fps, height, self.mode()[0])

    def _check_temp(self, temp):
        self.temp = temp
        if temp is None:
            return
        if not self.hot and temp >= HOT:
            self.hot = True
            log.warning("%s: CPU at %.0f °C, video down to %dp", self.name, temp, min(self.sizes))
        elif self.hot and temp < COOL:
            self.hot = False
            log.info("%s: CPU at %.0f °C, video back to normal", self.name, temp)
