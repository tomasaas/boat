"""The IP camera (WGWK 3MP, 12 V, on ethernet): same video, guards and API as the USB camera.

    ipcamera = IpCamera(load_config()["ipcamera"])   # then as camera.Camera

ffmpeg fetches RTSP from the camera and encodes it again as H.264 at the chosen resolution, because
the camera may send H.265, which not every browser plays, at a bitrate that doesn't suit 4G.
- 448p uses the camera's small substream, which costs little CPU. The rest use the main stream.
- The camera is probed every PROBE s, so status() knows whether it's there, and it can be plugged in
  or lose power at any time. ffmpeg only runs while it answers. There's no test pattern in its place.
- host "test" gives ffmpeg's test pattern, for working on the GUI without the camera.
"""
import re
import socket
import threading
import time

from camera import PIXEL_BUDGET, Camera, drop_to, log, test_pattern

# Height -> size. 448p is the substream and 1296p the full picture of the main stream; the ones
# between are scaled down from it.
IP_RESOLUTIONS = {448: (800, 448), 720: (1280, 720), 1080: (1920, 1080), 1296: (2304, 1296)}
SUBSTREAM = 448
CAMERA_FPS = 20  # what both streams send
RTSP_PORT = 554
PROBE = 2        # s between probes, and the longest wait for an answer


def ip_max_fps(height):
    """Highest fps within PIXEL_BUDGET, and never more than the camera sends."""
    w, h = IP_RESOLUTIONS[height]
    return min(CAMERA_FPS, PIXEL_BUDGET // (w * h))


def clean_host(host):
    """An IPv4 address or host name, or "" if it's neither."""
    host = str(host).strip()
    return host if re.fullmatch(r"[A-Za-z0-9.-]+", host) else ""


class IpCamera(Camera):
    name = "IP camera"
    sizes = IP_RESOLUTIONS
    max_fps = staticmethod(ip_max_fps)

    def __init__(self, config):
        self.online = None  # answered the last probe? None = not asked yet
        super().__init__(config)
        threading.Thread(target=self._probe, daemon=True).start()

    def configure(self, config):
        with self.lock:
            if config["host"] != self.config["host"]:
                self.online = None  # until the new address answers
            if config != self.config:
                self.failed, self.next_start = False, 0.0  # e.g. the right password: try at once
        super().configure(config)

    def simulated(self):
        return self.config["host"] == "test"

    def ready(self):
        return bool(self.online) or self.simulated()

    def connected(self):
        return bool(self.online)

    def error(self):
        if not self.ready():
            return f"Får ikke kontakt med IP-kameraet på {self.config['host']}."
        if self.failed:
            return "IP-kameraet svarer, men gir ingen video. Sjekk brukernavn og passord."
        return None

    def source(self, height, fps):
        w, h = self.sizes[height]
        filters = [drop_to(fps)] if fps < CAMERA_FPS else []
        filters.append(f"scale={w}:{h}")
        if self.simulated():
            return "test pattern", test_pattern(w, h, CAMERA_FPS), filters
        c, stream = self.config, 1 if height == SUBSTREAM else 0
        url = (f"rtsp://{c['host']}:{RTSP_PORT}/user={c['user']}&password={c['password']}"
               f"&channel=1&stream={stream}.sdp?")
        # TCP: no torn pictures from lost packets. timeout (µs): ffmpeg quits if the camera goes silent.
        return f"{c['host']} stream {stream}", [
            "-rtsp_transport", "tcp", "-timeout", "5000000", "-allowed_media_types", "video",
            "-fflags", "nobuffer", "-flags", "low_delay", "-i", url], filters

    def redact(self, line):
        """ffmpeg prints the URL when it can't open it."""
        return re.sub(r"password=[^&]*", "password=***", line)

    def _probe(self):
        """Is anything listening on the RTSP port? Not asked while ffmpeg runs, which finds out itself."""
        while not self.closed:
            host = self.config["host"]
            if self.proc is None and host != "test":
                try:
                    socket.create_connection((host, RTSP_PORT), PROBE).close()
                    online = True
                except (OSError, UnicodeError):  # UnicodeError: a malformed host name
                    online = False
                with self.lock:
                    if host == self.config["host"] and online != self.online:
                        self.online = online
                        if online:
                            self.next_start = 0.0  # it has just got power or its cable: start at once
                        log.info("%s: %s %s", self.name, host, "answers" if online else "doesn't answer")
            time.sleep(PROBE)
