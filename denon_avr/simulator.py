"""A fake AVR-2307CI that speaks the RS-232 protocol, for trying the app
without hardware (python3 denon_remote.py --sim).

It follows the protocol document; where the document is vague (how preset
memory works over RS-232, whether TFUP seeks in AUTO mode) it implements the
most likely behaviour. The real unit may differ; the app checks its work.
"""

import queue
import threading
import time

from .avr import PRESET_SLOTS, db_to_mv, format_freq

STATIONS_FM = [88.1, 88.9, 89.7, 90.5, 91.3, 92.1, 93.3, 94.5, 95.7, 96.3,
               97.1, 98.1, 99.5, 100.3, 101.1, 101.9, 102.7, 103.5, 104.3,
               105.1, 105.9, 106.7, 107.5]
STATIONS_AM = [570, 760, 950, 1130, 1270, 1440]


class FakeAVR:
    def __init__(self):
        self.out = queue.Queue()
        self.power = "STANDBY"
        self.vol = -40.0
        self.mute = False
        self.input = "CD"
        self.surround = "STEREO"
        self.band = "FM"
        self.freq = 87.5
        self.tmode = "AUTO"
        self.preset = "A1"
        # Preset memory as the real AVR-2307CI does it: TPMEMORY = MEMORY
        # button (its parameter is ignored); TPUP/TPDOWN walk the cursor
        # through all 56 slots while memory mode is open. It opens on the
        # recalled slot or, after tuning away, on slot 1 of the row last
        # used on the current band (FM and AM remember their own).
        self.last_row = {"FM": "A", "AM": "B"}
        self.last_preset = {"FM": "A1", "AM": "B1"}
        self.mem_mode = False
        self.mem_cursor = None
        self.last_tune = 0.0
        self.mem_opened = 0.0
        self.presets = {s: ("FM", 90.1, "AUTO") for s in PRESET_SLOTS}
        self.presets.update({"A1": ("FM", 87.5, "AUTO"), "A2": ("FM", 89.1, "AUTO"),
                             "A3": ("FM", 98.1, "AUTO"), "A4": ("FM", 107.9, "AUTO"),
                             "B1": ("AM", 520, "AUTO"), "B2": ("AM", 600, "AUTO")})
        self.ps = {"MODE": "MUSIC", "NIGHT": "OFF", "CINEMA EQ.": "OFF",
                   "ROOM EQ": "NORMAL", "TONE DEFEAT": "OFF", "SB": "OFF",
                   "FRONT": "SPA", "DELAY": 0}
        self.cv = {"FL": 50, "FR": 50, "C": 50, "SW": 50, "SL": 50, "SR": 50}
        self.zm = "ON"
        self.z2 = "OFF"
        self.inbox = queue.Queue()
        threading.Thread(target=self._worker, daemon=True).start()

    # transport side
    def read(self, timeout):
        try:
            first = self.out.get(timeout=timeout)
        except queue.Empty:
            return b""
        data = first
        while True:
            try:
                data += self.out.get_nowait()
            except queue.Empty:
                return data

    def emit(self, line, delay=0.02):
        time.sleep(delay)
        self.out.put(line.encode() + b"\r")

    # protocol side
    def receive(self, line):
        self.inbox.put(line)

    def _worker(self):
        while True:
            self.handle(self.inbox.get())

    def tf(self):
        return "TF" + format_freq(self.freq)

    def handle(self, c):
        if c == "PW?":
            return self.emit("PW" + self.power)
        if c == "PWON":
            self.power = "ON"
            return self.emit("PWON")
        if c == "PWSTANDBY":
            self.power = "STANDBY"
            return self.emit("PWSTANDBY")
        if self.power != "ON":
            return  # a real unit ignores most commands in standby
        if c.startswith("MV"):
            p = c[2:]
            if p == "UP":
                self.vol = min(18, self.vol + 0.5)
            elif p == "DOWN":
                self.vol = max(-80, self.vol - 0.5)
            elif p.isdigit():
                self.vol = int(p[:2]) - 80 + (0.5 if len(p) == 3 else 0)
            return self.emit("MV" + db_to_mv(self.vol))
        if c.startswith("MU"):
            if c[2:] in ("ON", "OFF"):
                self.mute = c[2:] == "ON"
            return self.emit("MU" + ("ON" if self.mute else "OFF"))
        if c.startswith("SI"):
            p = c[2:]
            if p != "?":
                self.input = p
                self.emit("SI" + p)
                if p == "TUNER":
                    self.emit(self.tf())
                    self.emit("TP" + self.preset)
                return
            return self.emit("SI" + self.input)
        if c.startswith("MS"):
            p = c[2:]
            if p != "?":
                std = {"DOLBY PL2", "DOLBY PRO LOGIC", "DOLBY PL2X", "DTS NEO:6",
                       "DOLBY DIGITAL", "DTS SURROUND"}
                self.emit("MS" + self.surround)  # note G: old mode first
                if p in std:
                    p = "DOLBY PL2 M" if self.ps["MODE"] == "MUSIC" else "DOLBY PL2 C"
                self.surround = p
            return self.emit("MS" + self.surround)
        if c == "CV?":
            for ch, v in self.cv.items():
                self.emit(f"CV{ch} {v:02d}")
            return
        if c.startswith("CV"):
            ch, _, v = c[2:].partition(" ")
            if ch in self.cv:
                if v == "UP":
                    self.cv[ch] = min(62, self.cv[ch] + 1)
                elif v == "DOWN":
                    self.cv[ch] = max(38, self.cv[ch] - 1)
                elif v.isdigit():
                    self.cv[ch] = int(v)
                return self.emit(f"CV{ch} {self.cv[ch]:02d}")
            return
        if c.startswith("ZM"):
            if c[2:] in ("ON", "OFF"):
                self.zm = c[2:]
            return self.emit("ZM" + self.zm)
        if c.startswith("Z2MU"):
            return self.emit("Z2MUOFF")
        if c.startswith("Z2"):
            if c[2:] in ("ON", "OFF"):
                self.z2 = c[2:]
            return self.emit("Z2" + self.z2)
        if c.startswith("SD"):
            return self.emit("SDAUTO")
        if c.startswith("PS"):
            return self.ps_cmd(c[2:])
        if c.startswith("SS"):
            return
        if c.startswith(("TF", "TP", "TM")):
            if self.input != "TUNER":
                return  # protocol: tuner commands ignored unless TUNER
            return self.tuner(c)

    def ps_cmd(self, p):
        for key, sep in (("MODE", ":"), ("ROOM EQ", ":"), ("SB", ":"),
                         ("CINEMA EQ.", ""), ("TONE DEFEAT", " "),
                         ("NIGHT", " "), ("FRONT", ""), ("DELAY", " ")):
            if p.startswith(key):
                v = p[len(key):].lstrip(": ").strip()
                if v and v != "?":
                    if key == "DELAY":
                        if v == "UP":
                            self.ps[key] = min(200, self.ps[key] + 10)
                        elif v == "DOWN":
                            self.ps[key] = max(0, self.ps[key] - 10)
                        elif v.isdigit():
                            self.ps[key] = int(v)
                    else:
                        self.ps[key] = v
                cur = self.ps[key]
                if key == "DELAY":
                    return self.emit(f"PSDELAY {cur:03d}")
                if key == "NIGHT":
                    return self.emit(f"PSNIGHT:{cur}")
                if key == "CINEMA EQ.":
                    return self.emit(f"PSCINEMA EQ.{cur}")
                if key == "FRONT":
                    return self.emit(f"PSFRONT {cur}")
                return self.emit(f"PS{key}{sep}{cur}")

    def tuner(self, c):
        cmd, p = c[:2], c[2:]
        if self.mem_mode and time.time() - self.mem_opened < 2.0:
            return                              # the real unit drops these
        if not c.startswith("TPMEMORY") and not (self.mem_mode and c in ("TPUP", "TPDOWN", "TP?")):
            self.mem_mode, self.mem_cursor = False, None
        if cmd == "TM":
            if p in ("AM", "FM"):
                if p != self.band:
                    # like the real unit: back to the last preset used on
                    # that band, if it still holds a station on it
                    last = self.last_preset.get(p)
                    if last and self.presets[last][0] == p:
                        self.band, self.freq, self.tmode = self.presets[last]
                        self.preset = last
                    else:
                        self.band, self.preset = p, "OFF"
                        self.freq = 87.5 if p == "FM" else 520
                    self.emit("TP" + self.preset)
                    self.emit("TM" + p)
                    self.emit(self.tf())
                    self.emit("TP" + self.preset)
                return
            if p in ("AUTO", "MANUAL"):
                self.tmode = p
                return self.emit("TM" + p)
            self.emit("TM" + self.band)
            return self.emit("TM" + self.tmode)
        if cmd == "TF":
            if p == "?":
                return self.emit(self.tf())
            if p in ("UP", "DOWN"):
                up = p == "UP"
                if self.tmode == "AUTO":   # seek to next station
                    lst = STATIONS_FM if self.band == "FM" else STATIONS_AM
                    cands = [f for f in lst if (f > self.freq if up else f < self.freq)]
                    if not cands:  # wrap around the band
                        nxt = lst[0] if up else lst[-1]
                    else:
                        nxt = cands[0] if up else cands[-1]
                    time.sleep(0.3)
                    self.freq = nxt
                else:
                    step = 0.2 if self.band == "FM" else 10
                    self.freq = round(self.freq + (step if up else -step), 1)
                return self.emit(self.tf())
            if p.isdigit() and len(p) == 6:
                v = int(p)
                band = "AM" if v >= 50000 else "FM"
                freq = round(v / 100) if band == "AM" else round(v / 100, 2)
                if (band == "FM" and not 87.5 <= freq <= 107.9) or \
                   (band == "AM" and not 520 <= freq <= 1710):
                    return                      # the real unit ignores it
                self.band, self.freq, self.preset = band, freq, "OFF"
                self.last_tune = time.time()
                self.emit("TPOFF")
                self.emit(self.tf())
                return self.emit("TPOFF")
            return
        if cmd == "TP":
            if p == "?":
                return self.emit("TP" + self.preset)
            if p.startswith("MEMORY"):
                if not self.mem_mode and (self.mute or time.time() - self.last_tune < 2.0):
                    # like the real unit: while muted, or too soon after
                    # tuning, MEMORY is ignored and only the status comes back
                    self.emit("TP" + self.preset)
                    self.emit(self.tf())
                    return self.emit("TP" + self.preset)
                if not self.mem_mode:
                    self.mem_mode = True
                    self.mem_opened = time.time()
                    self.mem_cursor = (self.preset if self.preset != "OFF"
                                       else self.last_row[self.band] + "1")
                    self.emit("TP" + self.preset)
                    self.emit(self.tf())
                    return self.emit("TP" + self.preset)
                slot, self.mem_mode, self.mem_cursor = self.mem_cursor, False, None
                silent = slot == self.preset    # re-storing the recalled slot
                self.presets[slot] = (self.band, self.freq, self.tmode)
                self.preset = slot
                self.last_row[self.band] = slot[0]
                self.last_preset[self.band] = slot
                if silent:
                    return                      # the real unit says nothing
                # it sometimes sends pieces before the whole line
                self.emit("SSTPN" + slot + "?")
                self.emit(self.tf()[2:])
                self.emit("SSTPN" + slot + " " * 9 + self.tf()[2:])
                return self.emit("TP" + slot)
            if p in ("UP", "DOWN") and self.mem_mode:
                i = PRESET_SLOTS.index(self.mem_cursor) + (1 if p == "UP" else -1)
                self.mem_cursor = PRESET_SLOTS[i % 56]
                return
            if p in PRESET_SLOTS:
                band, freq, mode = self.presets[p]
                self.preset = p
                self.last_row[band] = p[0]
                self.last_preset[band] = p
                self.band, self.freq, self.tmode = band, freq, mode
                self.emit("TP" + p)
                self.emit(self.tf())
                return self.emit("TP" + p)
            if p in ("UP", "DOWN"):
                cur = self.preset if self.preset != "OFF" else self.last_row[self.band] + "1"
                i = PRESET_SLOTS.index(cur) + (1 if p == "UP" else -1)
                return self.tuner("TP" + PRESET_SLOTS[i % 56])
