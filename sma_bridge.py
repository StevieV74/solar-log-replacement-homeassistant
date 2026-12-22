#!/usr/bin/env python3
"""
sma-bridge: SMA Sunny Boy (RS485 / YASDI) -> Home Assistant via MQTT.

Subcommands
  run              Home Assistant bridge: reads the yasdi2mqtt messages, publishes
                   MQTT discovery, normalised states, 0 W at night and totals
  exec-yasdi2mqtt  write the yasdi2mqtt settings and start it (used by systemd)
  status           short human readable status

Settings: /etc/sma-bridge/sma-bridge.conf
"""
import glob
import json
import os
import re
import signal
import sys
import threading
import time
from datetime import datetime

CONF_PATH = os.environ.get("SMA_BRIDGE_CONF", "/etc/sma-bridge/sma-bridge.conf")
RUN_DIR = os.environ.get("SMA_BRIDGE_RUN", "/run/sma-bridge")
STATE_PATH = os.environ.get("SMA_BRIDGE_STATE", "/var/lib/sma-bridge/state.json")

DEFAULTS = {
    "MQTT_HOST": "homeassistant.local",
    "MQTT_PORT": "1883",
    "MQTT_USER": "",
    "MQTT_PASSWORD": "",
    "INVERTER_COUNT": "1",
    "UPDATE_INTERVAL": "30",
    "SERIAL_DEVICE": "auto",
    "TOPIC_PREFIX": "sma",
    "DISCOVERY_PREFIX": "homeassistant",
    "INVERTER_NAMES": "",
    "OFFLINE_AFTER": "180",
}


# --------------------------------------------------------------------------- config
def load_config(path=CONF_PATH):
    cfg = dict(DEFAULTS)
    try:
        with open(path, "r", encoding="utf-8-sig", errors="replace") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                val = val.strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
                    val = val[1:-1]
                cfg[key.strip().upper()] = val
    except FileNotFoundError:
        print(f"WARNING: settings not found: {path}", file=sys.stderr)
    except PermissionError:
        raise SystemExit(f"No permission to read {path}. Use sudo.")
    return cfg


def cfg_int(cfg, key):
    try:
        return int(str(cfg.get(key, DEFAULTS.get(key, "0"))).strip())
    except ValueError:
        return int(DEFAULTS[key])


def parse_names(text):
    """'1234567890:SB 3300, 1234567891:SB 1700' -> {'1234567890': 'SB 3300', ...}"""
    names = {}
    for part in (text or "").split(","):
        if ":" in part:
            sn, name = part.split(":", 1)
            if sn.strip() and name.strip():
                names[sn.strip()] = name.strip()
    return names


def resolve_serial(cfg):
    # YASDI stores the port name in a 30-byte buffer (driver/serial_posix.h: cPort[30]),
    # so long /dev/serial/by-id/... names get truncated. Always hand it the short
    # real device name (e.g. /dev/ttyUSB0).
    dev = (cfg.get("SERIAL_DEVICE") or "auto").strip()
    if dev and dev.lower() != "auto":
        return os.path.realpath(dev) if os.path.exists(dev) else dev
    candidates = sorted(glob.glob("/dev/serial/by-id/*"))
    candidates += [d for d in ("/dev/ttyUSB0", "/dev/ttyACM0") if os.path.exists(d)]
    return os.path.realpath(candidates[0]) if candidates else "/dev/ttyUSB0"


def yasdi_env(cfg):
    """Write yasdi.ini and return the environment variables for yasdi2mqtt."""
    os.makedirs(RUN_DIR, exist_ok=True)
    serial = resolve_serial(cfg)
    ini_path = os.path.join(RUN_DIR, "yasdi.ini")
    with open(ini_path, "w") as fh:
        fh.write("[DriverModules]\n"
                 "Driver0=yasdi_drv_serial\n\n"
                 "[COM1]\n"
                 f"Device={serial}\n"
                 "Media=RS485\n"
                 "Baudrate=1200\n"
                 "Protocol=SMANet\n")
    env = {
        "YASDI_CONFIG": ini_path,
        "YASDI_MAX_DEVICE_COUNT": str(max(1, cfg_int(cfg, "INVERTER_COUNT"))),
        "YASDI_UPDATE_INTERVAL": str(max(15, cfg_int(cfg, "UPDATE_INTERVAL"))),
        "MQTT_TOPIC_PREFIX": cfg["TOPIC_PREFIX"],
        "MQTT_SERVER": cfg["MQTT_HOST"],
        "MQTT_PORT": str(cfg_int(cfg, "MQTT_PORT")),
        "MQTT_CLIENT_ID": "sma-bridge-yasdi2mqtt",
        "MQTT_QOS_LEVEL": "1",
        "LOG_LEVEL": "2",
    }
    # yasdi2mqtt only uses credentials when both are set
    if cfg.get("MQTT_USER") and cfg.get("MQTT_PASSWORD"):
        env["MQTT_USER"] = cfg["MQTT_USER"]
        env["MQTT_PASSWORD"] = cfg["MQTT_PASSWORD"]
    print(f"sma-bridge: serial port {serial}, MQTT {cfg['MQTT_HOST']}:{env['MQTT_PORT']}, "
          f"{env['YASDI_MAX_DEVICE_COUNT']} inverter(s)", flush=True)
    return env


# --------------------------------------------------------------------------- sensors
# YASDI channel -> (name, unit, device_class, state_class, enabled, icon, precision)
# The channel names come from the inverter itself and are German.
KNOWN = {
    "Pac": ("Power", "W", "power", "measurement", True, None, 0),
    "E-Total": ("Energy total", "kWh", "energy", "total_increasing", True, None, 2),
    "Status": ("Status", None, None, None, True, "mdi:solar-power", None),
    "Fehler": ("Error code", None, None, None, True, "mdi:alert-circle-outline", None),
    "Uac": ("Grid voltage", "V", "voltage", "measurement", True, None, 0),
    "Upv-Ist": ("PV voltage", "V", "voltage", "measurement", True, None, 0),
    "Fac": ("Grid frequency", "Hz", "frequency", "measurement", False, None, 2),
    "Iac": ("AC current", "mA", "current", "measurement", False, None, 0),
    "Iac-Ist": ("AC current", "mA", "current", "measurement", False, None, 0),
    "Upv-Soll": ("PV voltage target", "V", "voltage", "measurement", False, None, 0),
    "PPV": ("DC power", "W", "power", "measurement", False, None, 0),
    "Ppv": ("DC power", "W", "power", "measurement", False, None, 0),
    "Ipv": ("PV current", None, None, "measurement", False, "mdi:current-dc", None),
    "Zac": ("Grid impedance", "Ω", None, "measurement", False, "mdi:omega", 3),
    "Riso": ("Insulation resistance", "kΩ", None, "measurement", False, "mdi:omega", 0),
    "dI": ("Leakage current", "mA", "current", "measurement", False, None, 0),
    "h-Total": ("Operating hours", "h", "duration", "total_increasing", False, None, 0),
    "h-On": ("Hours switched on", "h", "duration", "total_increasing", False, None, 0),
    "Netz-Ein": ("Grid connections", None, None, "total_increasing", False, "mdi:counter", None),
    "E-Total DC": ("DC energy total", "kWh", "energy", "total_increasing", False, None, 2),
    "Temperatur": ("Temperature", "°C", "temperature", "measurement", False, None, 1),
}
SKIP = {"Seriennummer"}
E_TODAY = ("Energy today", "kWh", "energy", "total_increasing", True, None, 2)
ORIGIN = {"name": "sma-bridge"}


def slug(name):
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") or "x"


def to_number(val):
    if isinstance(val, (int, float)):
        return float(val)
    try:
        return float(str(val).replace(",", "."))
    except (TypeError, ValueError):
        return None


def make_mqtt_client(cfg, client_id):
    import paho.mqtt.client as mqtt
    try:
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id)
    except AttributeError:  # paho-mqtt < 2.0
        client = mqtt.Client(client_id=client_id)
    if cfg.get("MQTT_USER"):
        client.username_pw_set(cfg["MQTT_USER"], cfg.get("MQTT_PASSWORD") or None)
    client.reconnect_delay_set(5, 60)
    return client


# --------------------------------------------------------------------------- bridge
class Bridge:
    def __init__(self, cfg, client=None):
        self.cfg = cfg
        self.prefix = cfg["TOPIC_PREFIX"].strip("/")
        self.disc = cfg["DISCOVERY_PREFIX"].strip("/")
        self.base = "sma-bridge"
        self.avail = f"{self.base}/status"
        self.expected = max(1, cfg_int(cfg, "INVERTER_COUNT"))
        self.offline_after = max(cfg_int(cfg, "OFFLINE_AFTER"), 4 * cfg_int(cfg, "UPDATE_INTERVAL"))
        self.names = parse_names(cfg.get("INVERTER_NAMES"))
        self.lock = threading.RLock()
        self.inv = {}           # sn -> dict(e_total, day, day_start, last_seen, raw, keys)
        self.announced = set()  # (sn, key)
        self.total_announced = False
        self.last_save = 0
        self.connected = False
        self.load_state()
        self.client = client or make_mqtt_client(cfg, "sma-bridge-ha")
        self.client.will_set(self.avail, "offline", qos=1, retain=True)
        self.client.on_connect = self.on_connect
        self.client.on_disconnect = self.on_disconnect
        self.client.on_message = self.on_message

    # ---- remember meter readings over a restart
    def load_state(self):
        try:
            with open(STATE_PATH) as fh:
                data = json.load(fh)
            for sn, st in data.get("inverters", {}).items():
                self.inv[sn] = {
                    "e_total": st.get("e_total"),
                    "day": st.get("day"),
                    "day_start": st.get("day_start"),
                    "last_seen": 0,
                    "raw": {},
                    "keys": list(st.get("keys", [])),
                }
        except (FileNotFoundError, ValueError):
            pass

    def save_state(self, force=False):
        now = time.time()
        if not force and now - self.last_save < 600:  # spare the SD card
            return
        data = {"inverters": {
            sn: {k: st[k] for k in ("e_total", "day", "day_start", "keys")}
            for sn, st in self.inv.items()}}
        try:
            os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
            tmp = STATE_PATH + ".tmp"
            with open(tmp, "w") as fh:
                json.dump(data, fh)
            os.replace(tmp, STATE_PATH)
            self.last_save = now
        except OSError as exc:
            print(f"cannot save the state: {exc}", file=sys.stderr)

    # ---- mqtt
    def pub(self, topic, payload):
        if not isinstance(payload, str):
            payload = json.dumps(payload, ensure_ascii=False)
        self.client.publish(topic, payload, qos=1, retain=True)

    def announce_all(self):
        with self.lock:
            self.announced.clear()
            self.total_announced = False
            self.announce_total()
            for sn in list(self.inv):
                self.announce_inverter(sn)
            self.publish_all()

    def on_connect(self, client, userdata, flags, rc, properties=None):
        if getattr(rc, "value", rc) != 0:
            print(f"MQTT connection refused: {rc} (check MQTT_USER and MQTT_PASSWORD)",
                  file=sys.stderr, flush=True)
            return
        print("MQTT connected", flush=True)
        self.connected = True
        client.subscribe(f"{self.prefix}/+", qos=1)
        client.subscribe(f"{self.disc}/status", qos=1)
        self.pub(self.avail, "online")
        self.announce_all()

    def on_disconnect(self, client, userdata, *args):
        self.connected = False
        print("MQTT connection lost, trying again...", file=sys.stderr, flush=True)

    def on_message(self, client, userdata, msg):
        payload = msg.payload.decode("utf-8", errors="replace")
        if msg.topic == f"{self.disc}/status":
            if payload.strip().lower() == "online":  # Home Assistant restarted
                self.announce_all()
            return
        try:
            data = json.loads(payload)
        except ValueError:
            return
        if isinstance(data, dict) and "values" in data:
            self.handle_reading(data)

    # ---- data handling
    def today(self):
        return datetime.now().strftime("%Y-%m-%d")

    def handle_reading(self, data):
        sn = str(data.get("sn") or "").strip()
        values = data.get("values") or {}
        if not sn or sn == "0" or not isinstance(values, dict):
            return
        with self.lock:
            st = self.inv.setdefault(sn, {"e_total": None, "day": None, "day_start": None,
                                          "last_seen": 0, "raw": {}, "keys": []})
            st["raw"] = {k: v for k, v in values.items() if k not in SKIP}
            st["last_seen"] = time.time()
            for k in st["raw"]:
                if k not in st["keys"]:
                    st["keys"].append(k)
            et = to_number(values.get("E-Total"))
            if et is not None and et > 0:
                if st["e_total"] is not None and et < st["e_total"] - 0.5:
                    print(f"{sn}: E-Total went down ({st['e_total']} -> {et}), ignored", file=sys.stderr)
                else:
                    st["e_total"] = et
            self.roll_day(st)
            self.announce_inverter(sn)
            self.publish_inverter(sn)
            self.publish_total()
            self.save_state()

    def roll_day(self, st):
        today = self.today()
        if st["day"] != today:
            st["day"] = today
            st["day_start"] = st["e_total"]
        elif st["day_start"] is None and st["e_total"] is not None:
            st["day_start"] = st["e_total"]

    def is_online(self, st):
        return bool(st["last_seen"]) and time.time() - st["last_seen"] < self.offline_after

    def inverter_state(self, sn):
        st = self.inv[sn]
        online = self.is_online(st)
        state = {"online": "ON" if online else "OFF"}
        for key in st["keys"]:
            state[slug(key)] = st["raw"].get(key) if online else None
        state["pac"] = (to_number(st["raw"].get("Pac")) or 0) if online else 0
        if not online:
            state["status"] = "Offline"
        state["e_total"] = round(st["e_total"], 3) if st["e_total"] is not None else None
        if st["e_total"] is not None and st["day_start"] is not None:
            state["e_today"] = round(max(0.0, st["e_total"] - st["day_start"]), 3)
        else:
            state["e_today"] = None if online else 0
        return state

    def device_info(self, sn):
        return {"identifiers": [f"sma_{sn}"], "name": self.names.get(sn) or f"SMA Sunny Boy {sn}",
                "manufacturer": "SMA", "model": "Sunny Boy (RS485)", "serial_number": sn,
                "via_device": "sma_bridge"}

    def announce_sensor(self, node, key, spec, state_topic, device):
        name, unit, dclass, sclass, enabled, icon, prec = spec
        cfg = {
            "name": name,
            "unique_id": f"{node}_{key}",
            "state_topic": state_topic,
            "value_template": "{{ value_json.get('%s') }}" % key,
            "availability_topic": self.avail,
            "device": device,
            "origin": ORIGIN,
        }
        for field, value in (("unit_of_measurement", unit), ("device_class", dclass),
                             ("state_class", sclass), ("icon", icon),
                             ("suggested_display_precision", prec)):
            if value is not None:
                cfg[field] = value
        if not enabled:
            cfg["enabled_by_default"] = False
        self.pub(f"{self.disc}/sensor/{node}/{key}/config", cfg)

    def announce_inverter(self, sn):
        self.announce_total()  # parent device first (via_device)
        topic = f"{self.base}/{sn}/state"
        device = self.device_info(sn)
        node = f"sma_{sn}"
        for key in dict.fromkeys(self.inv[sn]["keys"] + ["Pac", "E-Total", "Status"]):
            if (sn, key) in self.announced or key in SKIP:
                continue
            spec = KNOWN.get(key) or (key, None, None, None, False, None, None)
            self.announce_sensor(node, slug(key), spec, topic, device)
            self.announced.add((sn, key))
        if (sn, "online") not in self.announced:
            self.announce_sensor(node, "e_today", E_TODAY, topic, device)
            self.pub(f"{self.disc}/binary_sensor/{node}/online/config", {
                "name": "Online", "unique_id": f"{node}_online", "state_topic": topic,
                "value_template": "{{ value_json['online'] }}", "device_class": "connectivity",
                "availability_topic": self.avail, "device": device, "origin": ORIGIN})
            self.announced.add((sn, "online"))

    def announce_total(self):
        if self.total_announced:
            return
        device = {"identifiers": ["sma_bridge"], "name": "SMA total", "manufacturer": "sma-bridge",
                  "model": "YASDI RS485 bridge (Raspberry Pi)"}
        specs = {
            "pac": ("Power", "W", "power", "measurement", True, "mdi:solar-power", 0),
            "e_total": KNOWN["E-Total"],
            "e_today": E_TODAY,
            "online": ("Inverters online", None, None, "measurement", True, "mdi:solar-panel", 0),
            "bridge": ("Bridge status", None, None, None, True, "mdi:information-outline", None),
            "last_data": ("Last inverter data", None, "timestamp", None, True, None, None),
        }
        for key, spec in specs.items():
            self.announce_sensor("sma_total", key, spec, f"{self.base}/total/state", device)
        self.total_announced = True

    def publish_inverter(self, sn):
        self.pub(f"{self.base}/{sn}/state", self.inverter_state(sn))

    def publish_total(self):
        states = [self.inverter_state(sn) for sn in self.inv]
        known = [s["e_total"] for s in states if s["e_total"] is not None]
        last = max([st["last_seen"] for st in self.inv.values()] or [0])
        online = sum(1 for s in states if s["online"] == "ON")
        if not self.inv:
            text = "Connected - no inverter seen yet (night or wiring?)"
        elif online == 0:
            text = "Connected - inverters offline (night?)"
        elif online < self.expected:
            text = f"Connected - {online} of {self.expected} inverters online"
        else:
            text = "OK"
        self.pub(f"{self.base}/total/state", {
            "pac": round(sum(s["pac"] for s in states), 1),
            "online": online,
            "e_today": round(sum(s["e_today"] or 0 for s in states), 3),
            # only when every expected inverter has a known meter reading, otherwise
            # the total would jump and spoil the Energy dashboard
            "e_total": round(sum(known), 3) if len(known) >= self.expected else None,
            "bridge": text,
            "last_data": datetime.fromtimestamp(last).astimezone().isoformat(timespec="seconds")
            if last else None,
        })

    def publish_all(self):
        for sn in list(self.inv):
            self.roll_day(self.inv[sn])
            self.publish_inverter(sn)
        self.publish_total()

    def tick(self):
        """Every minute: new day, and 0 W when the inverters went dark."""
        with self.lock:
            if self.connected:
                self.publish_all()
            self.save_state()

    def run(self):
        host, port = self.cfg["MQTT_HOST"], cfg_int(self.cfg, "MQTT_PORT")
        stop = threading.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: stop.set())
        while not stop.is_set():
            try:
                self.client.connect(host, port, keepalive=60)
                break
            except Exception as exc:  # broker not reachable yet
                print(f"MQTT broker {host}:{port} not reachable ({exc}), again in 30 s",
                      file=sys.stderr, flush=True)
                stop.wait(30)
        self.client.loop_start()
        interval = float(os.environ.get("SMA_BRIDGE_TICK", "60"))
        while not stop.wait(interval):
            self.tick()
        with self.lock:
            self.save_state(force=True)
        try:
            self.pub(self.avail, "offline")
            time.sleep(0.5)
            self.client.disconnect()
        finally:
            self.client.loop_stop()


# --------------------------------------------------------------------------- status
def cmd_status():
    cfg = load_config()
    adapters = ", ".join(glob.glob("/dev/serial/by-id/*")) or "no USB serial adapter!"
    print(f"Settings    : {CONF_PATH}")
    print(f"MQTT broker : {cfg['MQTT_HOST']}:{cfg['MQTT_PORT']}")
    print(f"Serial port : {resolve_serial(cfg)} (found: {adapters})")
    print(f"Inverters   : {cfg['INVERTER_COUNT']} expected")
    try:
        with open(STATE_PATH) as fh:
            data = json.load(fh)
        for sn, st in data.get("inverters", {}).items():
            print(f"  - {sn}: {st.get('e_total')} kWh in total")
    except (FileNotFoundError, ValueError):
        print("  (no inverter seen yet)")


def main(argv):
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd == "exec-yasdi2mqtt":
        env = {**os.environ, **yasdi_env(load_config())}
        os.execve("/usr/local/bin/yasdi2mqtt", ["yasdi2mqtt"], env)
    if cmd == "run":
        Bridge(load_config()).run()
        return 0
    if cmd == "status":
        cmd_status()
        return 0
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
