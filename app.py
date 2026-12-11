"""Run the Tankline HTTP dashboard and autonomous tank controller."""

import argparse
import csv
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
import json
import logging
import math
from pathlib import Path
import signal
from threading import Event, Thread
from urllib.parse import urlsplit

from tank_controller import CommandError, EventJournal, TankController
from tank_hardware import HardwareError, PiHardware, SimulatedHardware
from tank_serial import SerialSetupError, open_serial, serve_serial


ROOT = Path(__file__).resolve().parent
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/dashboard": ("dashboard.html", "text/html; charset=utf-8"),
    "/dashboard/": ("dashboard.html", "text/html; charset=utf-8"),
    "/home.css": ("home.css", "text/css; charset=utf-8"),
    "/dashboard.css": ("dashboard.css", "text/css; charset=utf-8"),
    "/dashboard.js": ("dashboard.js", "text/javascript; charset=utf-8"),
    "/tank-hero.jpg": ("tank-hero.jpg", "image/jpeg"),
}


class TankHTTPHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        logging.debug(format, *args)

    def _send(self, status, content, content_type, *, download=False, body=True):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'")
        if download:
            self.send_header("Content-Disposition", 'attachment; filename="tankline-events.csv"')
        self.end_headers()
        if body:
            self.wfile.write(content)

    def _json(self, status, data, *, body=True):
        self._send(status, json.dumps(data, allow_nan=False).encode("utf-8"),
                   "application/json; charset=utf-8", body=body)

    def _get(self, *, body):
        path = urlsplit(self.path).path
        if path == "/api/status":
            self._json(200, self.server.controller.status(), body=body)
            return
        if path == "/api/events.csv":
            content = StringIO(newline="")
            writer = csv.writer(content)
            writer.writerow(("timestamp_utc", "severity", "message"))
            for event in self.server.controller.journal.read():
                writer.writerow((event["timestamp"], event["kind"], event["message"]))
            self._send(200, content.getvalue().encode("utf-8"), "text/csv; charset=utf-8",
                       download=True, body=body)
            return
        if path in ASSETS:
            name, content_type = ASSETS[path]
            self._send(200, (ROOT / "web" / name).read_bytes(), content_type, body=body)
        else:
            self._json(404, {"error": "Page not found."}, body=body)

    def do_GET(self):
        self._get(body=True)

    def do_HEAD(self):
        self._get(body=False)

    def do_POST(self):
        path = urlsplit(self.path).path
        if path not in ("/api/pump", "/api/alarm", "/api/simulation"):
            self._json(404, {"error": "Command not found."})
            return

        origin = self.headers.get("Origin")
        if origin and origin != f"http://{self.headers.get('Host')}":
            self._json(403, {"error": "Open the dashboard on the controller to send commands."})
            return
        if self.headers.get_content_type() != "application/json":
            self._json(415, {"error": "Send an application/json request."})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 1024:
                raise ValueError
            self.connection.settimeout(5)
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError
        except (ValueError, RecursionError, TimeoutError):
            self._json(400, {"error": "Send a JSON object of up to 1024 bytes."})
            return

        controller = self.server.controller
        try:
            if path == "/api/pump":
                result = controller.pump_action(data.get("action"))
            elif path == "/api/alarm":
                if data.get("action") != "acknowledge":
                    raise CommandError("Choose acknowledge to clear the alarm.")
                result = controller.acknowledge()
            else:
                result = controller.simulate(data)
        except CommandError as error:
            self._json(409, {"error": str(error)})
            return
        self._json(200, result)


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hardware", choices=("sim", "pi"), default="sim")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--tank-depth-cm", type=float, default=100)
    parser.add_argument("--full-distance-cm", type=float, default=10)
    parser.add_argument("--low-threshold", type=float, default=25)
    parser.add_argument("--high-threshold", type=float, default=90)
    parser.add_argument("--max-run-seconds", type=float, default=180)
    parser.add_argument("--dry-run-seconds", type=float, default=30)
    parser.add_argument("--min-rise-cm", type=float, default=5)
    parser.add_argument("--relay-active-high", action="store_true")
    parser.add_argument("--serial-port", help="Optional port, e.g. /dev/serial0 or COM3")
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data")
    args = parser.parse_args()
    if not 0 <= args.low_threshold < args.high_threshold <= 100:
        parser.error("thresholds must satisfy 0 <= low < high <= 100")
    if not 2 <= args.full_distance_cm < args.full_distance_cm + args.tank_depth_cm <= 400:
        parser.error("full and empty distances must differ and lie within the HC-SR04's 2–400 cm range")
    if not 0 < args.min_rise_cm <= args.tank_depth_cm:
        parser.error("minimum rise must be positive and at most the usable tank depth")
    if not all(math.isfinite(value) and value > 0 for value in (args.max_run_seconds, args.dry_run_seconds)):
        parser.error("runtime limits must be positive and finite")
    if not 1 <= args.port <= 65535:
        parser.error("port must be between 1 and 65535")
    return args


def terminate(_signum, _frame):
    raise SystemExit(0)


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args = arguments()
    stop_event = Event()
    sampler = serial_worker = serial_connection = hardware = controller = None
    signal.signal(signal.SIGTERM, terminate)
    try:
        journal = EventJournal(args.data_dir / f"{args.hardware}-events.jsonl")
        with ThreadingHTTPServer((args.host, args.port), TankHTTPHandler) as server:
            if args.serial_port:
                serial_connection = open_serial(args.serial_port)
            hardware = (PiHardware(relay_active_low=not args.relay_active_high) if args.hardware == "pi"
                        else SimulatedHardware(args.tank_depth_cm, args.full_distance_cm))
            controller = TankController(hardware, args, journal)
            server.controller = controller
            sampler = Thread(target=controller.run, args=(stop_event,), daemon=True, name="tank-sampling")
            sampler.start()
            if serial_connection:
                serial_worker = Thread(target=serve_serial, args=(controller, serial_connection, stop_event),
                                       daemon=True, name="tank-serial")
                serial_worker.start()
            logging.info("Tankline running in %s mode at http://%s:%d", args.hardware, args.host, args.port)
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    except (OSError, HardwareError, SerialSetupError) as error:
        logging.error("Tankline could not run: %s", error)
        return 1
    finally:
        stop_event.set()
        if controller:
            controller.shutdown()
        elif hardware:
            hardware.close()
        if sampler:
            sampler.join(timeout=2)
        if serial_worker:
            serial_worker.join(timeout=2)
        elif serial_connection:
            serial_connection.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
