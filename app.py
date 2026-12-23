"""Start the boat:  python app.py   then open http://<pi-hostname>.local:8000

Listens on every network interface (ethernet and wifi, IPv4 and IPv6), so the GUI
can be opened from a PC on the same network. --host 127.0.0.1 for this machine only.

Serves index.html (tabs: Styring / Konfigurasjon / Kobling) and a tiny JSON API:
    GET  /config         current config
    POST /config         save config.json and restart the motors
    POST /drive          {"surge": -1..1, "yaw": -1..1} -> status
    POST /relay          {"relay": "relay1".."relay3", "on": true/false} -> status. 409 if disabled.
                         All off at start, and after a new config
    GET  /camera         camera status
    POST /camera         {"on": true/false}: off = no video over 4G until it's turned on again
    GET  /video          H.264 in fragmented MP4, endless, for MediaSource. 409 when the camera is off
    GET  /ipcamera, POST /ipcamera, GET /ipvideo   the same three for the IP camera
    GET  /sensors        {"gps": ..., "compass": ...}: latest readings, count and time of the last
GET /config never shows the IP camera's password. POST /config keeps every ipcamera field that's left out.
The GUI posts /drive 10 times/s. If that stops for TIMEOUT seconds, the motors stop.
Connections are kept alive (HTTP/1.1): over 4G, a new TCP connection for every /drive costs data.
"""
import argparse
import json
import logging
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from boat import Boat, clean_config, load_config, save_config
from camera import Camera, codec_of
from gps import Compass, Gps
from ipcamera import IpCamera

TIMEOUT = 0.5
INDEX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")
log = logging.getLogger("app")

boat = None
cameras = {}  # config key and path -> Camera: "camera" is USB, "ipcamera" is on ethernet
gps = compass = None
boat_lock = threading.Lock()
last_drive = 0.0  # time of the last /drive, 0 = stopped by watchdog


def public(cfg):
    """The config without the IP camera's password, for the GUI and the log."""
    return dict(cfg, ipcamera={k: v for k, v in cfg["ipcamera"].items() if k != "password"})


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # keep-alive
    timeout = 300  # close idle connections (Caddy closes its own after 2 min)

    def do_GET(self):
        if self.path == "/":
            with open(INDEX, "rb") as f:
                self.reply(f.read(), "text/html; charset=utf-8")
        elif self.path == "/config":
            self.reply_json(public(boat.config))
        elif self.path[1:] in cameras:
            self.reply_json(cameras[self.path[1:]].status())
        elif self.path == "/sensors":
            self.reply_json({"gps": gps.status(), "compass": compass.status()})
        elif self.path == "/video":
            self.stream_video(cameras["camera"])
        elif self.path == "/ipvideo":
            self.stream_video(cameras["ipcamera"])
        else:
            self.send_error(404)

    def do_POST(self):
        global boat, last_drive, gps, compass
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or "{}")
        with boat_lock:
            if self.path == "/drive":
                boat.drive(float(body["surge"]), float(body["yaw"]))
                last_drive = time.monotonic()
                self.reply_json(boat.status())
            elif self.path == "/relay":
                if not boat.set_relay(body["relay"], body["on"]):
                    return self.send_error(409, "Relay disabled")
                log.info("%s %s", body["relay"], "on" if body["on"] else "off")
                self.reply_json(boat.status())
            elif self.path[1:] in cameras:
                key = self.path[1:]
                cfg = dict(boat.config, **{key: dict(boat.config[key], on=bool(body["on"]))})
                save_config(cfg)
                log.info("%s turned %s", cameras[key].name, "on" if cfg[key]["on"] else "off")
                boat.config = cfg
                cameras[key].configure(cfg[key])
                self.reply_json(cameras[key].status())
            elif self.path == "/config":
                body.setdefault("camera", {})["on"] = boat.config["camera"]["on"]  # owned by /camera
                body["ipcamera"] = dict(boat.config["ipcamera"], **body.get("ipcamera", {}))
                body["ipcamera"]["on"] = boat.config["ipcamera"]["on"]
                cfg = clean_config(body)
                save_config(cfg)
                log.info("New config: %s", public(cfg))
                boat.close()
                boat = Boat(cfg)
                last_drive = 0.0
                for key, camera in cameras.items():
                    camera.configure(cfg[key])
                gps.close()
                compass.close()
                gps, compass = Gps(cfg["gps"]), Compass(cfg["compass"])
                self.reply_json(public(cfg))
            else:
                self.send_error(404)

    def stream_video(self, camera):
        if not camera.config["on"]:
            return self.send_error(409, "Camera is off")
        chunks = camera.subscribe()
        try:
            first = next(chunks, None)  # waits for ffmpeg to start
            if first is None:
                return self.send_error(503, "No video")
            self.close_connection = True  # no Content-Length: the stream ends when the connection does
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("X-Codec", codec_of(first))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            # Send each frame at once, and keep a backlog in Viewer, which can skip it, not in the kernel.
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            if hasattr(socket, "TCP_NOTSENT_LOWAT"):
                self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NOTSENT_LOWAT, 16384)
            self.wfile.write(first)
            for chunk in chunks:
                self.wfile.write(chunk)
        except OSError:
            pass  # the browser left, or turned the camera off
        finally:
            chunks.close()

    def reply_json(self, data):
        self.reply(json.dumps(data).encode(), "application/json")

    def reply(self, data, content_type):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass  # don't log every request (10/s)


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], ConnectionError):  # a browser that left mid keep-alive
            super().handle_error(request, client_address)

    def server_bind(self):
        if self.address_family == socket.AF_INET6:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)  # IPv4 too
        super().server_bind()


def urls(host, port):
    """Addresses the GUI can be opened on, for the startup log."""
    if host not in ("::", "0.0.0.0"):
        return [f"http://{'localhost' if host == '127.0.0.1' else host}:{port}"]
    found = [f"http://{socket.gethostname()}.local:{port}"]
    try:  # Linux: every IPv4 address on every interface
        out = subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=2)
        found += [f"http://{ip}:{port}" for ip in out.stdout.split() if out.returncode == 0 and ":" not in ip]
    except (OSError, subprocess.SubprocessError):
        pass
    return found


def watchdog():
    global last_drive
    while True:
        time.sleep(0.1)
        with boat_lock:
            if last_drive and time.monotonic() - last_drive > TIMEOUT:
                log.warning("No contact with GUI for %.1f s - stopping motors", TIMEOUT)
                boat.stop()
                last_drive = 0.0


def main():
    global boat, gps, compass
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--host", default="::", help="default: all interfaces")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--debug", action="store_true", help="log every throttle change")
    args = parser.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s: %(message)s")

    boat = Boat(load_config())
    cameras.update(camera=Camera(boat.config["camera"]), ipcamera=IpCamera(boat.config["ipcamera"]))
    gps, compass = Gps(boat.config["gps"]), Compass(boat.config["compass"])
    threading.Thread(target=watchdog, daemon=True).start()
    Server.address_family = socket.AF_INET6 if ":" in args.host else socket.AF_INET
    server = Server((args.host, args.port), Handler)
    log.info("Open %s", "  or  ".join(urls(args.host, args.port)))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for camera in cameras.values():
            camera.close()
        gps.close()
        compass.close()
        boat.close()


if __name__ == "__main__":
    main()
