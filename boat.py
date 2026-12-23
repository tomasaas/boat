"""The boat: two fixed thrusters (left/right) with differential steering.

    boat = Boat(load_config())
    boat.drive(surge=1, yaw=0)   # surge: +1 forward / -1 back, yaw: +1 starboard / -1 port
    boat.status()
    boat.close()
"""
import json
import logging
import os

from camera import RESOLUTIONS, max_fps
from dshot import SIMULATED, Esc
from gps import BAUDS
from ipcamera import IP_RESOLUTIONS, clean_host, ip_max_fps

try:
    from gpiozero import OutputDevice  # preinstalled on Raspberry Pi OS
except ImportError:
    OutputDevice = None

log = logging.getLogger("boat")

RELAYS = ("relay1", "relay2", "relay3")
CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
DEFAULT_CONFIG = {
    "speed": 0.3,  # throttle while a key is held (0..1)
    "turn": 0.5,   # how much yaw adds/subtracts per side (0..1)
    "poles": 14,   # motor magnets, used to turn eRPM into RPM
    "left": {"gpio": 18, "reverse": False},
    "right": {"gpio": 19, "reverse": False},
    # Relay IN pins, high = on. All are held off at start. enabled: False = can't be turned on,
    # e.g. while the light is taken off the boat.
    "relay1": {"gpio": 17, "name": "Relé 1", "enabled": True},
    "relay2": {"gpio": 27, "name": "Relé 2", "enabled": True},
    "relay3": {"gpio": 22, "name": "Relé 3", "enabled": True},
    # on: off = no video over 4G. height: a key of RESOLUTIONS. The bitrate follows from height
    # and fps (camera.kbps). device: "" = the first USB camera.
    "camera": {"on": True, "height": 480, "fps": 15, "device": ""},
    # The IP camera on ethernet, beside the USB camera. height: a key of IP_RESOLUTIONS. user and password
    # are the camera's own (blank password from the factory). host "test" = test pattern.
    "ipcamera": {"on": True, "height": 448, "fps": 15, "host": "192.168.1.10", "user": "admin", "password": ""},
    # Matek M10Q-5883: GNSS on UART0 (fixed pins GPIO14/15), NMEA at 9600 baud from the factory.
    "gps": {"enabled": True, "port": "/dev/ttyAMA0", "baud": 9600},
    # Its QMC5883L on I2C bus 1. declination: east positive. mount: from the arrow on the module to the
    # bow, clockwise. mirror: heading turns the wrong way. cal_*: hard-iron offsets in raw counts (Kalibrer).
    "compass": {"enabled": True, "declination": 0.0, "mount": 0.0, "mirror": False, "cal_x": 0, "cal_y": 0, "cal_z": 0},
}


def mix(surge, yaw, speed, turn):
    """Differential thrust -> (left, right) throttle in -speed..speed.

    Left ahead of right turns the bow to starboard, whether moving forward or back.
    If a side would exceed 1, both are scaled down so the turn keeps its shape.
    """
    left = surge + turn * yaw
    right = surge - turn * yaw
    biggest = max(1.0, abs(left), abs(right))
    return speed * left / biggest, speed * right / biggest


def clean_config(cfg):
    """Fill in defaults and coerce types, so a bad form value can't crash the motors."""
    def side(name):
        s = cfg.get(name, {})
        return {"gpio": int(s.get("gpio", DEFAULT_CONFIG[name]["gpio"])),
                "reverse": bool(s.get("reverse", False))}

    def relay(key):
        r, d = cfg.get(key, {}), DEFAULT_CONFIG[key]
        return {"gpio": int(r.get("gpio", d["gpio"])),
                "name": str(r.get("name", "")).strip()[:20] or d["name"],
                "enabled": bool(r.get("enabled", d["enabled"]))}

    def camera():
        c, d = cfg.get("camera", {}), DEFAULT_CONFIG["camera"]
        height = int(c.get("height", d["height"]))
        if height not in RESOLUTIONS:
            height = d["height"]
        return {"on": bool(c.get("on", d["on"])),
                "height": height,
                "fps": max(1, min(max_fps(height), int(c.get("fps", d["fps"])))),
                "device": str(c.get("device", d["device"])).strip()}

    def ipcamera():
        c, d = cfg.get("ipcamera", {}), DEFAULT_CONFIG["ipcamera"]
        height = int(c.get("height", d["height"]))
        if height not in IP_RESOLUTIONS:
            height = d["height"]
        return {"on": bool(c.get("on", d["on"])),
                "height": height,
                "fps": max(1, min(ip_max_fps(height), int(c.get("fps", d["fps"])))),
                "host": clean_host(c.get("host", "")) or d["host"],
                "user": "".join(str(c.get("user", d["user"])).split()),
                "password": "".join(str(c.get("password", d["password"])).split())}

    def gps():
        g, d = cfg.get("gps", {}), DEFAULT_CONFIG["gps"]
        port, baud = str(g.get("port", d["port"])).strip(), int(g.get("baud", d["baud"]))
        return {"enabled": bool(g.get("enabled", d["enabled"])),
                "port": port if port.startswith("/dev/") else d["port"],
                "baud": baud if baud in BAUDS else d["baud"]}

    def compass():
        c, d = cfg.get("compass", {}), DEFAULT_CONFIG["compass"]
        return {"enabled": bool(c.get("enabled", d["enabled"])),
                "declination": max(-90.0, min(90.0, float(c.get("declination", d["declination"])))),
                "mount": float(c.get("mount", d["mount"])) % 360,
                "mirror": bool(c.get("mirror", d["mirror"])),
                **{k: int(c.get(k, d[k])) for k in ("cal_x", "cal_y", "cal_z")}}
    return {
        "speed": max(0.0, min(1.0, float(cfg.get("speed", DEFAULT_CONFIG["speed"])))),
        "turn": max(0.0, min(1.0, float(cfg.get("turn", DEFAULT_CONFIG["turn"])))),
        "poles": max(2, int(cfg.get("poles", DEFAULT_CONFIG["poles"]))),
        "left": side("left"),
        "right": side("right"),
        **{key: relay(key) for key in RELAYS},
        "camera": camera(),
        "ipcamera": ipcamera(),
        "gps": gps(),
        "compass": compass(),
    }


def load_config():
    if not os.path.exists(CONFIG_FILE):
        return clean_config({})
    with open(CONFIG_FILE, encoding="utf-8") as f:
        return clean_config(json.load(f))


def save_config(cfg):
    with open(CONFIG_FILE, "w") as f:
        json.dump(cfg, f, indent=2)


class Boat:
    def __init__(self, config):
        self.config = config
        self.left = Esc(config["left"]["gpio"], config["poles"], config["left"]["reverse"])
        self.right = Esc(config["right"]["gpio"], config["poles"], config["right"]["reverse"])
        # Disabled relays are claimed too, so their pin is held low instead of floating.
        self.relays = dict.fromkeys(RELAYS)  # None = simulated: no gpiozero, or the pin couldn't be claimed
        self.relay_on = dict.fromkeys(RELAYS, False)
        for key in RELAYS if OutputDevice and not SIMULATED else ():
            try:
                self.relays[key] = OutputDevice(config[key]["gpio"], initial_value=False)
            except Exception as e:
                log.warning("%s on GPIO%d not available: %s", key, config[key]["gpio"], e)

    def set_relay(self, key, on):
        """False for an unknown or disabled relay, which stays off."""
        if key not in RELAYS or not self.config[key]["enabled"]:
            return False
        self.relay_on[key] = bool(on)
        if self.relays[key]:
            self.relays[key].value = self.relay_on[key]
        return True

    def drive(self, surge, yaw):
        self.left.throttle, self.right.throttle = mix(surge, yaw, self.config["speed"], self.config["turn"])

    def stop(self):
        self.drive(0, 0)

    def status(self):
        return {
            "simulated": SIMULATED,
            "left": {"throttle": self.left.throttle, "rpm": self.left.rpm},
            "right": {"throttle": self.right.throttle, "rpm": self.right.rpm},
            "relays": {key: {"name": self.config[key]["name"], "enabled": self.config[key]["enabled"],
                             "on": self.relay_on[key]} for key in RELAYS},
        }

    def close(self):
        self.left.close()
        self.right.close()
        for relay in self.relays.values():
            if relay:
                relay.close()
