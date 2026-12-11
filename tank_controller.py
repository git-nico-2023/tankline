"""Shared water-level and pump control for the web, buttons, and serial link."""

from collections import deque
from datetime import datetime, timezone
import json
import logging
import math
from threading import Lock, Thread
from time import monotonic

from tank_hardware import HardwareError, SensorError


class CommandError(ValueError):
    """An operator command that the current controller state cannot accept."""


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class EventJournal:
    def __init__(self, path):
        self.path = path
        self.recent = deque(maxlen=40)
        self.alarm = None
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8"):
            pass
        for event in self.read():
            self.recent.append(event)
            if event.get("alarm_code"):
                self.alarm = {
                    "code": event["alarm_code"],
                    "message": event["message"],
                    "timestamp": event["timestamp"],
                }
            if event.get("alarm_cleared"):
                self.alarm = None

    def read(self):
        with self.path.open(encoding="utf-8") as log:
            for line in log:
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    logging.error("Skipped an incomplete event in %s", self.path)

    def write(self, message, kind, **details):
        event = {"timestamp": timestamp(), "message": message, "kind": kind, **details}
        self.recent.append(event)
        with self.path.open("a", encoding="utf-8") as log:
            log.write(json.dumps(event) + "\n")
        return event


class TankController:
    def __init__(self, hardware, config, journal):
        self.hardware = hardware
        self.config = config
        self.journal = journal
        self.lock = Lock()
        self.closed = False
        self.simulated = config.hardware == "sim"
        self.level = None
        self.distance = None
        self.sampled_at = None
        self.history = deque(maxlen=180)
        self.mode = "manual" if journal.alarm else "auto"
        self.pump_on = False
        self.buzzer_on = False
        self.alarm_led = False
        self.alarm = journal.alarm
        self.journal_error = False
        self.sensor_error = None
        self.button_error = False
        self.run_started = None
        self.rise_started = None
        self.rise_baseline = None
        self.stop_held = False
        self.start_pressed_at = None
        self.start_handled = False
        self.simulation_paused = False

    def run(self, stop_event):
        sensor = Thread(target=self._watch_sensor, args=(stop_event,), daemon=True, name="tank-sensor")
        sensor.start()
        try:
            while not stop_event.is_set():
                with self.lock:
                    if self.closed:
                        return
                    self._poll_buttons(accept_start=True)
                    self._check_runtime()
                stop_event.wait(0.025)
        except Exception:
            self._fail_controller()
        finally:
            stop_event.set()
            sensor.join(timeout=2)

    def _watch_sensor(self, stop_event):
        try:
            while not stop_event.is_set():
                if self.simulated:
                    # Keep demo commands and samples in sequence. A simulated read is instantaneous.
                    with self.lock:
                        if self.closed:
                            return
                        self._sample(*self._read_sensor())
                else:
                    # Physical Stop and runtime protection keep running while the sensor waits for an echo.
                    reading = self._read_sensor()
                    with self.lock:
                        if self.closed:
                            return
                        self._sample(*reading)
                stop_event.wait(1)
        except Exception:
            self._fail_controller()
            stop_event.set()

    def _fail_controller(self):
        logging.exception("Tank controller loop stopped unexpectedly")
        with self.lock:
            self.closed = True
            self.level = self.distance = self.sampled_at = None
            self._trip("controller_fault", "Controller stopped. Restart and inspect the controller.")

    def _record(self, message, kind="info", **details):
        try:
            return self.journal.write(message, kind, **details)
        except OSError:
            if not self.journal_error:
                logging.exception("Cannot write the tank event log")
            self.journal_error = True
            return self.journal.recent[-1]

    def _condition(self):
        if self.pump_on is None or self.buzzer_on is None or self.alarm_led is None:
            return "output_fault"
        if self.alarm and self.alarm["code"] == "output_fault":
            return "output_fault"
        if self.level is None:
            return "sensor_fault"
        if self.alarm:
            return "pump_fault"
        if self.level >= self.config.high_threshold:
            return "high"
        if self.level <= self.config.low_threshold:
            return "low"
        return "normal"

    def _snapshot(self):
        return {
            "level_percent": None if self.level is None else round(self.level, 1),
            "distance_cm": None if self.distance is None else round(self.distance, 1),
            "pump_on": self.pump_on,
            "mode": self.mode,
            "condition": self._condition(),
            "low_threshold": self.config.low_threshold,
            "high_threshold": self.config.high_threshold,
            "buzzer_on": self.buzzer_on,
            "simulated": self.simulated,
            "simulation_paused": self.simulation_paused if self.simulated else None,
            "sampled_at": self.sampled_at,
            "alarm": self.alarm,
            "journal_error": self.journal_error,
            "history": list(self.history),
            "events": list(reversed(self.journal.recent)),
        }

    def status(self):
        with self.lock:
            return self._snapshot()

    def _latch(self, code, message):
        self.mode = "manual"
        if self.alarm:
            return
        event = self._record(message, "warning", alarm_code=code)
        self.alarm = {"code": code, "message": message, "timestamp": event["timestamp"]}

    def _set_pump(self, enabled, reason):
        if self.pump_on is enabled:
            return
        try:
            self.hardware.set_pump(enabled)
        except HardwareError:
            logging.exception("Pump relay output failed")
            self.pump_on = None
            try:
                self.hardware.set_pump(False)
                self.pump_on = False
            except HardwareError:
                logging.error("Could not confirm that the relay is off")
            self._latch("output_fault", "Relay output failed. Check the controller and wiring.")
            return
        self.pump_on = enabled
        if enabled:
            self.run_started = monotonic()
            self.rise_started = self.run_started
            self.rise_baseline = self.level
        else:
            self.run_started = self.rise_started = self.rise_baseline = None
        state = "on" if enabled else "off"
        self._record(f"Pump switched {state}. {reason}")

    def _trip(self, code, message):
        self._set_pump(False, message)
        self._latch(code, message)
        self._update_alerts()

    def _update_alerts(self):
        low_water = self.level is not None and self.level <= self.config.low_threshold
        warning = self.alarm is not None or self.level is None or low_water
        for attribute, setter in (("buzzer_on", self.hardware.set_buzzer),
                                  ("alarm_led", self.hardware.set_alarm_led)):
            if getattr(self, attribute) is warning:
                continue
            try:
                setter(warning)
                setattr(self, attribute, warning)
            except HardwareError:
                if getattr(self, attribute) is not None:
                    logging.exception("Alarm output failed")
                setattr(self, attribute, None)
                self._set_pump(False, "Alarm output failed.")
                self._latch("output_fault", "Alarm output failed. Check the controller and wiring.")
                warning = True

    def _poll_buttons(self, accept_start=False):
        try:
            start, stop = self.hardware.read_buttons()
        except HardwareError:
            if not self.button_error:
                self.button_error = True
                self._trip("button_fault", "Button input failed. Check the Start and Stop wiring.")
            return
        self.button_error = False
        if stop and not self.stop_held:
            self._set_pump(False, "Physical Stop pressed.")
            self._select_mode("manual", "Physical Stop pressed.")
        self.stop_held = stop
        if not accept_start:
            return
        if not start:
            self.start_pressed_at = None
            self.start_handled = False
            return
        if self.start_pressed_at is None:
            self.start_pressed_at = monotonic()
        if stop:
            self.start_handled = True
        if not self.start_handled and monotonic() - self.start_pressed_at >= 0.04:
            self.start_handled = True
            try:
                self._manual_start("Physical Start pressed.")
            except CommandError as error:
                self._record(f"Physical Start rejected. {error}", "warning")

    def _check_runtime(self):
        if self.pump_on and monotonic() - self.run_started >= self.config.max_run_seconds:
            self._trip("max_runtime", "Maximum pump runtime reached. Check the refill system.")

    def _read_sensor(self):
        try:
            distance = self.hardware.read_distance_cm()
            empty = self.config.full_distance_cm + self.config.tank_depth_cm
            if not math.isfinite(distance) or distance > empty + 5:
                raise SensorError("Echo is outside the calibrated tank. Check the sensor alignment and empty distance.")
        except SensorError as error:
            return None, str(error)
        return distance, None

    def _sample(self, distance, error):
        previous_level = self.level
        if error:
            self.distance = self.level = self.sampled_at = None
            if self.pump_on is not False:
                self._trip("sensor_fault", "Sensor lost while filling. Check the sensor before restarting.")
            if self.sensor_error is None:
                self._record(f"Sensor reading unavailable. {error}", "warning")
            self.sensor_error = error
            self._update_alerts()
            return

        if self.sensor_error is not None:
            self._record("Sensor reading restored.")
            self.sensor_error = None
        self.distance = distance
        self.level = min(100, max(0, (1 - (distance - self.config.full_distance_cm)
                                     / self.config.tank_depth_cm) * 100))
        self.sampled_at = timestamp()
        self.history.append({"timestamp": self.sampled_at, "level_percent": round(self.level, 1)})
        self._poll_buttons()
        self._check_runtime()
        low = self.config.low_threshold
        if self.level <= low and (previous_level is None or previous_level > low):
            self._record(f"Water reached the {low:g}% low threshold.", "warning")
        if previous_level is not None and previous_level <= low < self.level:
            self._record("Water rose above the low threshold.")

        self._apply_thresholds()
        if self.pump_on and monotonic() - self.rise_started >= self.config.dry_run_seconds:
            rise_cm = (self.level - self.rise_baseline) / 100 * self.config.tank_depth_cm
            if rise_cm < self.config.min_rise_cm:
                self._trip("dry_run", "Water level did not rise enough while filling. Check the water source and pump.")
            else:
                self.rise_started = monotonic()
                self.rise_baseline = self.level
        self._update_alerts()

    def _apply_thresholds(self):
        if self.alarm or self.level is None or self.stop_held or self.button_error:
            self._set_pump(False, "A controller interlock is active.")
        elif self.level >= self.config.high_threshold:
            self._set_pump(False, "Water reached the high threshold.")
        elif self.mode == "auto" and self.level <= self.config.low_threshold:
            self._set_pump(True, "Automatic refill started at the low threshold.")

    def _select_mode(self, mode, reason):
        if self.mode != mode:
            self.mode = mode
            self._record(f"{mode.capitalize()} mode selected. {reason}")

    def _manual_start(self, reason):
        self._require_ready()
        if self.level >= self.config.high_threshold:
            raise CommandError("Water is at or above the high threshold.")
        self._select_mode("manual", reason)
        self._set_pump(True, reason)
        self._update_alerts()
        if self.alarm:
            raise CommandError(self.alarm["message"])

    def _require_ready(self):
        if self.closed:
            raise CommandError("Controller is shutting down.")
        if self.stop_held or self.button_error:
            raise CommandError("Check that the physical Stop button is released and the inputs work.")
        if self.alarm:
            raise CommandError("Acknowledge the safety alarm before starting or selecting Auto.")
        if self.level is None:
            raise CommandError("A valid sensor reading is required.")

    def pump_action(self, action):
        if action not in ("on", "off", "auto"):
            raise CommandError("Choose on, off, or auto.")
        with self.lock:
            if self.closed:
                raise CommandError("Controller is shutting down.")
            if action == "off":
                self._set_pump(False, "Operator stop requested.")
                self._select_mode("manual", "Operator stop requested.")
                if self.pump_on is None:
                    self._update_alerts()
                    raise CommandError("Cannot confirm relay shutdown. Disconnect the low-voltage load and check the controller.")
            else:
                self._poll_buttons()
                if action == "on":
                    self._manual_start("Operator start requested.")
                else:
                    self._require_ready()
                    self._select_mode("auto", "Operator selected automatic refill.")
                    self._apply_thresholds()
            self._update_alerts()
            return self._snapshot()

    def acknowledge(self):
        with self.lock:
            if self.closed:
                raise CommandError("Controller is shutting down.")
            if self.alarm is None:
                return self._snapshot()
            self._poll_buttons()
            self._set_pump(False, "Alarm acknowledgement requested.")
            if self.level is None or self.pump_on is not False or self.button_error:
                raise CommandError("Restore the sensor and confirm the controller outputs before acknowledging.")
            self.mode = "manual"
            self._record("Safety alarm acknowledged. Pump remains off.", alarm_cleared=True)
            self.alarm = None
            self._update_alerts()
            return self._snapshot()

    def simulate(self, settings):
        if not self.simulated:
            raise CommandError("Simulation controls are available in demo mode only.")
        if set(settings) == {"level_percent"}:
            level = settings["level_percent"]
            if type(level) not in (int, float) or not 0 <= level <= 100 or not math.isfinite(level):
                raise CommandError("Set a water level from 0 to 100%.")
        elif set(settings) != {"no_rise"} or type(settings["no_rise"]) is not bool:
            raise CommandError("Set level_percent or no_rise.")
        with self.lock:
            if self.closed:
                raise CommandError("Controller is shutting down.")
            if "level_percent" in settings:
                self.hardware.set_water_level(level)
                self._sample(*self._read_sensor())
            else:
                self.simulation_paused = settings["no_rise"]
                self.hardware.set_paused(self.simulation_paused)
            return self._snapshot()

    def shutdown(self):
        with self.lock:
            self.closed = True
            self._set_pump(False, "Controller shutting down.")
            self.hardware.close()
