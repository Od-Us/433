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
MAX_SOURCES = 300  # unknown emitters followed at the same time
MAX_SOURCE_EVENTS = 5_000

# Per emitter level, signals per hour. A weather sensor sends every 30 to
# 60 s (60 to 120/h); a door contact or a remote a few times a day.
TALKER_LEVELS = ((60, "low"), (240, "moderate"), (900, "high"))
TALKER_EXCESSIVE = "excessive"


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
        # Decoded emitters not configured in the integration (neighbours).
        self._sources: dict[str, deque[float]] = {}
        self._source_info: dict[str, dict[str, str | None]] = {}
        # Frames of our own devices, by device (primary id).
        self._devices: dict[str, deque[float]] = {}
        self._device_last: dict[str, float] = {}

    def record_device(self, device: str, ts: float | None = None) -> None:
        """A decoded frame of one of our configured devices."""
        ts = time.time() if ts is None else ts
        events = self._devices.get(device)
        if events is None:
            events = self._devices[device] = deque(maxlen=MAX_SOURCE_EVENTS)
        events.append(ts)
        self._device_last[device] = ts

    def device_stats(
        self, device: str, now: float | None = None
    ) -> dict[str, str | float | int | None]:
        """Activity of one of our devices over the window (rate per hour)."""
        now = time.time() if now is None else now
        since = now - self.window
        events = self._devices.get(device)
        if events is not None:
            while events and events[0] < since:
                events.popleft()
        count = len(events) if events else 0
        elapsed = max(60.0, min(self.window, now - self.started))
        rate = round(count * 3600.0 / elapsed)
        total = self._count(DECODED, since) + self._count(RAW, since)
        return {
            "count": count,
            "per_hour": rate,
            "share": round(100 * count / total, 1) if total else 0.0,
            "level": talker_level(rate) if count else "silent",
            "last_seen": self._device_last.get(device),
            "window_minutes": round(elapsed / 60),
        }

    def record_unknown(
        self,
        source: str,
        protocol: str | None = None,
        device_type: str | None = None,
        ts: float | None = None,
    ) -> None:
        """A decoded frame of an emitter that is not one of our devices."""
        ts = time.time() if ts is None else ts
        events = self._sources.get(source)
        if events is None:
            if len(self._sources) >= MAX_SOURCES:
                self._prune_sources(ts)
            if len(self._sources) >= MAX_SOURCES:
                # Drop the emitter heard least recently.
                oldest = min(self._sources, key=lambda k: self._sources[k][-1])
                self._forget(oldest)
            events = self._sources[source] = deque(maxlen=MAX_SOURCE_EVENTS)
        events.append(ts)
        self._source_info[source] = {"protocol": protocol, "type": device_type}

    def _forget(self, source: str) -> None:
        self._sources.pop(source, None)
        self._source_info.pop(source, None)

    def _prune_sources(self, now: float) -> None:
        since = now - self.window
        for source in list(self._sources):
            events = self._sources[source]
            while events and events[0] < since:
                events.popleft()
            if not events:
                self._forget(source)

    def talkers(
        self, now: float | None = None, limit: int = 10
    ) -> tuple[int, list[dict[str, str | float | int | None]]]:
        """(number of unknown emitters heard, the most active ones first).

        Rates are per hour, extrapolated while the window is not full yet.
        ``share`` is the part of all the signals heard, in percent.
        """
        now = time.time() if now is None else now
        self._prune_sources(now)
        elapsed = max(60.0, min(self.window, now - self.started))
        per_hour = 3600.0 / elapsed
        since = now - self.window
        total = self._count(DECODED, since) + self._count(RAW, since)
        rows = []
        for source, events in self._sources.items():
            count = len(events)
            rate = round(count * per_hour)
            info = self._source_info.get(source, {})
            rows.append(
                {
                    "id": source,
                    "protocol": info.get("protocol"),
                    "type": info.get("type"),
                    "count": count,
                    "per_hour": rate,
                    "share": round(100 * count / total, 1) if total else 0.0,
                    "level": talker_level(rate),
                    "last_seen": events[-1],
                    "first_seen": events[0],
                }
            )
        rows.sort(key=lambda r: (-int(r["count"]), -float(r["last_seen"])))
        return len(rows), rows[:limit]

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


def talker_level(per_hour: float) -> str:
    """Activity level of one emitter: low / moderate / high / excessive."""
    for limit, level in TALKER_LEVELS:
        if per_hour < limit:
            return level
    return TALKER_EXCESSIVE
