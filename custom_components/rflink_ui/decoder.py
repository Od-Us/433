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

Every hypothesis is tried with several timing variants, because cheap
receivers and clones distort the durations:

* frame splitting with several silence thresholds (6, 10 and 16 T), for
  protocols whose long symbol is far longer than 3 T;
* ``strict``: one short/long threshold for the whole frame;
* ``relative``: each bit compares its own mark and space, which survives a
  receiver that stretches marks and shortens spaces, or a drifting clock;
* ``trimmed``: a start pulse or preamble (much longer than a data symbol)
  is dropped before decoding;
* ``tail``: the space of the last bit merged with the silence between
  frames, the final mark is read as one more bit.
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
# Silence thresholds (in short durations) tried to split the frames.
GAP_FACTORS = (6.0, 10.0, 16.0)

TIMING_STRICT = "strict"
TIMING_RELATIVE = "relative"
TIMING_TRIMMED = "trimmed"
TIMING_TAIL = "tail"
# Preferred first when several variants give the same bits.
TIMING_ORDER = (TIMING_STRICT, TIMING_TRIMMED, TIMING_RELATIVE, TIMING_TAIL)
# Pulse width ratio windows (long / short).
EV1527_RATIO = (1.8, 5.0)
EV1527_SYNC_T = (15, 45)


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
    # Start pulse(s) dropped before decoding (re-emitted as received).
    preamble: list[int] = field(default_factory=list)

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


def _split_with_gaps(
    pulses: list[int], gap_factor: float = GAP_FACTOR
) -> list[tuple[list[int], int | None]]:
    """Frames with the silence that ends them (None at the end of capture)."""
    if len(pulses) < MIN_FRAME_PULSES:
        return []
    gap = max(MIN_GAP_US, gap_factor * _short_unit(pulses))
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


def _decode_pwm_relative(frame: list[int]) -> tuple[str, float, float] | None:
    """Pulse width bits, each bit comparing its own mark and space.

    Tolerates receivers that lengthen every mark (or every space) and slow
    clock drifts, which defeat a single threshold.
    """
    pairs = [(frame[i], frame[i + 1]) for i in range(0, len(frame) - 1, 2)]
    if len(pairs) < MIN_FRAME_PULSES // 2:
        return None
    shorts, longs, bits = [], [], []
    for mark, space in pairs:
        low, high = min(mark, space), max(mark, space)
        if high < 1.2 * low:
            return None  # mark and space too close to tell
        shorts.append(low)
        longs.append(high)
        bits.append("1" if mark > space else "0")
    # Every bit must have about the same long/short ratio (noise does not).
    ratios = [h / lo for lo, h in zip(shorts, longs, strict=True)]
    typical = median(ratios)
    if any(not 0.5 * typical <= q <= 2 * typical for q in ratios):
        return None
    return "".join(bits), float(median(shorts)), float(median(longs))


def _trim_preamble(frame: list[int]) -> list[int] | None:
    """Frame without its start pulse/preamble, None if there is none.

    A leading mark or space much longer than the data symbols (start bit of
    many remotes) is dropped with its pair; repeated sync pairs too.
    """
    body = sorted(frame)
    long_ref = body[int(len(body) * 0.8)]  # long data symbol, outliers excluded
    start = 0
    while (
        start + 1 < len(frame) and max(frame[start], frame[start + 1]) > 1.8 * long_ref
    ):
        start += 2
    if start == 0 or len(frame) - start < MIN_FRAME_PULSES:
        return None
    return frame[start:]


def _add_tail(
    frame: list[int], decoded: tuple[str, float, float]
) -> tuple[str, float, float] | None:
    """Read the final lone mark as one more bit (its space merged with the gap)."""
    if len(frame) % 2 == 0:
        return None
    bits, short, long_ = decoded
    last = frame[-1]
    return bits + ("1" if abs(last - long_) < abs(last - short) else "0"), short, long_


# (variant, (bits, short, long), index of the first data pulse)
Variant = tuple[str, tuple[str, float, float], int]


def _pwm_variants(frame: list[int]) -> list[Variant]:
    """Every timing variant decoding a pulse width frame."""
    out: list[Variant] = []
    for variant, decoder in (
        (TIMING_STRICT, _decode_pwm_frame),
        (TIMING_RELATIVE, _decode_pwm_relative),
    ):
        if (result := decoder(frame)) is not None:
            out.append((variant, result, 0))
            if (tail := _add_tail(frame, result)) is not None:
                out.append((TIMING_TAIL, tail, 0))
    if (trimmed := _trim_preamble(frame)) is not None:
        start = len(frame) - len(trimmed)
        for decoder in (_decode_pwm_frame, _decode_pwm_relative):
            if (result := decoder(trimmed)) is not None:
                out.append((TIMING_TRIMMED, result, start))
                if (tail := _add_tail(trimmed, result)) is not None:
                    out.append((TIMING_TAIL, tail, start))
                break
    return out


def _ppm_variants(frame: list[int]) -> list[Variant]:
    out: list[Variant] = []
    spaces = frame[1::2]
    # Start pulse: first space clearly longer than every data space.
    start_pulse = len(spaces) > 2 and spaces[0] > 1.2 * max(spaces[1:-1] or [0])
    if start_pulse and len(frame) - 2 >= MIN_FRAME_PULSES:
        if (result := _decode_ppm_frame(frame[2:])) is not None:
            out.append((TIMING_TRIMMED, result, 2))
    elif (result := _decode_ppm_frame(frame)) is not None:
        out.append((TIMING_STRICT, result, 0))
    if (
        not start_pulse
        and (trimmed := _trim_preamble(frame)) is not None
        and (result := _decode_ppm_frame(trimmed)) is not None
    ):
        out.append((TIMING_TRIMMED, result, len(frame) - len(trimmed)))
    return out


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
    for gap_factor in GAP_FACTORS:
        for phase in (0, 1):
            for result in _decode_aligned(
                pulses[phase:], expected_bits, methods, gap_factor
            ):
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
    pulses: list[int],
    expected_bits: int | None,
    methods: tuple[str, ...],
    gap_factor: float = GAP_FACTOR,
) -> list[DecodeResult]:
    frames = _split_with_gaps(pulses, gap_factor)
    results: list[DecodeResult] = []
    for method in methods:
        variants = _ppm_variants if method == METHOD_PPM else _pwm_variants
        # Per frame, the distinct bit strings its variants give (first,
        # i.e. preferred, variant kept): a frame votes once per bit string.
        # Entry: (bits, short, long, gap, frame, variant, data start index).
        per_frame: list[dict[str, tuple]] = []
        for frame, gap in frames:
            found: dict[str, tuple] = {}
            for variant, (bits_, short_, long__), start in sorted(
                variants(frame), key=lambda v: TIMING_ORDER.index(v[0])
            ):
                if expected_bits and len(bits_) != expected_bits:
                    continue
                found.setdefault(
                    bits_, (bits_, short_, long__, gap, frame, variant, start)
                )
            if found:
                per_frame.append(found)
        if not per_frame:
            continue
        decoded = [d for found in per_frame for d in found.values()]
        counts = Counter(d[0] for d in decoded)
        # Most frequent; on a tie, the one given by the preferred variant.
        bits, repeats = max(
            counts.items(),
            key=lambda item: (
                item[1],
                -min(TIMING_ORDER.index(d[5]) for d in decoded if d[0] == item[0]),
            ),
        )
        same = [d for d in decoded if d[0] == bits]
        short = median(d[1] for d in same)
        long_ = median(d[2] for d in same)
        ratio = long_ / short if short else 0.0

        sync_ok = False
        if method == METHOD_ID20_CMD:
            # Keep the most frequent frame that passes the check.
            valid = [b for b, _ in counts.most_common() if id20_cmd_check(b)]
            if not valid:
                continue
            bits = valid[0]
            repeats = counts[bits]
            same = [d for d in decoded if d[0] == bits]
            short = median(d[1] for d in same)
            long_ = median(d[2] for d in same)
            ratio = long_ / short if short else 0.0
            if not EV1527_RATIO[0] <= ratio <= EV1527_RATIO[1]:
                continue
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
            # Ratio about 3 (clones: 2 to 5) and 24 bits.
            if not EV1527_RATIO[0] <= ratio <= EV1527_RATIO[1] or len(bits) != 24:
                continue
            details = _ev1527_details(bits)
            # Sync: short mark then ~31 T of silence (accept 15..45 T).
            low_t, high_t = EV1527_SYNC_T
            sync_ok = any(
                d[3] is not None and low_t <= d[3] / short <= high_t for d in same
            )
        else:
            details = {}
        if method not in (METHOD_PPM, METHOD_ID20_CMD):
            inverted = _invert(bits)
            details["inverted_hex"] = f"{int(inverted, 2):0{(len(bits) + 3) // 4}X}"
        details["timing"] = same[0][5]
        details["gap_factor"] = f"{gap_factor:g}"

        results.append(
            DecodeResult(
                method=method,
                bits=bits,
                unit=round(short),
                repeats=repeats,
                frames=len(per_frame),
                ratio=round(ratio, 2),
                details=details,
                sync_ok=sync_ok,
                long=round(long_),
                mark=round(median(v for d in same for v in d[4][d[6] :: 2])),
                frame=list(same[0][4]),
                preamble=list(same[0][4][: same[0][6]]),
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
    # Start pulse(s) first, as received (rounded).
    pulses: list[int] = [
        _round10(v) if i % 2 == 0 else -_round10(v)
        for i, v in enumerate(result.preamble)
    ]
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


def repeat_code(code: str, repeats: int, gap: int) -> str:
    """ESPHome raw code sent ``repeats`` times, separated by ``gap`` µs of silence.

    A trailing silence of the frame is replaced by the gap.
    """
    values = [int(v) for v in code.replace(" ", "").split(",") if v]
    while values and values[-1] < 0:
        values.pop()
    if not values or repeats <= 1:
        return ",".join(str(v) for v in values)
    out: list[int] = []
    for index in range(repeats):
        if index:
            out.append(-abs(gap))
        out += values
    return ",".join(str(v) for v in out)


def esphome_code(pulses: list[int]) -> str:
    """``330,-1080,...`` string for an ESPHome transmit_raw action."""
    return ",".join(str(v) for v in pulses)


def check_esphome_code(code: str) -> str | None:
    """Error message for an invalid ESPHome raw code, None if it is valid.

    Same rules as the ESPHome firmware proposed for RF433Link: at least 10
    durations, 50 µs to 100 ms, starting with a mark, marks (> 0) and spaces
    (< 0) alternating.
    """
    values: list[int] = []
    for part in code.replace(" ", "").replace("\n", "").split(","):
        if not part:
            continue
        try:
            values.append(int(part))
        except ValueError:
            return f"not a number: {part!r}"
    if len(values) < 10:
        return f"too short ({len(values)} durations)"
    if values[0] < 0:
        return "must start with a mark (> 0)"
    for index, value in enumerate(values):
        if not 50 <= abs(value) <= 100000:
            return f"duration out of range at position {index}: {value}"
        if index and (value > 0) == (values[index - 1] > 0):
            return f"marks and spaces do not alternate at position {index}"
    return None
