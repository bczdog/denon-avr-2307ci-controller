"""Long-running tuner jobs: band scan, writing presets, reading presets.

How presets get stored over RS-232 (worked out on a real AVR-2307CI,
2026-12-26; the protocol PDF only lists "TPMEMORY"):

  TPMEMORY is the remote's MEMORY button; anything after it (TPMEMORYA1)
  is ignored. While memory mode is open, TPUP / TPDOWN move the slot
  cursor through all 56 slots (B8 -> C1 crosses rows; G8 -> A1 presumably wraps).
  Memory mode opens on the recalled slot, or - once you've tuned away -
  on slot 1 of the row of the last preset recalled or stored *in the
  band you're now on* (FM and AM each remember their own).

    TP{slot}            recall: if it holds a station on our band, the
                        cursor will open on {row}1
    TF{freq} (+TM...)   tune the station           -> TPOFF
    TPMEMORY            display: STORING STATION
    TPUP/TPDOWN x k     walk the cursor to the slot
    TPMEMORY            display: STORED            -> SSTPN{slot}<name>{freq}

  The SSTPN reply says which slot really got it, so a wrong guess about
  the starting point is noticed, learned from, and repaired.
  FM above 107.9 is silently refused by TF.
  MEMORY is ignored while the receiver is muted, so jobs turn the volume
  down instead of muting.
"""

import re
import threading
import time

from .avr import PRESET_SLOTS, db_to_mv, format_freq, fmt_station

def in_band(band, freq):
    if band == "FM":
        return 87.5 <= freq <= 107.9
    return 520 <= freq <= 1710


SSTPN_RE = re.compile(r"^SSTPN([A-G][1-8]).*?(\d{6})\s*$")


class Cancelled(Exception):
    pass


class TaskRunner:
    def __init__(self, rx, config):
        self.rx = rx
        self.config = config          # Config object (see denon_remote.py)
        self.thread = None
        self.cancel_flag = False
        self.status = {"name": None, "running": False}

    # --- plumbing
    def busy(self):
        return self.thread is not None and self.thread.is_alive()

    def start(self, name, fn, *args):
        if self.busy():
            raise RuntimeError(f"'{self.status['name']}' is still running")
        self.cancel_flag = False
        self.status = {"name": name, "running": True, "progress": 0,
                       "total": 0, "message": "Starting…", "result": None}
        self._push()
        self.thread = threading.Thread(target=self._wrap, args=(fn,) + args,
                                       daemon=True)
        self.thread.start()

    def cancel(self):
        self.cancel_flag = True

    # Volume the jobs drop to, in dB. Not mute: a muted receiver ignores
    # MEMORY, so presets can't be stored (found on the real unit).
    QUIET_DB = -70.0

    def _wrap(self, fn, *args):
        # Turn it right down while presets are flipped through, so it
        # doesn't blast static; put volume and mute back afterwards.
        rx = self.rx
        was_muted = rx.state.get("mute")
        vol = rx.state.get("volume")
        quieted = False
        try:
            if rx.state.get("power") == "ON":
                if vol is None:
                    rx.query("MV?", "MV", 1.0)
                    vol = rx.state.get("volume")
                if vol is not None and vol > self.QUIET_DB:
                    rx.send("MV" + db_to_mv(self.QUIET_DB))
                    quieted = True
                    time.sleep(0.3)
                if was_muted:
                    rx.send("MUOFF")
                    time.sleep(0.3)
        except IOError:
            pass
        try:
            result = fn(*args)
            self.status.update(running=False, message="Done", result=result)
        except Cancelled:
            self.status.update(running=False, message="Cancelled")
        except Exception as e:
            self.status.update(running=False, message=f"Error: {e}", error=str(e))
        finally:
            try:
                if was_muted:
                    rx.send("MUON")
                    time.sleep(0.2)
                if quieted:
                    rx.send("MV" + db_to_mv(vol))
            except IOError:
                pass
        self._push()

    def _push(self):
        self.rx._emit({"type": "task", "task": self.status})

    def progress(self, i, total, msg):
        if self.cancel_flag:
            raise Cancelled()
        self.status.update(progress=i, total=total, message=msg)
        self._push()

    # --- tuner helpers
    def ensure_tuner(self):
        rx = self.rx
        if not rx.query("PW?", "PW", 2.0):
            raise RuntimeError(
                "The receiver isn't answering on this port (no reply to PW?). "
                "Check the cable and port; see Settings → Raw command & log.")
        if rx.state.get("power") != "ON":
            rx.send("PWON")
            time.sleep(0.5)
        if rx.state.get("input") != "TUNER":
            m = rx.mark()
            rx.send("SITUNER")
            rx.wait_for("SI", m, 2.0)
            time.sleep(1.0)
            if rx.state.get("input") != "TUNER":
                raise RuntimeError("The receiver didn't switch to the tuner.")
        m = rx.mark()
        rx.send("TM?")
        rx.wait_for("TM", m, 1.0)
        time.sleep(0.3)

    def tune(self, band, freq, mono=False):
        """Tune a station. Returns the preset the receiver recalled on its
        own if it had to change band (it goes back to the last preset used
        on that band), else None."""
        rx = self.rx
        recalled = None
        if rx.state.get("tuner_band") != band:
            m = rx.mark()
            rx.send("TM" + band)
            rx.wait_for("TF", m, 1.5)
            time.sleep(0.3)
            recalled = rx.state.get("tuner_preset")
        target = format_freq(freq)
        if rx.state.get("tuner_freq") != freq:
            m = rx.mark()
            rx.send("TF" + target)
            if not rx.wait_for("TF" + target, m, 2.5):
                # no event can also mean "already there"; ask to be sure
                line = rx.query("TF?", "TF", 1.5)
                if line != "TF" + target:
                    raise RuntimeError(f"receiver did not tune to {fmt_station(band, freq)} (got {line})")
        mode = "MANUAL" if mono else "AUTO"
        if band == "FM" and rx.state.get("tuner_mode") != mode:   # AM is mono anyway
            rx.send("TM" + mode)
            time.sleep(0.3)
        return recalled if recalled in PRESET_SLOTS else None

    def read_slot(self, slot):
        """Recall a preset and report what it tuned to."""
        rx = self.rx
        m = rx.mark()
        rx.send("TP" + slot)
        rx.wait_for("TP", m, 1.5)
        time.sleep(0.4)
        line = rx.query("TF?", "TF", 1.5)
        if line is None:
            raise RuntimeError(f"No answer from the receiver while reading {slot}.")
        rx.query("TM?", "TM", 1.0)
        time.sleep(0.2)
        return rx.state.get("tuner_band"), rx.state.get("tuner_freq"), rx.state.get("tuner_mode")

    def store_slot(self, slot, band, freq, mono, start, settle=3.0):
        """Store one station. start: {band: slot index memory mode opens on,
        or None if unknown}; updated in place. Returns the slot the receiver
        says it stored into and the TF value, or None if it didn't confirm."""
        rx = self.rx
        target = PRESET_SLOTS.index(slot)
        want = format_freq(freq)
        m = rx.mark()
        rx.send("TP" + slot)                  # recall: tells us its band
        if rx.wait_for("TF", m, 2.0) or rx.wait_for("TP", m, 0.5):
            time.sleep(0.4)
            rb = rx.state.get("tuner_band")
            if rb in ("FM", "AM"):
                start[rb] = target - target % 8
        # (no answer at all can mean it was on that preset already)
        if self._holds(slot, band, freq, mono):
            # Already there. (Re-storing it would be pointless, and the
            # receiver doesn't answer the second MEMORY in that case.)
            return (slot, want)
        time.sleep(0.4)
        recalled = self.tune(band, freq, mono)
        if recalled:
            # Changing band recalled that band's last preset, so that's
            # the row memory mode opens on.
            i = PRESET_SLOTS.index(recalled)
            start[band] = i - i % 8
        # The receiver ignores MEMORY if it comes too soon after tuning
        # (under ~2 s on the real unit), so give it time to settle.
        time.sleep(settle)
        cur = rx.state.get("tuner_preset")
        if cur in PRESET_SLOTS:
            # still on a recalled preset (the slot already held this
            # station, so no retune): memory mode opens right on it
            here = PRESET_SLOTS.index(cur)
        else:
            here = start.get(band)
            if here is None:
                here = target - target % 8    # a guess; SSTPN will tell
        k = (target - here) % 56
        step, k = ("TPUP", k) if k <= 28 else ("TPDOWN", 56 - k)
        m = rx.mark()
        rx.send("TPMEMORY")                   # STORING STATION
        rx.wait_for("TP", m, 2.0)
        # ...and anything sent within ~2 s of MEMORY is lost too.
        time.sleep(settle - 0.5)
        for n in range(k):
            m = rx.mark()
            rx.send(step)
            if n == 0 and rx.wait_for("TP", m, 0.9):
                # In memory mode TPUP/TPDOWN are silent; an answer means it
                # just recalled the next preset, i.e. memory mode isn't open.
                time.sleep(0.5)
                return "not_open"
            time.sleep(1.4 if n else 0.5)
        m = rx.mark()
        rx.send("TPMEMORY")                   # STORED
        hit, seen = self._wait_sstpn(m, 3.0)
        time.sleep(1.2)                       # it's slow to answer right after
        if not hit:
            # No readable SSTPN (none at all, or only fragments): look in
            # the slot itself.
            b, f, mode = self.read_slot(slot)
            if b in ("FM", "AM"):
                start[b] = target - target % 8
            if self._holds(slot, band, freq, mono):
                return (slot, want)
            return (None, None) if seen else None
        got = hit.group(1)
        i = PRESET_SLOTS.index(got)
        start[band] = i - i % 8
        return (got, hit.group(2))

    def _holds(self, slot, band, freq, mono):
        """Is the tuner sitting on preset slot, tuned to this station?"""
        st = self.rx.state
        f = st.get("tuner_freq")
        return (st.get("tuner_preset") == slot and st.get("tuner_band") == band
                and f is not None and format_freq(f) == format_freq(freq)
                and (band == "AM" or st.get("tuner_mode") == ("MANUAL" if mono else "AUTO")))

    def _wait_sstpn(self, after, timeout):
        """Wait for a whole SSTPN reply. The receiver sometimes sends it in
        pieces first ("SSTPNA1?", "009090", then the full line), so skip
        lines that don't parse. Returns (match or None, saw any SSTPN)."""
        end = time.time() + timeout
        seen = False
        while True:
            ev = self.rx.wait_event("SSTPN", after, max(0.0, end - time.time()))
            if not ev:
                return None, seen
            seen = True
            after = ev[0]
            hit = SSTPN_RE.match(ev[1])
            if hit:
                return hit, seen

    # --- jobs
    def write_presets(self, entries, verify=True):
        """entries: list of {slot, band, freq, mono} (skips empty ones)."""
        todo = [e for e in entries if e.get("freq")]
        total = len(todo)
        if not total:
            return {"written": 0}
        by_slot = {e["slot"]: e for e in todo}
        self.progress(0, total, "Switching to tuner…")
        self.ensure_tuner()
        start = {"FM": None, "AM": None}
        status = {}                           # slot -> (ok, why)
        queue = list(todo)
        tries = {}
        done = 0
        while queue:
            e = queue.pop(0)
            slot = e["slot"]
            tries[slot] = tries.get(slot, 0) + 1
            label = f"{slot} ← {fmt_station(e['band'], e['freq'])}"
            if not in_band(e["band"], e["freq"]):
                status[slot] = (False, "outside the band the tuner accepts")
                continue
            self.progress(min(done, total), total,
                          f"Storing {label}" + (" (again)" if tries[slot] > 1 else ""))
            try:
                got = self.store_slot(slot, e["band"], e["freq"], e.get("mono"), start,
                                      settle=3.0 + 2.0 * (tries[slot] - 1))
            except RuntimeError as err:
                got = None
                status[slot] = (False, str(err))
            if got == "not_open":
                got = None
            want = (slot, format_freq(e["freq"]))
            if got == want:
                status[slot] = (True, None)
                done += 1
                continue
            if got and got[0] and got[0] != slot:
                # it went into another slot; that one needs (re)writing too
                other = got[0]
                if other in by_slot and status.get(other, (False,))[0] and tries.get(other, 0) < 4:
                    status[other] = (False, "overwritten by mistake")
                    done -= 1
                    queue.append(by_slot[other])
            if tries[slot] < 3:
                queue.insert(0, e)
                time.sleep(1.5)
            elif slot not in status or status[slot][0]:
                status[slot] = (False, "no confirmation from the receiver" if got is None
                                else f"receiver stored {got[1]} in {got[0]}")
        self.progress(total, total, "Finished")
        results = [{"slot": e["slot"], "ok": status.get(e["slot"], (False,))[0],
                    "why": status.get(e["slot"], (False, "not attempted"))[1]} for e in todo]
        failed = [r["slot"] for r in results if not r["ok"]]
        return {"written": total - len(failed), "failed": failed, "results": results}

    def read_presets(self):
        self.progress(0, 56, "Switching to tuner…")
        self.ensure_tuner()
        out = []
        for i, slot in enumerate(PRESET_SLOTS):
            self.progress(i, 56, f"Reading {slot}")
            b, f, mode = self.read_slot(slot)
            out.append({"slot": slot, "band": b, "freq": f, "mono": mode == "MANUAL"})
        self.progress(56, 56, "Finished")
        return {"presets": out}

    def scan(self, band="FM"):
        """Seek through the band (AUTO mode + TFUP) and list what stops."""
        rx = self.rx
        self.progress(0, 0, "Switching to tuner…")
        self.ensure_tuner()
        orig = (rx.state.get("tuner_band"), rx.state.get("tuner_freq"))
        start = 87.5 if band == "FM" else 520
        self.tune(band, start, mono=False)       # AUTO mode = seek
        found, last = [], start
        tiny_steps = 0
        step_min = 0.25 if band == "FM" else 15
        for _ in range(150):
            self.progress(len(found), 0, f"Seeking… {len(found)} found, at {fmt_station(band, last)}")
            m = rx.mark()
            rx.send("TFUP")
            ev = rx.wait_event("TF", m, 15)
            if not ev:
                break
            # let the seek settle: wait until TF events stop for 1.5 s
            while True:
                nxt = rx.wait_event("TF", ev[0], 1.5)
                if not nxt:
                    break
                ev = nxt
            f = rx.state.get("tuner_freq")
            if f is None or f <= last:      # wrapped around: done
                break
            tiny_steps = tiny_steps + 1 if f - last < step_min else 0
            if tiny_steps >= 6:
                raise RuntimeError("The receiver steps one notch per TFUP instead of seeking, "
                                   "so it can't scan. Add stations by frequency instead.")
            found.append(f)
            last = f
        if orig[1] is not None:
            try:
                self.tune(orig[0] or band, orig[1])
            except Exception:
                pass
        return {"band": band, "stations": found}
