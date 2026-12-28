#!/usr/bin/env python3
"""Web remote for a Denon AVR-2307CI over RS-232.

    python3 denon_remote.py                 # auto-picks /dev/ttyUSB0 etc.
    python3 denon_remote.py --port /dev/ttyS0   # a built-in or PCIe serial port
    python3 denon_remote.py --sim           # fake receiver, no hardware
    python3 denon_remote.py --lan           # also reachable from your phone

Then open http://localhost:8023
Needs pyserial (sudo apt install python3-serial) for a real receiver.
"""

import argparse
import copy
import glob
import json
import os
import queue
import signal
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from denon_avr.avr import (INPUTS, PRESET_SLOTS, SURROUND_MODES, Receiver,
                           SerialTransport, SimTransport, db_to_mv)
from denon_avr.tasks import TaskRunner

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.environ.get("DENON_CONFIG") or os.path.expanduser(
    "~/.config/denon-avr2307/config.json")

DEFAULT_CONFIG = {
    "port": "",
    "max_volume_db": 0.0,       # safety cap for the slider and + button
    "volume_step_db": 1.0,
    "inputs": {
        "CD":       {"show": True,  "label": "CD Player"},
        "DVD":      {"show": True,  "label": "Computer"},
        "TV":       {"show": False, "label": "TV/DBS"},
        "V.AUX":    {"show": True,  "label": "Phone (front)"},
        "TUNER":    {"show": True,  "label": "Radio"},
        "PHONO":    {"show": False, "label": "Phono"},
        "VCR-1":    {"show": True,  "label": "Blu-ray"},
        "VCR-2":    {"show": False, "label": "VCR-2"},
        "CDR/TAPE": {"show": False, "label": "CDR/Tape"},
    },
    "surround_shown": [m for m, _ in SURROUND_MODES],
    "presets": [{"slot": s, "band": "FM", "freq": None, "name": "", "mono": False}
                for s in PRESET_SLOTS],
}


class Config:
    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.data = copy.deepcopy(DEFAULT_CONFIG)
        if os.path.exists(path):
            try:
                with open(path) as f:
                    saved = json.load(f)
                self.data.update(saved)
                for k, v in DEFAULT_CONFIG["inputs"].items():
                    self.data["inputs"].setdefault(k, v)
            except Exception as e:
                print(f"warning: could not read {path}: {e}", file=sys.stderr)

    def get(self, k, default=None):
        return self.data.get(k, default)

    def set(self, k, v):
        with self.lock:
            self.data[k] = v
            self.save()

    def update(self, d):
        with self.lock:
            for k, v in d.items():
                if k in DEFAULT_CONFIG:
                    self.data[k] = v
            self.save()

    def save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.data, f, indent=1)
        os.replace(tmp, self.path)


def real_ttyS():
    """Built-in and PCIe serial ports that actually exist. Linux makes
    /dev/ttyS0..31 placeholders; the real ones have a non-zero UART type."""
    out = []
    for t in glob.glob("/sys/class/tty/ttyS*"):
        try:
            with open(os.path.join(t, "type")) as f:
                if f.read().strip() != "0":
                    out.append("/dev/" + os.path.basename(t))
        except OSError:
            pass
    return sorted(out, key=lambda p: int(p[9:]))


def find_ports():
    return (sorted(glob.glob("/dev/ttyUSB*") + glob.glob("/dev/ttyACM*")) +
            sorted(glob.glob("/dev/serial/by-id/*")) + real_ttyS())


class App:
    def __init__(self, args):
        self.config = Config(CONFIG_PATH)
        self.sim = args.sim
        port = args.port or self.config.get("port") or next(
            (p for p in find_ports() if "ttyUSB" in p), "/dev/ttyUSB0")
        self.port = port
        self.rx = Receiver(self.make_transport)
        self.tasks = TaskRunner(self.rx, self.config)

    def make_transport(self):
        return SimTransport() if self.sim else SerialTransport(self.port)

    def set_port(self, port):
        self.sim = port == "simulator"
        if not self.sim:
            self.port = port
            self.config.set("port", port)
        self.rx.connected = False
        self.rx.responding = None
        self.rx.reconnect(self.make_transport)

    def snapshot(self):
        return {
            "connected": self.rx.connected,
            "responding": self.rx.responding,
            "error": self.rx.error,
            "port": "simulator" if self.sim else self.port,
            "state": self.rx.state,
            "config": self.config.data,
            "task": self.tasks.status,
            "log": list(self.rx.log)[-80:],
            "inputs": INPUTS,
            "surround_modes": SURROUND_MODES,
            "ports": find_ports(),
        }

    # Commands from the page go through here so the volume cap holds.
    def command(self, cmd):
        cmd = cmd.strip().upper()
        if not cmd or len(cmd) > 40 or any(ord(c) < 0x20 or ord(c) > 0x7E for c in cmd):
            raise ValueError("bad command")
        cap = float(self.config.get("max_volume_db", 0))
        vol = self.rx.state.get("volume")
        if cmd == "MVUP" and vol is not None and vol + 0.5 > cap:
            return
        if cmd.startswith("MV") and cmd[2:].isdigit() and cmd[2:] != "99":
            p = cmd[2:]
            db = int(p[:2]) - 80 + (0.5 if len(p) == 3 else 0)
            if db > cap:
                cmd = "MV" + db_to_mv(cap)
        if self.tasks.busy() and cmd[:2] in ("SI", "TF", "TP", "TM", "PW"):
            raise RuntimeError("a tuner job is running; cancel it first")
        self.rx.send(cmd)


def make_handler(app):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _json(self, obj, code=200):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"{}")

        def do_GET(self):
            if self.path in ("/", "/index.html"):
                with open(os.path.join(HERE, "denon_avr", "static", "index.html"), "rb") as f:
                    body = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/api/state":
                self._json(app.snapshot())
            elif self.path == "/api/events":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                q = queue.Queue(maxsize=1000)
                app.rx.subscribe(q)
                try:
                    while True:
                        try:
                            msg = q.get(timeout=15)
                            data = json.dumps(msg)
                            self.wfile.write(f"data: {data}\n\n".encode())
                        except queue.Empty:
                            self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    app.rx.unsubscribe(q)
            else:
                self._json({"error": "not found"}, 404)

        def do_POST(self):
            try:
                b = self._body()
                p = self.path
                if p == "/api/cmd":
                    for c in b.get("cmds") or [b["cmd"]]:
                        app.command(c)
                elif p == "/api/refresh":
                    threading.Thread(target=app.rx.refresh, daemon=True).start()
                elif p == "/api/config":
                    app.config.update(b)
                elif p == "/api/port":
                    app.set_port(b["port"])
                elif p == "/api/task/scan":
                    app.tasks.start("scan", app.tasks.scan, b.get("band", "FM"))
                elif p == "/api/task/write":
                    entries = b.get("entries") or app.config.get("presets")
                    app.tasks.start("write", app.tasks.write_presets, entries,
                                    b.get("verify", True))
                elif p == "/api/task/read":
                    app.tasks.start("read", app.tasks.read_presets)
                elif p == "/api/task/cancel":
                    app.tasks.cancel()
                else:
                    return self._json({"error": "not found"}, 404)
                self._json({"ok": True})
            except Exception as e:
                self._json({"ok": False, "error": str(e)}, 400)

    return H


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", help="serial device, e.g. /dev/ttyUSB0")
    ap.add_argument("--sim", action="store_true", help="use the built-in fake receiver")
    ap.add_argument("--http", type=int, default=8023, help="web port (default 8023)")
    ap.add_argument("--lan", action="store_true",
                    help="listen on all interfaces so phones on your network can use it")
    args = ap.parse_args()
    app = App(args)
    app.rx.start()
    host = "0.0.0.0" if args.lan else "127.0.0.1"
    srv = ThreadingHTTPServer((host, args.http), make_handler(app))
    srv.daemon_threads = True
    print(f"Denon remote on http://{'<this-computer>' if args.lan else 'localhost'}:{args.http}"
          f"  (receiver: {'simulator' if app.sim else app.port})")
    def on_term(*_):
        raise KeyboardInterrupt      # systemctl stop: shut down like Ctrl+C
    signal.signal(signal.SIGTERM, on_term)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if app.tasks.busy():
            # let a preset job stop at its next step and put the volume back
            print("Stopping the running job…")
            app.tasks.cancel()
            try:
                app.tasks.thread.join(30)
            except KeyboardInterrupt:
                pass
        app.rx.stop()


if __name__ == "__main__":
    main()
