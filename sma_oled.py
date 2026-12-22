#!/usr/bin/env python3
"""
sma-oled: live SMA solar production on a 2.23" OLED (128x32, SSD1305, I2C).

Wiring to the Raspberry Pi header:
  VCC -> pin 1 (3.3 V), SDA -> pin 3, SCL -> pin 5, GND -> pin 9

Usage:
  sudo sma-oled scan   list what answers on the I2C bus (the OLED is 0x3c)
  sudo sma-oled test   test picture: a frame around the edge and the time
  sma-oled run         the service: pages with live data from MQTT

Settings: the OLED_ lines in /etc/sma-bridge/sma-bridge.conf
"""
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import sma_bridge  # noqa: E402  (shared settings and MQTT client)

COLS = 16
ADDRESSES = (0x3C, 0x3D)
WIRING = "VCC to pin 1, SDA to pin 3, SCL to pin 5, GND to pin 9"
FONT_PATHS = ("/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
              "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf")


# --------------------------------------------------------------------------- I2C
def open_bus():
    from smbus2 import SMBus
    for n in (1, 0):
        if os.path.exists(f"/dev/i2c-{n}"):
            return SMBus(n), n
    raise SystemExit("No I2C bus found. Run install.sh --oled and reboot the Pi.")


def answers(bus, addr):
    try:
        bus.read_byte(addr)
        return True
    except OSError:
        return False


# --------------------------------------------------------------------------- OLED
class OLED:
    """SSD1305 on I2C (control byte 0x00 = command, 0x40 = data). The controller has
    132 columns, the panel uses 128 of them, usually starting at column 4 (xoff).
    Shows two lines of 16 characters in a monospace font."""

    W, H = 128, 32

    def __init__(self, bus, addr=0x3C, contrast=128, flip=False, xoff=4, margin=11):
        from PIL import Image, ImageDraw, ImageFont
        self.Image, self.ImageDraw = Image, ImageDraw
        self.bus, self.addr, self.flip = bus, addr, flip
        self.contrast = max(0, min(255, contrast))
        self.xoff = max(0, min(4, xoff))
        self.margin = max(0, min(12, margin))
        self.on = True
        self.shown = None
        path = next((p for p in FONT_PATHS if os.path.exists(p)), None)
        if path is None:
            raise SystemExit("Font not found. Install it with: sudo apt install fonts-dejavu-core")
        for size in range(13, 7, -1):  # the biggest size that fits
            self.font = ImageFont.truetype(path, size)
            if self.font.getlength("M" * COLS) <= self.W - 2 * self.margin:
                break

    def _cmd(self, *cmds):
        for i in range(0, len(cmds), 16):
            self.bus.write_i2c_block_data(self.addr, 0x00, list(cmds[i:i + 16]))

    def _data(self, data):
        from smbus2 import i2c_msg
        self.bus.i2c_rdwr(i2c_msg.write(self.addr, [0x40] + list(data)))

    def init(self):
        time.sleep(0.05)
        self._cmd(
            0xAE,                             # display off
            0x04, 0x10,                       # column address 4 (page mode)
            0x40,                             # start line 0
            0x81, self.contrast,              # contrast
            0xA0 if self.flip else 0xA1,      # left/right
            0xA6,                             # not inverted
            0xA8, 0x1F,                       # multiplex 1/32
            0xC0 if self.flip else 0xC8,      # up/down
            0xD3, 0x00,                       # display offset 0
            0xD5, 0xF0,                       # clock divide / oscillator
            0xD8, 0x05,                       # area colour / low power off
            0xD9, 0xC2,                       # pre-charge
            0xDA, 0x12,                       # COM pins
            0xDB, 0x08,                       # VCOMH level
        )
        self._flush(self.Image.new("1", (self.W, self.H), 0))
        self._cmd(0xAF if self.on else 0xAE)
        self.shown = None

    def _flush(self, img):
        px = img.load()
        for page in range(self.H // 8):
            row = bytearray(self.W)
            for x in range(self.W):
                for bit in range(8):
                    if px[x, page * 8 + bit]:
                        row[x] |= 1 << bit
            self._cmd(0xB0 | page, self.xoff & 0x0F, 0x10 | (self.xoff >> 4))
            self._data(row)

    def power(self, on):
        if on != self.on:
            self.on = on
            self._cmd(0xAF if on else 0xAE)

    def _line(self, text, maxw):
        """One line of text, squeezed horizontally when it is wider than maxw."""
        w = max(1, int(self.font.getlength(text)) + 1)
        img = self.Image.new("L", (w, 16), 0)
        self.ImageDraw.Draw(img).text((0, 0), text, font=self.font, fill=255)
        if w > maxw:
            img = img.resize((maxw, 16), self.Image.BILINEAR)
        return img.point(lambda v: 255 if v >= 110 else 0).convert("1")

    def render(self, line1, line2, frame=False):
        img = self.Image.new("1", (self.W, self.H), 0)
        margin = 5 if frame else self.margin
        for i, text in enumerate((line1, line2)):
            text = str(text)[:14 if frame else COLS]
            img.paste(self._line(text, self.W - 2 * margin), (margin, i * 16 + (1 if frame else 0)))
        if frame:
            self.ImageDraw.Draw(img).rectangle((0, 0, self.W - 1, self.H - 1), outline=1)
        return img

    def show(self, line1, line2, frame=False):
        key = (line1, line2, frame)
        if key != self.shown:
            self._flush(self.render(line1, line2, frame))
            self.shown = key


# --------------------------------------------------------------------------- settings
def oled_settings(cfg):
    def number(key, default):
        try:
            return int((cfg.get(key) or "").strip() or default)
        except ValueError:
            print(f"{key} is not a number, using {default}", file=sys.stderr)
            return default

    addr = (cfg.get("OLED_ADDRESS") or "auto").strip().lower()
    return {
        "address": None if addr == "auto" else int(addr, 0),
        "contrast": number("OLED_CONTRAST", 128),
        "flip": (cfg.get("OLED_FLIP") or "no").strip().lower() in ("yes", "true", "on", "1"),
        "xoffset": number("OLED_XOFFSET", 4),
        "margin": number("OLED_MARGIN", 11),
        "page_seconds": max(2, number("OLED_PAGE_SECONDS", 5)),
        "on": cfg.get("OLED_ON") or "07:00",
        "off": cfg.get("OLED_OFF") or "23:00",
        "labels": sma_bridge.parse_names(cfg.get("OLED_LABELS")),
    }


def make_oled(st):
    bus, _ = open_bus()
    addr = st["address"]
    if addr is None:
        addr = next((a for a in ADDRESSES if answers(bus, a)), None)
    if addr is None:
        raise SystemExit(f"No OLED found at 0x3c or 0x3d. Check the 4 wires: {WIRING}.")
    return OLED(bus, addr, st["contrast"], st["flip"], st["xoffset"], st["margin"])


# --------------------------------------------------------------------------- pages
def num(value, decimals=0):
    return "-" if value is None else f"{value:,.{decimals}f}"


def fit(left, right):
    space = COLS - len(right)
    return (left[:max(0, space - 1)].ljust(space) + right)[:COLS]


def in_window(now, on, off):
    if on == off:
        return True
    if on < off:
        return on <= now < off
    return now >= on or now < off


class Display:
    def __init__(self, cfg):
        self.cfg = cfg
        self.st = oled_settings(cfg)
        self.lock = threading.Lock()
        self.total = {}
        self.inv = {}
        self.mqtt_ok = False

    def start_mqtt(self):
        client = sma_bridge.make_mqtt_client(self.cfg, "sma-bridge-oled")

        def on_connect(c, u, flags, rc, properties=None):
            if getattr(rc, "value", rc) == 0:
                self.mqtt_ok = True
                c.subscribe("sma-bridge/+/state")

        def on_disconnect(c, u, *args):
            self.mqtt_ok = False

        def on_message(c, u, msg):
            try:
                data = json.loads(msg.payload.decode("utf-8", "replace"))
            except ValueError:
                return
            key = msg.topic.split("/")[1]
            with self.lock:
                if key == "total":
                    self.total = data
                else:
                    self.inv[key] = data

        client.on_connect, client.on_disconnect, client.on_message = on_connect, on_disconnect, on_message
        client.connect_async(self.cfg["MQTT_HOST"], sma_bridge.cfg_int(self.cfg, "MQTT_PORT"), 60)
        client.loop_start()

    def pages(self):
        with self.lock:
            t = dict(self.total)
            inv = {k: dict(v) for k, v in self.inv.items()}
        if not self.mqtt_ok and not t:
            return [("SMA solar", "wait for MQTT...")]
        online = t.get("online") or 0
        pages = [(fit("Now", f"{num(t.get('pac'))} W"), fit("Today", f"{num(t.get('e_today'), 1)} kWh"))]
        if online:
            rows = []
            for i, sn in enumerate(sorted(inv), 1):
                label = self.st["labels"].get(sn) or f"INV{i}"
                running = inv[sn].get("online") == "ON"
                rows.append(fit(label, f"{num(inv[sn].get('pac'))} W" if running else "off"))
            for j in range(0, len(rows), 2):
                pages.append((rows[j], rows[j + 1] if j + 1 < len(rows) else ""))
        if t.get("e_total") is not None:
            pages.append(("Total", f"{num(t['e_total'])} kWh".rjust(COLS)))
        now = datetime.now().strftime("%H:%M")
        if not self.mqtt_ok:
            pages.append((fit("No MQTT", now), "last values"))
        elif not online:
            pages.append((fit("SMA off", now), "night / too dark"))
        return pages

    def run(self):
        oled = make_oled(self.st)
        oled.init()
        oled.show("SMA solar", "starting...")
        self.start_mqtt()
        page, page_time, last_init = 0, time.time(), time.time()
        while True:
            try:
                now = time.time()
                oled.power(in_window(datetime.now().strftime("%H:%M"), self.st["on"], self.st["off"]))
                if now - last_init > 3600:  # recover from glitches once an hour
                    oled.init()
                    last_init = now
                pages = self.pages()
                if now - page_time >= self.st["page_seconds"]:
                    page, page_time = page + 1, now
                page %= len(pages)
                oled.show(*pages[page])
            except OSError as exc:
                print(f"screen error: {exc}, trying again", file=sys.stderr, flush=True)
                time.sleep(5)
                try:
                    oled.init()
                except OSError:
                    pass
            time.sleep(1)


# --------------------------------------------------------------------------- main
def cmd_scan():
    bus, n = open_bus()
    found = [a for a in range(0x08, 0x78) if answers(bus, a)]
    print(f"I2C bus {n}: " + (", ".join(f"{a:#04x}" for a in found) or "nothing found"))
    if any(a in ADDRESSES for a in found):
        print("OLED found. Next: sudo sma-oled test")
        return 0
    print(f"No OLED. Check the 4 wires: {WIRING}.")
    return 1


def cmd_test():
    st = oled_settings(sma_bridge.load_config())
    subprocess.run(["systemctl", "stop", "sma-oled"], check=False)
    oled = make_oled(st)
    oled.init()
    oled.show("OLED test", datetime.now().strftime("%H:%M:%S"), frame=True)
    print("Test picture sent: a frame around the edge with 'OLED test' and the time.\n"
          "  Frame cut off left or right? Set OLED_XOFFSET to 0 or 2\n"
          "  Upside down? Set OLED_FLIP=yes\n"
          "  All good? sudo systemctl start sma-oled")
    return 0


def main(argv):
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd == "scan":
        return cmd_scan()
    if cmd == "test":
        return cmd_test()
    if cmd == "run":
        return Display(sma_bridge.load_config()).run()
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
