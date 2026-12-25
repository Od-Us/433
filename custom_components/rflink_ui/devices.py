"""Helpers about configured devices and their additional ids (aliases).

No Home Assistant import: unit tested in ``tests_unit``.

A device is stored in the options as either a plain name (legacy) or a dict::

    {"name": "Garden", "aliases": ["Oregon TempHygro_0B12"], ...}

Packets received for the primary id or any alias update the same entities.
Commands are always sent with the primary id.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from .const import (
    CONF_RELAY_FROM,
    CONF_TX_ESP_REPEATS,
    CONF_TX_REPEATS,
    CONF_TX_VIA,
    DEVICE_OPTION_KEYS,
    OPT_BINARY_SENSORS,
    OPT_BUTTONS,
    OPT_EVENTS,
    OPT_SENSORS,
    TX_RFLINK,
)
from .protocol import (
    KIND_DEVICE,
    TYPE_SENSOR,
    decode_sensor_values,
)

CONF_ALIASES = "aliases"


def device_aliases(config: Any) -> list[str]:
    """Return the additional ids of a device config."""
    if isinstance(config, Mapping):
        return [str(a) for a in config.get(CONF_ALIASES) or [] if a]
    return []


def with_aliases(config: Any, aliases: Iterable[str]) -> Any:
    """Return a copy of ``config`` with ``aliases`` (converting legacy strings)."""
    aliases = list(dict.fromkeys(a for a in aliases if a))
    if isinstance(config, Mapping):
        new = dict(config)
    else:
        new = {"name": str(config)}
    if aliases:
        new[CONF_ALIASES] = aliases
    else:
        new.pop(CONF_ALIASES, None)
    return new


def id_index(options: Mapping[str, Any]) -> dict[str, tuple[str, str]]:
    """Map every configured id (primary and alias) to (options key, primary id)."""
    index: dict[str, tuple[str, str]] = {}
    for key in DEVICE_OPTION_KEYS:
        for device_id, config in options.get(key, {}).items():
            index[device_id] = (key, device_id)
            for alias in device_aliases(config):
                index.setdefault(alias, (key, device_id))
    return index


def _remainder_parts(device_id: str, protocol: str) -> int:
    """Number of parts after ``protocol_`` (0 if the id is of another protocol)."""
    prefix = f"{protocol}_"
    if not protocol or not device_id.startswith(prefix):
        return 0
    rest = device_id[len(prefix) :]
    return len(rest.split("_")) if rest and all(rest.split("_")) else 0


def alias_for(
    option_key: str,
    device_id: str,
    seen_id: str,
    seen_type: str | None,
    seen_protocol: str | None = None,
) -> str | None:
    """Return the id to store as an alias of ``device_id`` for a received id.

    Returns None when the received device cannot be an alias (other protocol,
    other kind of packets).
    """
    protocol = seen_protocol or (
        seen_id.rsplit("_", 1)[0]
        if seen_type == TYPE_SENSOR
        else seen_id.rsplit("_", 2)[0]
    )
    parts = _remainder_parts(device_id, protocol)
    if parts not in (1, 2):
        return None

    if seen_type == TYPE_SENSOR:
        # Sensor-style packets are routed on protocol_id.
        if option_key != OPT_SENSORS and not (
            option_key in (OPT_BINARY_SENSORS, OPT_EVENTS) and parts == 1
        ):
            return None
        candidate = seen_id
    else:
        if option_key == OPT_SENSORS:
            return None
        if parts == 2:
            candidate = seen_id
        elif option_key == OPT_EVENTS:
            # Whole remote: the alias is the other remote, any button.
            candidate = seen_id.rsplit("_", 1)[0]
        else:
            return None

    return None if candidate == device_id else candidate


# ---------------------------------------------------------------------------
# Human readable preview of the last received values
# ---------------------------------------------------------------------------

_UNITS = {
    "temperature": "°C",
    "wind_chill": "°C",
    "wind_temperature": "°C",
    "humidity": "%",
    "pressure": " hPa",
    "total_rain": " mm",
    "rain_rate": " mm/h",
    "wind_speed": " km/h",
    "wind_average": " km/h",
    "wind_gust": " km/h",
    "wind_direction": "°",
    "illuminance": " lx",
    "power": " W",
}
_PREFIX = {"uv": "UV ", "battery": "bat. ", "wind_gust": "raf. "}
MAX_PREVIEW = 70


def describe_fields(fields: Mapping[str, str]) -> str:
    """Short text of the values of a packet, e.g. ``21.4°C · 48% · bat. OK``."""
    if "CMD" in fields:
        text = fields["CMD"]
        if "SWITCH" in fields:
            text = f"{fields['SWITCH']}: {text}"
        return text

    values, extra = decode_sensor_values(dict(fields))
    parts = []
    for key, value in values.items():
        if isinstance(value, float):
            value = f"{value:g}"
        parts.append(f"{_PREFIX.get(key, '')}{value}{_UNITS.get(key, '')}")
    parts.extend(f"{k.upper()}={v}" for k, v in extra.items())
    text = " · ".join(parts) or "-"
    if len(text) > MAX_PREVIEW:
        text = text[: MAX_PREVIEW - 1] + "…"
    return text


def format_age(last_seen: float | None, now: float | None = None) -> str:
    """Compact age of a timestamp: ``12 s``, ``5 min``, ``3 h``."""
    if last_seen is None:
        return "?"
    age = max(0, int((now if now is not None else time.time()) - last_seen))
    if age < 60:
        return f"{age} s"
    if age < 3600:
        return f"{age // 60} min"
    return f"{age // 3600} h"


def preview(info: Mapping[str, Any] | None, now: float | None = None) -> str | None:
    """``values (age)`` for an entry of ``hub.recent_devices`` (None if unknown)."""
    if not info:
        return None
    return f"{describe_fields(info.get('data', {}))} ({format_age(info.get('last_seen'), now)})"


def recent_info_for(
    recent: Mapping[str, Mapping[str, Any]], alias: str
) -> Mapping[str, Any] | None:
    """Recent entry for an id, also matching a remote id against its buttons."""
    if alias in recent:
        return recent[alias]
    matches = [
        info for dev_id, info in recent.items() if dev_id.rsplit("_", 1)[0] == alias
    ]
    if not matches:
        return None
    return max(matches, key=lambda info: info.get("last_seen") or 0)


def alias_candidates(
    recent: Mapping[str, Mapping[str, Any]],
    options: Mapping[str, Any],
    option_key: str,
    device_id: str,
) -> list[tuple[str, Mapping[str, Any]]]:
    """Recently received ids that could be added as aliases of a device.

    Ids already configured (as a device or an alias) are skipped. Most recent
    first.
    """
    taken = id_index(options)
    found: dict[str, Mapping[str, Any]] = {}
    for seen_id, info in recent.items():
        alias = alias_for(
            option_key, device_id, seen_id, info.get("type"), info.get("protocol")
        )
        if alias is None or alias in taken:
            continue
        current = found.get(alias)
        if current is None or (info.get("last_seen") or 0) > (
            current.get("last_seen") or 0
        ):
            found[alias] = info
    return sorted(
        found.items(), key=lambda item: item[1].get("last_seen") or 0, reverse=True
    )


def devices_for_learned(
    options: Mapping[str, Any],
    seen_id: str,
    seen_type: str | None,
    seen_protocol: str | None = None,
) -> list[tuple[str, str, str]]:
    """Configured devices a received id could be an alias of.

    Returns (options key, primary id, alias id) tuples.
    """
    taken = id_index(options)
    result = []
    for key in DEVICE_OPTION_KEYS:
        for device_id in options.get(key, {}):
            alias = alias_for(key, device_id, seen_id, seen_type, seen_protocol)
            if alias is not None and alias not in taken:
                result.append((key, device_id, alias))
    return result


# ---------------------------------------------------------------------------
# Reception times
# ---------------------------------------------------------------------------


def describe_seen(
    info: Mapping[str, Any] | None,
    fmt_time: Callable[[float], str],
    first_label: str = "first",
    last_label: str = "last",
) -> str:
    """``first 20:05:12 · last 20:17:40 · 14×`` for a recent_devices entry."""
    if not info or info.get("last_seen") is None:
        return ""
    last = info["last_seen"]
    first = info.get("first_seen", last)
    count = info.get("count", 1)
    if count <= 1 or first == last:
        return f"{last_label} {fmt_time(last)} · 1×"
    return f"{first_label} {fmt_time(first)} · {last_label} {fmt_time(last)} · {count}×"


# ---------------------------------------------------------------------------
# Signal monitor
# ---------------------------------------------------------------------------

LEVEL_DECODED = "decoded"
LEVEL_RAW = "raw"
MAX_RAW_LINE = 400
_HIDDEN_OUT = ("10;PING;", "10;VERSION;")


def monitor_lines(
    history: Iterable[Mapping[str, Any]],
    level: str,
    fmt_time: Callable[[float], str],
    *,
    names: Mapping[str, str] | None = None,
    text_filter: str = "",
    limit: int = 30,
) -> list[str]:
    """Rendered lines only (see ``monitor_rows``)."""
    return [
        text
        for _, text in monitor_rows(
            history,
            level,
            fmt_time,
            names=names,
            text_filter=text_filter,
            limit=limit,
        )
    ]


def monitor_rows(
    history: Iterable[Mapping[str, Any]],
    level: str,
    fmt_time: Callable[[float], str],
    *,
    names: Mapping[str, str] | None = None,
    text_filter: str = "",
    limit: int = 30,
) -> list[tuple[Mapping[str, Any], str]]:
    """Render the hub history for the monitor (most recent last).

    * ``decoded``: packets of recognised protocols, with decoded values and
      the name of the configured device, plus commands sent by Home Assistant.
    * ``raw``: every line exchanged with the gateway, unmodified, including
      the pulse sequences printed in debug mode and lines that are not
      RFLink frames.
    """
    names = names or {}
    needle = text_filter.strip().lower()
    lines: list[tuple[Mapping[str, Any], str]] = []
    for entry in history:
        raw = entry.get("raw", "")
        if needle and needle not in raw.lower():
            continue
        arrow = "→" if entry.get("dir") == "out" else "←"
        when = fmt_time(entry["ts"])

        if level == LEVEL_RAW:
            text = raw if len(raw) <= MAX_RAW_LINE else raw[: MAX_RAW_LINE - 1] + "…"
            lines.append((entry, f"{when} {arrow} {text}"))
            continue

        if entry.get("dir") == "out":
            if raw in _HIDDEN_OUT or "DEBUG=" in raw:
                continue
            lines.append((entry, f"{when} {arrow} {raw}"))
            continue
        if entry.get("kind") != KIND_DEVICE:
            continue
        device_id = entry.get("device_id") or ""
        fields = entry.get("fields") or {}
        label = f"{entry.get('protocol')} {fields.get('ID', '')}".strip()
        name = names.get(device_id)
        if name:
            label += f" [{name}]"
        lines.append((entry, f"{when} {arrow} {label} · {describe_fields(fields)}"))

    return lines[-limit:] if limit else lines


# ---------------------------------------------------------------------------
# Signal details and re-emission
# ---------------------------------------------------------------------------

PULSES_FIELD = "Pulses(uSec)"
PULSES_PER_ROW = 8


def pulse_values(fields: Mapping[str, str]) -> list[int]:
    """Pulse durations (µs) of a debug line, empty if none."""
    raw = fields.get(PULSES_FIELD, "")
    values = []
    for part in raw.split(","):
        part = part.strip()
        if part.isdigit():
            values.append(int(part))
    return values


def format_pulses(values: list[int], per_row: int = PULSES_PER_ROW) -> str:
    """Every pulse, ``per_row`` per line, prefixed with the index of the first."""
    width = len(str(max(values))) if values else 1
    rows = []
    for start in range(0, len(values), per_row):
        chunk = values[start : start + per_row]
        rows.append(f"{start:>4}: " + " ".join(f"{v:>{width}}" for v in chunk))
    return "\n".join(rows)


def pulse_summary(values: list[int]) -> str:
    """``90 pulses · min 240 µs · max 9800 µs · total 54.2 ms``."""
    if not values:
        return ""
    return (
        f"{len(values)} pulses · min {min(values)} µs · max {max(values)} µs"
        f" · total {sum(values) / 1000:.1f} ms"
    )


def command_from_packet(protocol: str | None, fields: Mapping[str, str]) -> str | None:
    """Gateway command re-emitting a received command packet.

    ``20;xx;Kaku;ID=41;SWITCH=1;CMD=ON;`` -> ``10;Kaku;41;1;ON;``. Sensor
    packets and raw pulse lines cannot be re-emitted with standard commands.
    """
    if not protocol or "ID" not in fields or "CMD" not in fields:
        return None
    switch = fields.get("SWITCH", "0")
    return f"10;{protocol};{fields['ID']};{switch};{fields['CMD']};"


def valid_command(frame: str) -> bool:
    """Loose check of a ``10;...;`` gateway command."""
    frame = frame.strip()
    parts = frame.split(";")
    return (
        frame.startswith("10;")
        and frame.endswith(";")
        and len(parts) >= 3
        and all(parts[1:-1])
        and "\n" not in frame
    )


def _tx_source(
    options: Mapping[str, Any],
    device_id: str,
    button: Mapping[str, Any] | None = None,
) -> Mapping[str, Any] | None:
    """Config holding the transmit settings of a device or a button.

    A button of a virtual remote carries the values of its remote; a button
    attached to a configured device, and the device's own entities, use the
    values stored in the device config.
    """
    if button and button.get("device_name"):
        return button
    for key in DEVICE_OPTION_KEYS:
        config = options.get(key, {}).get(device_id)
        if config is not None:
            return config if isinstance(config, Mapping) else None
    return None


def transmit_repeats(
    options: Mapping[str, Any],
    device_id: str,
    button: Mapping[str, Any] | None = None,
) -> tuple[int | None, int | None]:
    """(RFLink sends, ESPHome frames) for a device; None = general setting."""
    source = _tx_source(options, device_id, button)

    def _value(name: str) -> int | None:
        value = source.get(name) if source else None
        return max(1, int(value)) if value else None

    return _value(CONF_TX_REPEATS), _value(CONF_TX_ESP_REPEATS)


def transmit_via(
    options: Mapping[str, Any],
    device_id: str,
    button: Mapping[str, Any] | None = None,
) -> str:
    """Transmitter of an RFLink command: ``rflink`` (default) or ``esphome``.

    A button has its own choice (its device may mix protocols); the
    entities of a device use the device's choice.
    """
    if button is not None:
        return str(button.get(CONF_TX_VIA) or TX_RFLINK)
    source = _tx_source(options, device_id)
    return str((source or {}).get(CONF_TX_VIA) or TX_RFLINK)


def known_owners(
    options: Mapping[str, Any],
    device_ids: Iterable[str | None],
    command: str | None,
) -> set[str]:
    """Configured devices a received frame belongs to (their primary ids).

    A frame matching a learned button counts for the device holding the
    button (configured device or virtual remote).
    """
    index = id_index(options)
    owners = {index[i][1] for i in device_ids if i and i in index}
    if command:
        wanted = command.strip().upper()
        for button_id, cfg in options.get(OPT_BUTTONS, {}).items():
            if not isinstance(cfg, Mapping):
                continue
            # The button's own signal, or a signal relayed by the button.
            heard = [cfg.get("command"), *(cfg.get(CONF_RELAY_FROM) or [])]
            if wanted in {str(c or "").strip().upper() for c in heard}:
                owners.add(str(cfg.get("device_id") or f"remote_{button_id}"))
    return owners


def known_signal(
    options: Mapping[str, Any],
    device_ids: Iterable[str | None],
    command: str | None,
) -> bool:
    """True if a received frame belongs to a device configured here."""
    return bool(known_owners(options, device_ids, command))
