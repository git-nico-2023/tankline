"""Distance and output adapters for a Raspberry Pi or a local simulation."""

from contextlib import ExitStack
from threading import Event, Lock
from time import monotonic, monotonic_ns, sleep


class HardwareError(RuntimeError):
    """The hardware could not be initialized or controlled."""


class SensorError(HardwareError):
    """The sensor did not return a valid fresh reading."""


class SimulatedHardware:
    FILL_PERCENT_PER_SECOND = 1.4
    DRAIN_PERCENT_PER_SECOND = 0.035

    def __init__(self, tank_depth_cm: float, full_distance_cm: float):
        self._tank_depth_cm = tank_depth_cm
        self._full_distance_cm = full_distance_cm
        self._level = 68.0
        self._updated_at = monotonic()
        self._lock = Lock()
        self._paused = False
        self.pump_on = False
        self.buzzer_on = False
        self.alarm_led_on = False

    def _advance(self):
        now = monotonic()
        if not self._paused:
            speed = self.FILL_PERCENT_PER_SECOND if self.pump_on else -self.DRAIN_PERCENT_PER_SECOND
            self._level = max(0.0, min(100.0, self._level + speed * (now - self._updated_at)))
        self._updated_at = now

    def read_distance_cm(self) -> float:
        with self._lock:
            self._advance()
            return self._full_distance_cm + self._tank_depth_cm * (1 - self._level / 100)

    def set_water_level(self, percent: float):
        if not 0 <= percent <= 100:
            raise ValueError("The simulated water level must be between 0 and 100 percent.")
        with self._lock:
            self._level = percent
            self._updated_at = monotonic()

    def set_paused(self, paused: bool):
        with self._lock:
            self._advance()
            self._paused = paused

    def read_buttons(self) -> tuple[bool, bool]:
        return False, False

    def set_pump(self, enabled: bool):
        with self._lock:
            self._advance()
            self.pump_on = enabled

    def set_buzzer(self, enabled: bool):
        with self._lock:
            self.buzzer_on = enabled

    def set_alarm_led(self, enabled: bool):
        with self._lock:
            self.alarm_led_on = enabled

    def close(self):
        with self._lock:
            self._advance()
            self.pump_on = self.buzzer_on = self.alarm_led_on = False


class PiHardware:
    MIN_DISTANCE_CM = 2.0
    MAX_DISTANCE_CM = 400.0
    ECHO_TIMEOUT_SECONDS = 0.120
    MIN_TRIGGER_INTERVAL_SECONDS = 0.065
    SOUND_SPEED_CM_PER_SECOND = 34_300.0

    def __init__(
        self,
        trigger_pin: int = 23,
        echo_pin: int = 24,
        relay_pin: int = 17,
        buzzer_pin: int = 27,
        relay_active_low: bool = True,
        buzzer_active_low: bool = False,
        start_button_pin: int = 5,
        stop_button_pin: int = 6,
        pump_led_pin: int = 22,
        alarm_led_pin: int = 25,
    ):
        pins = (
            trigger_pin, echo_pin, relay_pin, buzzer_pin,
            start_button_pin, stop_button_pin, pump_led_pin, alarm_led_pin,
        )
        if len(set(pins)) != len(pins) or any(pin not in range(2, 28) for pin in pins):
            raise ValueError("Select distinct BCM GPIO pins between 2 and 27.")

        try:
            import lgpio
        except ImportError as error:
            raise HardwareError(
                "GPIO support requires python3-lgpio. Install it on Raspberry Pi OS "
                "and run this application with the system Python."
            ) from error

        self._gpio = lgpio
        self._trigger_pin = trigger_pin
        self._echo_pin = echo_pin
        self._relay_pin = relay_pin
        self._buzzer_pin = buzzer_pin
        self._start_button_pin = start_button_pin
        self._alarm_led_pin = alarm_led_pin
        self._relay_off = int(relay_active_low)
        self._buzzer_off = int(buzzer_active_low)
        self._io_lock = Lock()
        self._sample_lock = Lock()
        self._echo_lock = Lock()
        self._echo_ready = Event()
        self._sample_started_ns = None
        self._echo_rising_ns = None
        self._echo_pulse_ns = None
        self._last_trigger = 0.0
        self._closed = False

        try:
            with ExitStack() as cleanup:
                self._chip = lgpio.gpiochip_open(0)
                cleanup.callback(lgpio.gpiochip_close, self._chip)
                lgpio.group_claim_output(self._chip, [relay_pin, pump_led_pin], [self._relay_off, 0])
                cleanup.callback(lgpio.group_write, self._chip, relay_pin, self._relay_off)
                lgpio.gpio_claim_output(self._chip, buzzer_pin, self._buzzer_off)
                cleanup.callback(lgpio.gpio_write, self._chip, buzzer_pin, self._buzzer_off)
                lgpio.gpio_claim_output(self._chip, alarm_led_pin, 0)
                cleanup.callback(lgpio.gpio_write, self._chip, alarm_led_pin, 0)
                lgpio.group_claim_input(self._chip, [start_button_pin, stop_button_pin], lgpio.SET_PULL_UP)
                lgpio.gpio_claim_output(self._chip, trigger_pin, 0)
                lgpio.gpio_claim_alert(self._chip, echo_pin, lgpio.BOTH_EDGES)
                callback = lgpio.callback(self._chip, echo_pin, lgpio.BOTH_EDGES, self._on_echo)
                cleanup.callback(callback.cancel)
                self._cleanup = cleanup.pop_all()
        except (lgpio.error, OSError) as error:
            raise HardwareError(f"Could not initialize Raspberry Pi GPIO: {error}") from error

    def _on_echo(self, _chip: int, _pin: int, level: int, timestamp: int):
        with self._echo_lock:
            if self._sample_started_ns is None or timestamp < self._sample_started_ns:
                return
            if level == 1:
                self._echo_rising_ns = timestamp
            elif level == 0 and self._echo_rising_ns is not None:
                self._echo_pulse_ns = timestamp - self._echo_rising_ns
                self._sample_started_ns = None
                self._echo_ready.set()

    def read_distance_cm(self) -> float:
        # Button reads and relay writes can proceed while the sensor waits for its echo.
        with self._sample_lock:
            if self._closed:
                raise SensorError("The GPIO connection is closed.")
            remaining = self.MIN_TRIGGER_INTERVAL_SECONDS - (monotonic() - self._last_trigger)
            if remaining > 0:
                sleep(remaining)

            try:
                if self._gpio.gpio_read(self._chip, self._echo_pin):
                    raise SensorError("The ultrasonic ECHO line is stuck high.")

                with self._echo_lock:
                    self._echo_ready.clear()
                    self._echo_rising_ns = None
                    self._echo_pulse_ns = None
                    # Raspberry Pi OS uses CLOCK_MONOTONIC for GPIO edge timestamps.
                    self._sample_started_ns = monotonic_ns()

                self._last_trigger = monotonic()
                self._gpio.tx_pulse(self._chip, self._trigger_pin, 20, 100, pulse_cycles=1)
                if not self._echo_ready.wait(self.ECHO_TIMEOUT_SECONDS):
                    raise SensorError("The ultrasonic sensor did not return an echo.")
            except (self._gpio.error, OSError) as error:
                raise SensorError(f"Could not read the ultrasonic sensor: {error}") from error
            finally:
                with self._echo_lock:
                    self._sample_started_ns = None

            distance = self._echo_pulse_ns * self.SOUND_SPEED_CM_PER_SECOND / 2_000_000_000
            if not self.MIN_DISTANCE_CM <= distance <= self.MAX_DISTANCE_CM:
                raise SensorError("The echo is outside the ultrasonic sensor's 2–400 cm range.")
            return distance

    def read_buttons(self) -> tuple[bool, bool]:
        with self._io_lock:
            if self._closed:
                raise HardwareError("The GPIO connection is closed.")
            try:
                _, levels = self._gpio.group_read(self._chip, self._start_button_pin)
            except (self._gpio.error, OSError) as error:
                raise HardwareError(f"Could not read the control buttons: {error}") from error
            return not (levels & 1), not (levels & 2)

    def _set_output(self, pin: int, levels: int, *, group: bool = False):
        with self._io_lock:
            if self._closed:
                raise HardwareError("The GPIO connection is closed.")
            try:
                write = self._gpio.group_write if group else self._gpio.gpio_write
                write(self._chip, pin, levels)
            except (self._gpio.error, OSError) as error:
                raise HardwareError(f"Could not write Raspberry Pi GPIO {pin}: {error}") from error

    def set_pump(self, enabled: bool):
        relay_level = self._relay_off ^ int(enabled)
        pump_led_level = int(enabled)
        self._set_output(self._relay_pin, relay_level | (pump_led_level << 1), group=True)

    def set_buzzer(self, enabled: bool):
        self._set_output(self._buzzer_pin, self._buzzer_off ^ int(enabled))

    def set_alarm_led(self, enabled: bool):
        self._set_output(self._alarm_led_pin, int(enabled))

    def close(self):
        with self._sample_lock, self._io_lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._cleanup.close()
            except (self._gpio.error, OSError) as error:
                raise HardwareError(f"Could not cleanly close Raspberry Pi GPIO: {error}") from error
