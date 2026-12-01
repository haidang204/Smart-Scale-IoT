"""Read and parse the STM32 line protocol over UART5."""

import logging
import math
import time
from dataclasses import dataclass

import serial


PORT = "/dev/ttyAMA5"
BAUDRATE = 115200
LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class Event:
    kind: str
    state: str | None = None
    weight: float | None = None
    status: str | None = None


def parse_line(raw: bytes) -> Event | None:
    line = raw.decode("utf-8", errors="ignore").strip()
    if not line:
        return None

    if line in {"READY", "CALIBRATION_REQUIRED", "CALIBRATION_SAVED"}:
        return Event(kind=line)

    parts = line.split(",")
    if len(parts) == 2 and parts[0] == "STATE" and parts[1] in {
        "EMPTY", "MOVING", "STABLE"
    }:
        return Event(kind="STATE", state=parts[1])

    if len(parts) == 2 and parts == ["ERROR", "HX711"]:
        return Event(kind="ERROR", state="HX711")

    if len(parts) == 3 and parts[0] == "WEIGHT" and parts[2] == "STABLE":
        try:
            weight = float(parts[1])
        except ValueError:
            pass
        else:
            if math.isfinite(weight) and weight >= 0:
                return Event(kind="WEIGHT", weight=weight, status="STABLE")

    LOGGER.warning("Malformed UART packet: %r", line)
    return None


def read_events():
    """Yield valid events; reconnect after UART open or read errors."""
    while True:
        try:
            with serial.Serial(PORT, BAUDRATE, timeout=1) as connection:
                print(f"UART connected: {PORT}", flush=True)
                while True:
                    event = parse_line(connection.readline())
                    if event is not None:
                        yield event
        except (serial.SerialException, OSError) as exc:
            LOGGER.error("UART unavailable (%s): %s; retrying in 2 s", PORT, exc)
            time.sleep(2)
