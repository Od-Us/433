"""Offline decoding attempts of raw pulse sequences (RFLink debug mode).

No Home Assistant import: unit tested in ``tests_unit``.

The gateway prints ``Pulses(uSec)=d0,d1,d2,...``: alternating mark (RF on)
and space (RF off) durations. Most cheap 433 MHz devices send the same frame
several times separated by a long silence, so the sequence is split on long
spaces, every frame is decoded with several hypotheses and the frames that
decode to the same bits are counted: a code repeated identically is very
likely right.

Hypotheses:

* ``ev1527``  pulse width, ratio about 1:3 (EV1527, PT2262, HS1527, RT1527...):
  bit 1 = long mark + short space, bit 0 = short mark + long space, frame
  followed by a sync (short mark + ~31 T space). 24 bits are read as a
  20-bit ID + 4 data bits (EV1527) or 12 tri-state codes (PT2262).
* ``pwm``     generic pulse width coding, any ratio.
* ``ppm``     pulse distance coding: constant marks, the space length carries
  the bit (many weather sensors).
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from statistics import median

METHOD_EV1527 = "ev1527"
METHOD_PWM = "pwm"
METHOD_PPM = "ppm"
# Pulse width ~1:3, 30 bits: 20-bit ID, then 4 check bits (inverse of the
# command), a 01/10 pair and the 4-bit command. Undocumented protocol,
# described from observed frames.
METHOD_ID20_CMD = "id20_cmd"
METHODS = (METHOD_EV1527, METHOD_ID20_CMD, METHOD_PWM, METHOD_PPM)


# Commands of the DC ceiling fan remote using this format: (pair, command).
ID20_COMMAND_NAMES: dict[tuple[str, int], tuple[str, str]] = {
    **{
        ("01", n): (f"fan speed {n + 1}", f"ventilateur vitesse {n + 1}")
        for n in range(6)
    },
    ("01", 6): ("light colour colder", "lumière couleur plus froide"),
    ("01", 7): ("light colour warmer", "lumière couleur plus chaude"),
    ("01", 9): ("light brighter", "lumière plus forte"),
    ("01", 10): ("favourite", "favori"),
    ("01", 11): ("light dimmer", "lumière plus faible"),
    ("10", 1): ("timer reset", "timer reset"),
    ("10", 2): ("timer 4 h", "timer 4 h"),
    ("10", 3): ("fan stop", "stop ventilateur"),
    ("10", 4): ("timer 2 h", "timer 2 h"),
    ("10", 5): ("timer 1 h", "timer 1 h"),
    ("10", 6): ("light on/off", "lumière marche/arrêt"),
}


def _invert(bits: str) -> str:
    return "".join("1" if b == "0" else "0" for b in bits)


def id20_cmd_check(bits: str) -> bool:
    """30 bits whose check nibble and pair are consistent."""
    return (
        len(bits) == 30
        and bits[20:24] == _invert(bits[26:30])
        and bits[24:26] in ("01", "10")
    )


MIN_FRAME_PULSES = 16
MIN_GAP_US = 2500
GAP_FACTOR = 6.0


@dataclass
class DecodeResult:
    """Best decoding of a pulse sequence with one hypothesis."""

    method: str
    bits: str
    unit: int  # estimated short duration (µs)
    repeats: int  # frames decoding to exactly these bits
    frames: int  # frames decoded with this hypothesis
    ratio: float  # long / short duration
    details: dict[str, str] = field(default_factory=dict)
    # The frame is followed by a silence matching the protocol sync, or the
    # frame carries a check that passed.
    sync_ok: bool = False
    long: int = 0  # estimated long duration (µs)
    mark: int = 0  # mark duration (pulse distance coding)
    frame: list[int] = field(default_factory=list)  # one received frame

    @property
    def hex(self) -> str:
        if not self.bits:
            return ""
        return f"{int(self.bits, 2):0{(len(self.bits) + 3) // 4}X}"

    @property
    def confidence(self) -> float:
        """0..1: share of identical frames, penalised for a single frame."""
        if not self.frames:
            return 0.0
        share = self.repeats / self.frames
        if self.repeats > 1:
            return share
        # Gateways often capture a single frame: trust it more when the
        # sync silence also matches the protocol.
        return share * (0.75 if self.sync_ok else 0.4)


def _short_unit(values: list[int]) -> float:
    """Typical short duration: median of the shortest third."""
    ordered = sorted(values)
    return float(median(ordered[: max(1, len(ordered) // 3)]))


def split_frames(pulses: list[int]) -> list[list[int]]:
    """Split on long spaces. Every frame starts with a mark.

    Pulses at odd positions are spaces (the sequence starts with a mark).
    """
    return [frame for frame, _ in _split_with_gaps(pulses)]


def _split_with_gaps(pulses: list[int]) -> list[tuple[list[int], int | None]]:
    """Frames with the silence that ends them (None at the end of capture)."""
    if len(pulses) < MIN_FRAME_PULSES:
        return []
    gap = max(MIN_GAP_US, GAP_FACTOR * _short_unit(pulses))
    frames: list[tuple[list[int], int | None]] = []
    current: list[int] = []
    for index, value in enumerate(pulses):
        is_space = index % 2 == 1
        if is_space and value >= gap:
            if len(current) >= MIN_FRAME_PULSES:
                frames.append((current, value))
            current = []
            continue
        if not current and is_space:
            continue  # a frame must start with a mark
        current.append(value)
    if len(current) >= MIN_FRAME_PULSES:
        frames.append((current, None))
    return frames


def _two_clusters(values: list[int]) -> tuple[float, float, float] | None:
    """1-D 2-means: (short centre, long centre, threshold) or None."""
    if len(values) < 2:
        return None
    low, high = float(min(values)), float(max(values))
    if high < low * 1.4:
        return None
    for _ in range(10):
        threshold = (low + high) / 2
        shorts = [v for v in values if v < threshold]
        longs = [v for v in values if v >= threshold]
        if not shorts or not longs:
            return None
        low, high = sum(shorts) / len(shorts), sum(longs) / len(longs)
    return low, high, (low + high) / 2


def _decode_pwm_frame(frame: list[int]) -> tuple[str, float, float] | None:
    """Bits of a pulse width frame: (bits, short, long)."""
    pairs = [(frame[i], frame[i + 1]) for i in range(0, len(frame) - 1, 2)]
    clusters = _two_clusters(frame)
    if clusters is None or len(pairs) < MIN_FRAME_PULSES // 2:
        return None
    short, long_, threshold = clusters
    bits = []
    for mark, space in pairs:
        mark_long, space_long = mark >= threshold, space >= threshold
        if mark_long == space_long:
            return None  # not a pulse width bit
        bits.append("1" if mark_long else "0")
    return "".join(bits), short, long_


def _decode_pwm_frame_with_tail(frame: list[int]) -> tuple[str, float, float] | None:
    """Pulse width bits of the 30-bit format, last bit read from the final mark.

    In some protocols the space of the last bit merges with the silence
    between frames: only its mark is left (short = 0, long = 1).
    """
    decoded = _decode_pwm_frame(frame)
    # Only when the frame is one bit short of the 30-bit format: otherwise
    # the final mark is a separate sync pulse.
    if decoded is None or len(frame) % 2 == 0 or len(decoded[0]) != 29:
        return decoded
    bits, short, long_ = decoded
    last = frame[-1]
    return bits + ("1" if abs(last - long_) < abs(last - short) else "0"), short, long_


def _decode_ppm_frame(frame: list[int]) -> tuple[str, float, float] | None:
    """Bits of a pulse distance frame: (bits, short space, long space)."""
    marks = frame[0::2]
    spaces = frame[1::2]
    if len(spaces) < MIN_FRAME_PULSES // 2:
        return None
    # Marks must be (roughly) constant: the space carries the bit.
    if min(marks) < 0.6 * max(marks[:-1] or marks):
        return None
    clusters = _two_clusters(spaces)
    if clusters is None:
        return None
    short, long_, threshold = clusters
    return "".join("1" if s >= threshold else "0" for s in spaces), short, long_


def _ev1527_details(bits: str) -> dict[str, str]:
    details: dict[str, str] = {}
    if len(bits) == 24:
        device = int(bits[:20], 2)
        button = int(bits[20:], 2)
        details["ev1527_id"] = f"{device:05X}"
        details["ev1527_data"] = bits[20:]
        # Identifier used by the RFLink EV1527 plugin: EV1527_<ID>_<button>.
        details["rflink_id"] = f"EV1527_{device:06X}_{button}"
        trits = []
        for i in range(0, 24, 2):
            trits.append({"00": "0", "11": "1", "01": "F"}.get(bits[i : i + 2], "?"))
        if "?" not in trits:  # not every code is a valid PT2262 frame
            details["pt2262"] = "".join(trits)
    return details


def decode(
    pulses: list[int],
    expected_bits: int | None = None,
    methods: tuple[str, ...] = METHODS,
) -> list[DecodeResult]:
    """Try every hypothesis, best result first. Empty if nothing decodes.

    Both alignments are tried (sequence starting with a mark or with a
    space); the best one is kept for each hypothesis.
    """
    best: dict[str, DecodeResult] = {}
    for phase in (0, 1):
        for result in _decode_aligned(pulses[phase:], expected_bits, methods):
            current = best.get(result.method)
            if current is None or (result.confidence, result.repeats) > (
                current.confidence,
                current.repeats,
            ):
                best[result.method] = result
    results = list(best.values())
    # Structured hypotheses (sync or check verified) before generic ones.
    priority = {METHOD_ID20_CMD: 3, METHOD_EV1527: 2, METHOD_PWM: 1, METHOD_PPM: 0}
    results.sort(key=lambda r: (r.confidence, r.repeats, priority[r.method]))
    results.reverse()
    return results


def _decode_aligned(
    pulses: list[int], expected_bits: int | None, methods: tuple[str, ...]
) -> list[DecodeResult]:
    frames = _split_with_gaps(pulses)
    results: list[DecodeResult] = []
    for method in methods:
        decoder = {
            METHOD_PPM: _decode_ppm_frame,
            METHOD_ID20_CMD: _decode_pwm_frame_with_tail,
        }.get(method, _decode_pwm_frame)
        decoded: list[tuple[str, float, float, int | None, list[int]]] = []
        for frame, gap in frames:
            if (result := decoder(frame)) is not None:
                decoded.append((*result, gap, frame))
        if expected_bits:
            decoded = [d for d in decoded if len(d[0]) == expected_bits]
        if not decoded:
            continue
        counts = Counter(d[0] for d in decoded)
        bits, repeats = counts.most_common(1)[0]
        same = [d for d in decoded if d[0] == bits]
        short = median(d[1] for d in same)
        long_ = median(d[2] for d in same)
        ratio = long_ / short if short else 0.0

        sync_ok = False
        if method == METHOD_ID20_CMD:
            # Keep the most frequent frame that passes the check.
            valid = [b for b, _ in counts.most_common() if id20_cmd_check(b)]
            if not valid or not 2.2 <= ratio <= 4.2:
                continue
            bits = valid[0]
            repeats = counts[bits]
            sync_ok = True  # 5 check bits passed (random match: 1 in 32)
            names = ID20_COMMAND_NAMES.get((bits[24:26], int(bits[26:30], 2)))
            details = {
                "id20": f"{int(bits[:20], 2):05X}",
                "command": str(int(bits[26:30], 2)),
                **({"name_en": names[0], "name_fr": names[1]} if names else {}),
                "command_bits": bits[26:30],
                "check_bits": bits[20:24],
                "pair": bits[24:26],
            }
        elif method == METHOD_EV1527:
            # Strict variant: ratio about 3 and 24 bits.
            if not 2.2 <= ratio <= 4.2 or len(bits) != 24:
                continue
            details = _ev1527_details(bits)
            # Sync: short mark then ~31 T of silence (accept 20..40 T).
            sync_ok = any(d[3] is not None and 20 <= d[3] / short <= 40 for d in same)
        else:
            details = {}
        if method not in (METHOD_PPM, METHOD_ID20_CMD):
            inverted = _invert(bits)
            details["inverted_hex"] = f"{int(inverted, 2):0{(len(bits) + 3) // 4}X}"

        results.append(
            DecodeResult(
                method=method,
                bits=bits,
                unit=round(short),
                repeats=repeats,
                frames=len(decoded),
                ratio=round(ratio, 2),
                details=details,
                sync_ok=sync_ok,
                long=round(long_),
                mark=round(median(v for d in same for v in d[4][0::2])),
                frame=list(next((d[4] for d in decoded if d[0] == bits), same[0][4])),
            )
        )

    return results


def frames_summary(pulses: list[int]) -> tuple[int, int, float | None]:
    """(number of frames, usual frame length in pulses, median gap in ms)."""
    frames = split_frames(pulses)
    if not frames:
        return 0, 0, None
    size = Counter(len(f) for f in frames).most_common(1)[0][0]
    threshold = max(MIN_GAP_US, GAP_FACTOR * _short_unit(pulses))
    gaps = [v for i, v in enumerate(pulses) if i % 2 == 1 and v >= threshold]
    return len(frames), size, (median(gaps) / 1000 if gaps else None)


# ---------------------------------------------------------------------------
# Re-emission (ESPHome remote_transmitter.transmit_raw format)
# ---------------------------------------------------------------------------


def _round10(value: float) -> int:
    return int(round(value / 10) * 10)


def to_signed(frame: list[int]) -> list[int]:
    """Mark/space durations as ESPHome raw code: marks > 0, spaces < 0.

    The frame must start with a mark. A trailing space is dropped: the wait
    between repeats of the transmitter separates the frames.
    """
    signed = [v if i % 2 == 0 else -v for i, v in enumerate(frame)]
    if signed and signed[-1] < 0:
        signed.pop()
    return signed


def encode_result(result: DecodeResult) -> list[int]:
    """Clean frame re-built from the decoded bits, with regular durations."""
    short, long_ = _round10(result.unit), _round10(result.long)
    pulses: list[int] = []
    if result.method == METHOD_PPM:
        mark = _round10(result.mark)
        for bit in result.bits:
            pulses += [mark, -(long_ if bit == "1" else short)]
        pulses.append(mark)  # final mark ending the last space
        return pulses
    for bit in result.bits:
        pulses += [long_, -short] if bit == "1" else [short, -long_]
    if result.method == METHOD_EV1527:
        pulses.append(short)  # sync mark, the 31 T silence is the repeat wait
    if pulses and pulses[-1] < 0:
        pulses.pop()  # last bit's space merges with the gap between frames
    return pulses


def raw_capture_frame(pulses: list[int]) -> list[int]:
    """A complete frame of a capture, as received (first one is often cut)."""
    frames = split_frames(pulses)
    if not frames:
        return to_signed(pulses if len(pulses) % 2 else pulses[1:])
    size = Counter(len(f) for f in frames).most_common(1)[0][0]
    complete = [f for f in frames if len(f) == size]
    return to_signed(complete[1] if len(complete) > 1 else complete[0])


def esphome_code(pulses: list[int]) -> str:
    """``330,-1080,...`` string for an ESPHome transmit_raw action."""
    return ",".join(str(v) for v in pulses)
