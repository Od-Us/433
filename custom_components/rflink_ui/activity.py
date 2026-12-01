"""433 MHz radio activity seen by the gateway (no Home Assistant import).

Every received signal is timestamped in one of three categories:

* ``decoded``: frame decoded by the RFLink firmware (any device, neighbours
  included);
* ``known``: decoded frame of a device configured in the integration (main
  id, additional id, or command of a learned button);
* ``raw``: frame the firmware does not decode, only reported while the raw
  pulse mode (RFDEBUG / RFUDEBUG) is on.

From a sliding window (one hour by default) the module computes rates,
the busiest minute, an estimate of the time the channel is busy and of the
probability that one of our transmissions collides with another signal.

Collision model (classic ALOHA): signals arrive at random at ``rate`` per
second and each occupies the channel for ``airtime`` seconds; a transmission
of ``airtime`` seconds is disturbed if another signal starts during the
``2 x airtime`` around it: P = 1 - exp(-2 x rate x airtime).
The airtime is measured on raw pulse lines when there are some, otherwise a
typical value is assumed (one 433 MHz burst with its repetitions).
"""

from __future__ import annotations

import math
import time
from collections import deque

DECODED = "decoded"
KNOWN = "known"
RAW = "raw"
CATEGORIES = (DECODED, KNOWN, RAW)

WINDOW = 3600.0  # seconds
MAX_EVENTS = 50_000  # per category, memory bound
DEFAULT_AIRTIME = 0.15  # s, typical burst of a 433 MHz remote or sensor


class RFActivity:
    """Sliding window counters of the radio activity."""

    def __init__(self, window: float = WINDOW) -> None:
        self.window = window
        self.started = time.time()
        self._events: dict[str, deque[float]] = {
            category: deque(maxlen=MAX_EVENTS) for category in CATEGORIES
        }
        # Measured durations of raw frames (seconds), most recent first used.
        self._airtimes: deque[float] = deque(maxlen=200)

    def record(self, category: str, ts: float | None = None) -> None:
        self._events[category].append(time.time() if ts is None else ts)

    def record_airtime(self, pulses_us: list[int]) -> None:
        """Duration of a raw capture, minus its final silence."""
        values = list(pulses_us)
        if len(values) % 2 == 0 and values:
            values.pop()  # trailing space: the gap after the frame
        total = sum(values) / 1_000_000
        if total > 0:
            self._airtimes.append(min(total, 2.0))

    def _count(self, category: str, since: float) -> int:
        events = self._events[category]
        while events and events[0] < since - self.window:
            events.popleft()
        return sum(1 for ts in events if ts >= since)

    def airtime(self) -> tuple[float, bool]:
        """(average airtime in seconds, measured?)."""
        if self._airtimes:
            return sum(self._airtimes) / len(self._airtimes), True
        return DEFAULT_AIRTIME, False

    def summary(self, now: float | None = None) -> dict[str, float | int | bool]:
        """Rates over the window, per hour, and derived indicators."""
        now = time.time() if now is None else now
        since = now - self.window
        # Rate over the elapsed time when the window is not full yet.
        elapsed = max(60.0, min(self.window, now - self.started))
        per_hour = 3600.0 / elapsed
        decoded = self._count(DECODED, since)
        known = min(self._count(KNOWN, since), decoded)
        raw = self._count(RAW, since)
        total = decoded + raw

        # Busiest minute of the window, all signals.
        minutes: dict[int, int] = {}
        for category in (DECODED, RAW):
            for ts in self._events[category]:
                if ts >= since:
                    minute = int(ts // 60)
                    minutes[minute] = minutes.get(minute, 0) + 1
        peak = max(minutes.values(), default=0)

        airtime, measured = self.airtime()
        rate = total / elapsed  # signals per second
        occupancy = min(1.0, rate * airtime)
        collision = 1 - math.exp(-2 * rate * airtime)
        # Same model on the busiest minute: worst case of the window.
        peak_collision = 1 - math.exp(-2 * (peak / 60.0) * airtime)
        return {
            "total": round(total * per_hour),
            "decoded": round(decoded * per_hour),
            "known": round(known * per_hour),
            "other": round((decoded - known) * per_hour),
            "raw": round(raw * per_hour),
            "peak_per_minute": peak,
            "occupancy": round(occupancy * 100, 2),
            "collision": round(collision * 100, 2),
            "peak_collision": round(peak_collision * 100, 2),
            "airtime_ms": round(airtime * 1000),
            "airtime_measured": measured,
            "window_minutes": round(elapsed / 60),
        }


def saturation_level(summary: dict[str, float | int | bool]) -> str:
    """Plain level from the collision risks: low / moderate / high / saturated."""
    risk = max(float(summary["collision"]), float(summary["peak_collision"]) / 2)
    if risk < 1:
        return "low"
    if risk < 5:
        return "moderate"
    if risk < 15:
        return "high"
    return "saturated"
