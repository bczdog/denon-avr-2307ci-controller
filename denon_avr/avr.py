"""Denon AVR-2307CI RS-232 protocol driver.

Protocol (Denon "AVR/AVC control protocol" v4.8.0):
  9600 baud, 8N1, no flow control. Receiver port is DB-9 female, DCE
  (straight-through cable; a normal USB-serial adapter plugs right in).
  Commands are ASCII: 2-letter COMMAND + PARAMETER + CR (0x0D).
  "XX?" requests status; the receiver also sends unsolicited EVENTs when
  something changes (front panel, IR remote, etc.).
"""

import collections
import threading
import time

# ---------------------------------------------------------------- constants

INPUTS = [
    ("PHONO", "Phono"),
    ("CD", "CD"),
    ("TUNER", "Tuner"),
    ("DVD", "DVD/VDP"),
    ("TV", "TV/DBS"),
    ("VCR-1", "VCR-1"),
    ("VCR-2", "VCR-2"),
    ("V.AUX", "V.AUX (front)"),
    ("CDR/TAPE", "CDR/Tape"),
]

# Surround modes the AVR-2307CI accepts via MS. Per the protocol, all the
# Dolby/DTS decoder names are received as "STANDARD": the receiver picks the
# decoder from the signal, and PSMODE: chooses Cinema / Music / Game.
SURROUND_MODES = [
    ("DIRECT", "Direct"),
    ("PURE DIRECT", "Pure Direct"),
    ("STEREO", "Stereo"),
    ("DOLBY PL2", "Standard (Dolby / DTS)"),
    ("5CH STEREO", "Multi-ch Stereo"),
    ("NEURAL", "Neural"),
    ("ROCK ARENA", "Rock Arena"),
    ("JAZZ CLUB", "Jazz Club"),
    ("MONO MOVIE", "Mono Movie"),
    ("MATRIX", "Matrix"),
    ("VIDEO GAME", "Video Game"),
    ("VIRTUAL", "Virtual"),
]

CHANNELS = ["FL", "FR", "C", "SW", "SL", "SR", "SB", "SBL", "SBR"]

PRESET_SLOTS = [f"{b}{n}" for b in "ABCDEFG" for n in range(1, 9)]  # 56

FM_MIN, FM_MAX = 87.5, 107.9
AM_MIN, AM_MAX = 520, 1710

# Volume: MV00 = -80 dB, MV80 = 0 dB, MV98 = +18 dB, MV99 = minimum (---).
# Three characters mean a half step: MV805 = +0.5 dB.


def mv_to_db(p):
    p = p.strip()
    if not p.isdigit():
        return None
    if p == "99":
        return -80.5  # "---" (fully down)
    whole = int(p[:2])
    half = 0.5 if len(p) == 3 and p[2] == "5" else 0.0
    return whole - 80 + half


def db_to_mv(db):
    db = max(-80.0, min(18.0, round(db * 2) / 2))
    n = db + 80
    whole = int(n)
    return f"{whole:02d}5" if n - whole else f"{whole:02d}"


def cv_to_db(p):
    p = p.strip()
    if not p.isdigit():
        return None
    if p == "00":
        return None  # subwoofer off
    whole = int(p[:2])
    half = 0.5 if len(p) == 3 and p[2] == "5" else 0.0
    return whole - 50 + half


def db_to_cv(db):
    db = max(-12, min(12, int(round(db))))
    return f"{db + 50:02d}"


def parse_freq(p):
    """'009810' -> ('FM', 98.1); '105000' -> ('AM', 1050)."""
    p = p.strip()
    if not p.isdigit() or len(p) != 6:
        return None, None
    v = int(p)
    if v >= 50000:
        return "AM", round(v / 100)
    return "FM", round(v / 100, 2)


def format_freq(value):
    """98.1 (MHz) -> '009810'; 1050 (kHz) -> '105000'. Same encoding for both
    bands: the receiver tells them apart by size (>= 050000 is AM)."""
    return f"{int(round(value * 100)):06d}"


def fmt_station(band, value):
    if value is None:
        return "—"
    return f"{value:.1f} FM" if band == "FM" else f"{int(value)} AM"


# ---------------------------------------------------------------- transports

class SerialTransport:
    def __init__(self, port):
        self.port = port
        self.ser = None

    def open(self):
        import serial  # pyserial
        self.ser = serial.Serial(self.port, 9600, bytesize=8, parity="N",
                                 stopbits=1, timeout=0.2, rtscts=False,
                                 xonxoff=False)

    def write(self, data):
        self.ser.write(data)
        self.ser.flush()

    def read(self):
        return self.ser.read(256)

    def close(self):
        if self.ser:
            try:
                self.ser.close()
            except Exception:
                pass
        self.ser = None

    def describe(self):
        return self.port


class SimTransport:
    """In-process fake receiver so the app can be tried without hardware."""

    def __init__(self):
        from .simulator import FakeAVR
        self.fake = FakeAVR()
        self.buf = b""

    def open(self):
        pass

    def write(self, data):
        self.buf += data
        while b"\r" in self.buf:
            line, self.buf = self.buf.split(b"\r", 1)
            self.fake.receive(line.decode("ascii", "replace"))

    def read(self):
        return self.fake.read(0.2)

    def close(self):
        pass

    def describe(self):
        return "simulator"


# ---------------------------------------------------------------- receiver

class Receiver:
    GAP = 0.08          # seconds between commands (half duplex)
    POWER_ON_WAIT = 4.0  # protocol note K

    def __init__(self, make_transport):
        self.make_transport = make_transport
        self.transport = None
        self.connected = False
        self.error = None
        self.state = {"channels": {}}
        self.listeners = []
        self.listeners_lock = threading.Lock()
        self.wlock = threading.Lock()
        self.cond = threading.Condition()
        self.events = collections.deque(maxlen=400)   # (seq, line)
        self.seq = 0
        self.log = collections.deque(maxlen=300)
        self.last_send = 0.0
        self.power_on_at = 0.0
        self._stop = False
        self._refresh_lock = threading.Lock()
        # "connected" only means the serial port is open. "responding" says
        # whether the receiver has actually answered: None = not known yet.
        self.responding = None
        self.last_rx = 0.0
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._hb = threading.Thread(target=self._heartbeat, daemon=True)

    # --- lifecycle
    def start(self):
        self._thread.start()
        self._hb.start()

    def conn_info(self):
        return {"type": "conn", "connected": self.connected,
                "responding": self.responding, "error": self.error,
                "port": self.transport.describe() if self.transport else None}

    def _set_responding(self, value):
        if self.responding != value:
            self.responding = value
            self._emit(self.conn_info())

    def _heartbeat(self):
        """If the receiver has been quiet for a while, ask PW? so the page can
        show whether anything is really listening on the other end."""
        while not self._stop:
            time.sleep(5)
            if not self.connected or time.time() - self.last_rx < 20:
                continue
            try:
                m = self.mark()
                self.send("PW?")
                if self.wait_event("PW", m, 2.0) is None and time.time() - self.last_rx > 2:
                    self._set_responding(False)
            except IOError:
                pass

    def stop(self):
        self._stop = True
        if self.transport:
            self.transport.close()

    def reconnect(self, make_transport):
        self.make_transport = make_transport
        if self.transport:
            self.transport.close()   # reader loop notices and reopens

    def _run(self):
        buf = b""
        while not self._stop:
            if not self.connected:
                try:
                    self.transport = self.make_transport()
                    self.transport.open()
                    self.connected = True
                    self.error = None
                    self.responding = None
                    self._emit(self.conn_info())
                    threading.Thread(target=self.refresh, daemon=True).start()
                except Exception as e:  # port missing, permission, etc.
                    self.error = str(e)
                    self._emit({"type": "conn", "connected": False,
                                "error": self.error})
                    time.sleep(3)
                    continue
            try:
                data = self.transport.read()
            except Exception as e:
                self.connected = False
                self.error = f"lost connection: {e}"
                self._emit({"type": "conn", "connected": False,
                            "error": self.error})
                time.sleep(1)
                continue
            if not data:
                continue
            buf += data
            while b"\r" in buf:
                raw, buf = buf.split(b"\r", 1)
                line = raw.decode("ascii", "replace").strip("\x00\n ")
                if line:
                    self._incoming(line)

    # --- listeners (server-sent events)
    def subscribe(self, q):
        with self.listeners_lock:
            self.listeners.append(q)

    def unsubscribe(self, q):
        with self.listeners_lock:
            if q in self.listeners:
                self.listeners.remove(q)

    def _emit(self, msg):
        with self.listeners_lock:
            for q in list(self.listeners):
                try:
                    q.put_nowait(msg)
                except Exception:
                    pass

    def _logline(self, direction, line):
        entry = {"t": time.strftime("%H:%M:%S"), "dir": direction, "line": line}
        self.log.append(entry)
        self._emit({"type": "log", **entry})

    # --- I/O
    def send(self, cmd):
        if not self.connected:
            raise IOError(self.error or "not connected")
        with self.wlock:
            wait = self.power_on_at + self.POWER_ON_WAIT - time.time()
            if wait > 0:
                time.sleep(wait)
            gap = self.last_send + self.GAP - time.time()
            if gap > 0:
                time.sleep(gap)
            self.transport.write(cmd.encode("ascii") + b"\r")
            self.last_send = time.time()
            if cmd == "PWON" and self.state.get("power") != "ON":
                self.power_on_at = self.last_send
            self._logline("tx", cmd)

    def mark(self):
        with self.cond:
            return self.seq

    def wait_event(self, prefix, after, timeout=1.0):
        """Wait for an event line starting with prefix received after seq.
        Returns (seq, line) or None."""
        end = time.time() + timeout
        with self.cond:
            while True:
                for s, line in self.events:
                    if s > after and line.startswith(prefix):
                        return s, line
                left = end - time.time()
                if left <= 0:
                    return None
                self.cond.wait(left)

    def wait_for(self, prefix, after, timeout=1.0):
        ev = self.wait_event(prefix, after, timeout)
        return ev[1] if ev else None

    def query(self, cmd, prefix=None, timeout=1.0):
        m = self.mark()
        self.send(cmd)
        return self.wait_for(prefix or cmd.rstrip("?").rstrip(), m, timeout)

    def _incoming(self, line):
        self.last_rx = time.time()
        self._set_responding(True)
        self._logline("rx", line)
        with self.cond:
            self.seq += 1
            self.events.append((self.seq, line))
            self.cond.notify_all()
        changed = self._parse(line)
        if changed:
            self._emit({"type": "state", "state": self.state})

    # --- state parsing
    def _parse(self, line):
        s = self.state
        cmd, p = line[:2], line[2:]
        if line.startswith("Z2MU"):
            s["z2_mute"] = line[4:] == "ON"
        elif cmd == "PW":
            was = s.get("power")
            s["power"] = p
            if p == "ON" and was != "ON":
                # came on (from here, the panel or IR): read everything again
                if was is not None:
                    self.power_on_at = max(self.power_on_at, time.time())
                threading.Thread(target=self.refresh, daemon=True).start()
        elif cmd == "MV":
            if p.startswith("MAX"):
                s["volume_max"] = mv_to_db(p[3:].strip())
            else:
                s["volume"] = mv_to_db(p)
        elif cmd == "MU":
            s["mute"] = p == "ON"
        elif cmd == "SI":
            was = s.get("input")
            s["input"] = p
            if p == "TUNER" and was != "TUNER":
                # the receiver doesn't announce the frequency on its own here
                threading.Thread(target=self._tuner_status, daemon=True).start()
        elif cmd == "MS":
            if p.startswith("USER"):
                s["user_mode"] = p
            else:
                s["surround"] = p
        elif cmd == "ZM":
            s["main_zone"] = p
        elif cmd == "Z2":
            if p in ("ON", "OFF"):
                s["z2_power"] = p
            elif p.isdigit():
                s["z2_volume"] = mv_to_db(p)
            else:
                s["z2_source"] = p
        elif cmd == "CV":
            parts = p.split(" ")
            if len(parts) == 2:
                ch, v = parts
                s["channels"][ch] = "OFF" if v == "00" else cv_to_db(v)
        elif cmd == "SD":
            s["input_mode"] = p
        elif cmd == "SV":
            s["video_select"] = p
        elif cmd == "SR":
            s["rec_select"] = p
        elif cmd == "TF":
            band, val = parse_freq(p)
            if band:
                s["tuner_freq"] = val
                s["tuner_band"] = band
        elif cmd == "TP":
            s["tuner_preset"] = p
        elif cmd == "TM":
            if p in ("AM", "FM", "XM"):
                s["tuner_band"] = p
            elif p in ("AUTO", "MANUAL"):
                s["tuner_mode"] = p
        elif cmd == "PS":
            self._parse_ps(p)
        elif cmd == "SY":
            if p.startswith("REMOTE LOCK"):
                s["remote_lock"] = p.endswith("ON")
            elif p.startswith("PANEL"):
                s["panel_lock"] = p
        else:
            return False
        return True

    def _parse_ps(self, p):
        s = self.state
        if p.startswith("TONE DEFEAT"):
            s["tone_defeat"] = p.endswith("ON")
        elif p.startswith("SB:"):
            s["sb_mode"] = p[3:]
        elif p.startswith("CINEMA EQ."):
            s["cinema_eq"] = p.endswith("ON")
        elif p.startswith("MODE:"):
            s["ps_mode"] = p[5:]
        elif p.startswith("ROOM EQ:"):
            s["room_eq"] = p[8:]
        elif p.startswith("DELAY"):
            v = p[5:].strip()
            if v.isdigit():
                s["audio_delay"] = int(v)
        elif p.startswith("NIGHT"):
            s["night"] = p.replace(":", " ").split()[-1] == "ON"
        elif p.startswith("FRONT"):
            s["front_sp"] = p[5:].strip()

    def _tuner_status(self):
        time.sleep(0.3)
        try:
            for q in ("TF?", "TM?", "TP?"):
                self.send(q)
                time.sleep(0.15)
        except IOError:
            pass

    def refresh(self):
        """Ask the receiver for everything we display."""
        if not self._refresh_lock.acquire(blocking=False):
            return  # one already running
        try:
            self._refresh()
        finally:
            self._refresh_lock.release()

    def _refresh(self):
        try:
            pw = self.query("PW?", "PW", 1.5)
            if not pw:
                self._set_responding(False)
                return
            if self.state.get("power") != "ON":
                return
            for q in ["ZM?", "SI?", "MV?", "MU?", "MS?", "CV?", "SD?",
                      "PSMODE: ?", "PSNIGHT ?", "PSCINEMA EQ. ?", "PSROOM EQ: ?",
                      "PSTONE DEFEAT ?", "PSSB: ?", "PSFRONT?", "PSDELAY ?",
                      "Z2?", "Z2MU?"]:
                self.send(q)
                time.sleep(0.15)
            if self.state.get("input") == "TUNER":
                for q in ["TM?", "TF?", "TP?"]:
                    self.send(q)
                    time.sleep(0.15)
        except IOError:
            pass
