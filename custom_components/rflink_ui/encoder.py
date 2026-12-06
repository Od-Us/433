"""Gateway commands re-built as pulse trains (no Home Assistant import).

Lets a device or a button known by its RFLink command (``10;Kaku;...;``)
be transmitted by the ESPHome transmitter instead of the RFLink gateway,
and an ESPHome capture decoded as EV1527 be transmitted by RFLink.

* ``EV1527`` (and PT2262 compatible learning code remotes): 20-bit ID and
  4 data bits, pulse width coding with a 1:3 ratio, ``T`` = 350 µs, the
  31 T sync silence being the wait between repeats. One frame, repeated
  as set for the ESP.
* every protocol the RFLink gateway transmits (Kaku, NewKaku, HomeEasy, X10,
  Blyss, Conrad, ...): the gateway's own transmit routines, see
  ``rflink_tx``. The complete transmission, repetitions included.
"""

from __future__ import annotations

from .decoder import DecodeResult
from .rflink_tx import rflink_pulses

EV1527_T = 350  # µs
ESP_PROTOCOLS = ("EV1527",)


def command_parts(command: str) -> tuple[str, str, str, str] | None:
    """(protocol, id, switch, command) of a ``10;Protocol;ID;Switch;Cmd;`` frame."""
    parts = [p.strip() for p in command.strip().strip(";").split(";")]
    if len(parts) != 5 or parts[0] != "10":
        return None
    return parts[1], parts[2], parts[3], parts[4]


def _switch_value(switch: str) -> int | None:
    """4-bit data of an EV1527 command: hexadecimal digit or decimal 10-15."""
    try:
        value = int(switch, 16)
    except ValueError:
        return None
    if value > 15:
        try:
            value = int(switch, 10)
        except ValueError:
            return None
    return value if 0 <= value <= 15 else None


def command_pulses(command: str) -> list[int] | None:
    """Signed durations (µs) of one frame for the command, None if unsupported."""
    parts = command_parts(command)
    if parts is None:
        return None
    protocol, ident, switch, _cmd = parts
    if protocol.upper() != "EV1527":
        return None
    try:
        device = int(ident, 16)
    except ValueError:
        return None
    data = _switch_value(switch)
    if data is None or not 0 <= device < 1 << 20:
        return None
    bits = f"{device:020b}{data:04b}"
    short, long_ = EV1527_T, 3 * EV1527_T
    pulses: list[int] = []
    for bit in bits:
        pulses += [long_, -short] if bit == "1" else [short, -long_]
    pulses.append(short)  # sync mark; its 31 T silence is the repeat gap
    return pulses


# Protocols received with a 2-digit house code (``ID=41`` = house A) but sent
# with a 6-digit one (``10;AB400D;000041;1;ON;``), as the gateway expects.
SHORT_ID_PROTOCOLS = ("kaku", "ab400d", "impuls", "pt2262", "x10")


def normalize_command(command: str) -> str:
    """Command in the gateway's format: short house code IDs padded to 6 digits."""
    parts = command_parts(command)
    if parts is None:
        return command.strip()
    protocol, ident, switch, cmd = parts
    if protocol.lower() in SHORT_ID_PROTOCOLS and len(ident) < 6:
        try:
            int(ident, 16)
        except ValueError:
            return command.strip()
        ident = ident.zfill(6)
    return f"10;{protocol};{ident};{switch};{cmd};"


def command_signal(command: str) -> tuple[list[int], bool] | None:
    """(pulses, complete) for the command, None if it cannot be re-built.

    ``complete``: the pulses are the whole transmission of the gateway, its
    repetitions included; otherwise a single frame to repeat.
    """
    pulses = command_pulses(command)
    if pulses is not None:
        return pulses, False
    pulses = rflink_pulses(normalize_command(command))
    if pulses is not None:
        return pulses, True
    return None


def command_esphome_code(command: str) -> str | None:
    """ESPHome raw code of the command (one frame / one burst), None if unsupported."""
    signal = command_signal(command)
    return ",".join(str(v) for v in signal[0]) if signal and signal[0] else None


def can_send_by_esphome(command: str | None) -> bool:
    return bool(command) and command_signal(str(command)) is not None


def bursts_code(pulses: list[int], bursts: int, gap: int, limit: int = 2000) -> str:
    """``pulses`` sent ``bursts`` times (as many as fit in ``limit`` durations)."""
    bursts = max(1, min(bursts, (limit + 1) // (len(pulses) + 1) or 1))
    out: list[int] = []
    for index in range(bursts):
        if index:
            out.append(-abs(gap))
        out += pulses
    return ",".join(str(v) for v in out[:limit] if v)


def result_command(result: DecodeResult | None) -> str | None:
    """RFLink command transmitting a decoded capture, None if there is none."""
    if result is None:
        return None
    rflink_id = result.details.get("rflink_id", "")
    if rflink_id.startswith("EV1527_"):
        _, device, button = rflink_id.split("_")
        return f"10;EV1527;{device};{button};ON;"
    return None
