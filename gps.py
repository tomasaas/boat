"""GPS and compass: Matek M10Q-5883 (u-blox SAM-M10Q GNSS on UART0, QMC5883L compass on I2C bus 1).

    gps = Gps(config["gps"]);  compass = Compass(config["compass"])
    gps.status(), compass.status()   # latest readings, how many have arrived and when the last did
    gps.close();  compass.close()

Each reads in its own thread and opens its device again every RETRY s while it is missing, so the
module can be plugged in while the app runs. Standard library only (termios, ioctl): no pyserial or
smbus. Off the Pi the status says it only works there.  python gps.py  checks the NMEA parser.
"""
import errno
import math
import os
import struct
import threading
import time

try:
    import fcntl
    import termios
    import tty
except ImportError:  # Windows
    termios = None

RETRY = 2          # s between attempts to open a missing device
QUIET = 3          # s without data before the status says so
BAUDS = (9600, 38400, 57600, 115200, 230400)  # 9600 from the factory
I2C_BUS = 1        # GPIO2 (SDA) and GPIO3 (SCL)
QMC_ADDR = 0x0D
I2C_SLAVE = 0x0703  # ioctl: talk to this address on /dev/i2c-N
COMPASS_HZ = 10
LSB_PER_UT = 30     # QMC5883L at ±8 G: 3000 LSB per gauss, 1 G = 100 µT
FIX = {"1": "Ingen", "2": "2D", "3": "3D"}  # GSA fix type


def parse_nmea(line):
    """b'$GNRMC,...*hh' -> ('GNRMC', [fields]), or None if it isn't NMEA or the checksum is wrong."""
    line = line.strip()
    if not line.startswith(b"$") or line[-3:-2] != b"*":
        return None
    check = 0
    for c in line[1:-3]:
        check ^= c
    try:
        if check != int(line[-2:], 16):
            return None
    except ValueError:
        return None
    fields = line[1:-3].decode("ascii", "replace").split(",")
    return fields[0], fields[1:]


def coord(value, hemisphere):
    """'4807.038', 'N' -> 48.1173 degrees, negative south and west. None without a fix."""
    if not value:
        return None
    dot = value.index(".")
    deg = int(value[:dot - 2]) + float(value[dot - 2:]) / 60
    return round(-deg if hemisphere in ("S", "W") else deg, 7)


def num(value):
    return float(value) if value else None


def heading(x, y, cfg):
    """Raw field -> heading in degrees (0 north, 90 east), with the calibration, mounting angle and
    declination from the config. Assumes the module lies level: it has no tilt sensor."""
    h = math.degrees(math.atan2(y - cfg["cal_y"], x - cfg["cal_x"]))
    if cfg["mirror"]:
        h = -h
    return round((h + cfg["mount"] + cfg["declination"]) % 360, 1)


def open_error(path, e, what):
    if e.errno == errno.ENOENT:
        return f"{path} finnes ikke. Slå på {what} i raspi-config og start Pi-en på nytt."
    if e.errno == errno.EACCES:
        return f"Ingen tilgang til {path}. Legg brukeren i gruppa {'dialout' if 'tty' in path else 'i2c'}."
    return f"{path}: {e.strerror}"


class _Sensor:
    """A thread that reads one device. Subclasses fill self.data and call self.got() per reading."""

    def __init__(self, config):
        self.config = config
        self.error = None if termios else "Virker bare på Pi-en (Linux)."
        self.count, self.time, self.last = 0, None, None  # readings, wall clock and monotonic of the last
        self.data = {}
        self.stop = threading.Event()
        self.thread = None
        if config["enabled"] and termios:
            self.thread = threading.Thread(target=self.run, daemon=True)
            self.thread.start()

    def got(self):
        self.count += 1
        self.time, self.last = time.time(), time.monotonic()

    def status(self):
        return dict(self.data, enabled=self.config["enabled"], error=self.error, count=self.count, time=self.time,
                    age=None if self.last is None else round(time.monotonic() - self.last, 1))

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join(2)  # so the next instance doesn't share the device with this one


class Gps(_Sensor):
    def __init__(self, config):
        self.opened = None   # monotonic when the port was opened, None while closed
        self.byte_at = 0.0   # monotonic of the last byte, valid or not
        self.in_view = {}    # talker (GP, GL, GA, GB) -> satellites in view
        super().__init__(config)
        self.data = {"fix": None, "lat": None, "lon": None, "alt": None, "sats_used": None, "sats_view": None,
                     "hdop": None, "speed_kn": None, "course": None, "utc": None}

    def run(self):
        port = self.config["port"]
        while not self.stop.is_set():
            try:
                fd = os.open(port, os.O_RDONLY | os.O_NOCTTY)
            except OSError as e:
                self.error = open_error(port, e, "Serial Port (hardware: Ja)")
                self.stop.wait(RETRY)
                continue
            try:
                tty.setraw(fd)
                attrs = termios.tcgetattr(fd)
                attrs[4] = attrs[5] = getattr(termios, f"B{self.config['baud']}")
                attrs[6][termios.VMIN], attrs[6][termios.VTIME] = 0, 5  # read() gives up after 0.5 s, so stop is seen
                termios.tcsetattr(fd, termios.TCSANOW, attrs)
                self.error, self.opened, buf = None, time.monotonic(), b""
                while not self.stop.is_set():
                    chunk = os.read(fd, 512)
                    if not chunk:
                        continue
                    self.byte_at = time.monotonic()
                    *lines, buf = (buf + chunk).split(b"\n")
                    buf = buf[-200:]  # a wrong baud rate gives noise without newlines
                    for line in lines:
                        self.handle(line)
            except OSError as e:
                self.error = f"{port}: {e.strerror}"
            finally:
                self.opened = None
                os.close(fd)
            self.stop.wait(RETRY)

    def handle(self, line):
        parsed = parse_nmea(line)
        if not parsed:
            return
        name, f = parsed
        try:
            self.update(name[:2], name[2:], f)
        except (ValueError, IndexError):
            return  # a sentence from another NMEA version; skip it
        self.got()

    def update(self, talker, kind, f):
        d = self.data
        if kind == "GGA":
            d["lat"], d["lon"] = coord(f[1], f[2]), coord(f[3], f[4])
            d["sats_used"], d["hdop"], d["alt"] = int(f[6] or 0), num(f[7]), num(f[8])
        elif kind == "RMC":
            d["speed_kn"], d["course"] = num(f[6]), num(f[7])
            t, day = f[0], f[8]
            if t and day:  # shortcut: assumes 20yy, fine until 2100
                d["utc"] = f"20{day[4:6]}-{day[2:4]}-{day[0:2]} {t[0:2]}:{t[2:4]}:{t[4:6]}"
        elif kind == "GSA":
            d["fix"] = FIX.get(f[1], "Ingen")
        elif kind == "GSV":
            self.in_view[talker] = int(f[2] or 0)
            d["sats_view"] = sum(self.in_view.values())

    def status(self):
        s = super().status()
        if self.opened and not s["error"]:
            now = time.monotonic()
            if now - max(self.opened, self.byte_at) > QUIET:
                s["error"] = "Ingen tegn fra GPS-en. Sjekk at TX på GPS-en går til RXD, og at den har 5 V."
            elif now - max(self.opened, self.last or 0) > QUIET:
                s["error"] = f"Mottar tegn, men ingen gyldige NMEA-setninger. Feil baudrate ({self.config['baud']})?"
        return s


class Compass(_Sensor):
    def __init__(self, config):
        super().__init__(config)
        self.data = {"x": None, "y": None, "z": None, "heading": None, "field_ut": None, "overflow": False}

    def run(self):
        path = f"/dev/i2c-{I2C_BUS}"
        while not self.stop.is_set():
            try:
                fd = os.open(path, os.O_RDWR)
            except OSError as e:
                self.error = open_error(path, e, "I2C")
                self.stop.wait(RETRY)
                continue
            try:
                fcntl.ioctl(fd, I2C_SLAVE, QMC_ADDR)
                os.write(fd, bytes([0x0B, 0x01]))  # SET/RESET period, as the datasheet asks
                os.write(fd, bytes([0x09, 0x15]))  # continuous, 50 Hz, ±8 G, oversampling 512
                self.error = None
                while not self.stop.wait(1 / COMPASS_HZ):
                    os.write(fd, b"\x00")
                    x, y, z, st = struct.unpack("<hhhB", os.read(fd, 7))  # X, Y, Z little endian, then status
                    self.reading(x, y, z, bool(st & 0x02))
            except OSError as e:
                self.error = (f"Ingen svar fra kompasset på I2C 0x{QMC_ADDR:02x}. Sjekk SDA og SCL."
                              if e.errno in (errno.EREMOTEIO, errno.EIO, errno.ENXIO) else f"{path}: {e.strerror}")
            finally:
                os.close(fd)
            self.stop.wait(RETRY)

    def reading(self, x, y, z, overflow):
        c = self.config
        field = math.sqrt((x - c["cal_x"]) ** 2 + (y - c["cal_y"]) ** 2 + (z - c["cal_z"]) ** 2) / LSB_PER_UT
        self.data = {"x": x, "y": y, "z": z, "heading": heading(x, y, c), "field_ut": round(field, 1),
                     "overflow": overflow}
        self.got()


if __name__ == "__main__":  # self-check of the parser, with the classic NMEA examples
    name, f = parse_nmea(b"$GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,*47\r")
    assert name == "GPGGA" and coord(f[1], f[2]) == 48.1173 and coord(f[3], f[4]) == 11.5166667, f
    assert parse_nmea(b"$GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,*48") is None
    assert parse_nmea(b"noise\xff*zz") is None and coord("5957.000", "S") == -59.95
    g = Gps({"enabled": False, "port": "", "baud": 9600})
    for s in (b"$GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,*47",
              b"$GPRMC,123519,A,4807.038,N,01131.000,E,022.4,084.4,230394,003.1,W*6A"):
        g.handle(s)
    st = g.status()
    assert st["count"] == 2 and st["sats_used"] == 8 and st["alt"] == 545.4 and st["speed_kn"] == 22.4, st
    assert st["utc"] == "2094-03-23 12:35:19", st
    cfg = {"cal_x": 0, "cal_y": 0, "mirror": False, "mount": 0, "declination": 0}
    assert heading(100, 0, cfg) == 0 and heading(0, 100, cfg) == 90 and heading(0, 100, dict(cfg, mirror=True)) == 270
    assert heading(100, 0, dict(cfg, mount=350, declination=15)) == 5
    print("OK")
