"""Optional newline-delimited command interface for a local serial terminal."""

from contextlib import suppress
import json
import logging

from tank_hardware import HardwareError


MAX_COMMAND_BYTES = 64
LOGGER = logging.getLogger(__name__)


class SerialSetupError(RuntimeError):
    """The optional serial interface could not start."""


def open_serial(port: str):
    try:
        import serial
    except ImportError as error:
        raise SerialSetupError(
            "The serial interface requires pySerial. Install python3-serial on Raspberry Pi OS."
        ) from error

    try:
        return serial.Serial(port, baudrate=115200, timeout=0.2, write_timeout=0.5)
    except (OSError, ValueError) as error:
        raise SerialSetupError(f"Could not open serial device {port}: {error}") from error


def _reply(controller, command: bytes) -> dict:
    try:
        if command == b"STATUS":
            status = controller.status()
        elif command == b"ACK":
            status = controller.acknowledge()
        elif command in (b"ON", b"OFF", b"AUTO"):
            status = controller.pump_action(command.decode("ascii").lower())
        else:
            return {"ok": False, "error": "Send STATUS, ON, OFF, AUTO or ACK."}
    except (ValueError, HardwareError) as error:
        return {"ok": False, "error": str(error)}
    summary = {key: value for key, value in status.items() if key not in ("history", "events")}
    return {"ok": True, "status": summary}


def serve_serial(controller, connection, stop_event):
    """Process complete commands until shutdown, retrying a disconnected port."""
    line = bytearray()
    too_long = False
    try:
        while not stop_event.is_set():
            if not connection.is_open:
                if stop_event.wait(1.0):
                    break
                try:
                    connection.open()
                except OSError:
                    continue
                LOGGER.info("Serial device %s reconnected.", connection.port)

            try:
                chunk = connection.read(max(1, min(256, connection.in_waiting)))
                for byte in chunk:
                    if stop_event.is_set():
                        break
                    if byte != 10:
                        if len(line) < MAX_COMMAND_BYTES:
                            line.append(byte)
                        else:
                            too_long = True
                        continue

                    command = bytes(line).strip().upper()
                    line.clear()
                    if too_long:
                        reply = {"ok": False, "error": "Serial command exceeds 64 bytes."}
                        too_long = False
                    elif command:
                        reply = _reply(controller, command)
                    else:
                        continue
                    connection.write((json.dumps(reply, separators=(",", ":")) + "\n").encode("ascii"))
            except OSError as error:
                LOGGER.warning("Serial device %s disconnected: %s", connection.port, error)
                with suppress(OSError):
                    connection.close()
                line.clear()
                too_long = False
    finally:
        with suppress(OSError):
            connection.close()
