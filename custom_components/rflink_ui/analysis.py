"""Structure analysis of several decoded frames of the same device.

No Home Assistant import: unit tested in ``tests_unit``.

The decoder only gives a bit string. Comparing several frames of one device
(different buttons, or a sensor at different times) shows its structure:

* bits that never change: the identifier (and constant flags);
* bits that change: command, channel or measured values;
* bits always equal or opposite to other bits: check fields;
* a final field computable from the others: checksum (sum, XOR, CRC...);
* a field reading as a plausible temperature or humidity.

Every result is a hypothesis: the more distinct frames, the more reliable.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

# Checksums are only reported when a random match is unlikely enough.
MAX_RANDOM_MATCH = 1 / 200


@dataclass
class Field:
    """A run of bits with the same behaviour across the frames."""

    start: int
    end: int  # exclusive
    constant: bool
    values: list[str]  # per frame

    @property
    def size(self) -> int:
        return self.end - self.start

    @property
    def label(self) -> str:
        return f"{self.start}–{self.end - 1}" if self.size > 1 else str(self.start)


@dataclass
class Relation:
    """Two bit windows always equal or always opposite."""

    first: tuple[int, int]
    second: tuple[int, int]
    inverted: bool


@dataclass
class Checksum:
    """The last ``width`` bits computed from the bits before them."""

    width: int
    # "sum", "xor" (of width-bit words, from the start or "_end"-aligned),
    # "crc8:0xPP", "crc8r:0xPP" (reflected), "crc4:0xP", "parity".
    name: str
    constant: int  # XOR applied to the result (added, when ``offset``)
    data_start: int
    random_match: float  # probability of a match by chance
    offset: bool = False


@dataclass
class ValueCandidate:
    """A window decoding to a plausible physical value in every frame."""

    kind: str  # "temperature" or "humidity"
    start: int
    end: int
    encoding: str
    values: list[float]


@dataclass
class Analysis:
    length: int
    frames: int
    distinct: int
    fields: list[Field] = field(default_factory=list)
    id_bits: int = 0  # constant prefix (probable identifier)
    relations: list[Relation] = field(default_factory=list)
    checksums: list[Checksum] = field(default_factory=list)
    values: list[ValueCandidate] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def mask(self) -> str:
        """One character per bit: '=' constant, '*' changing."""
        return "".join(("=" if f.constant else "*") * f.size for f in self.fields)


# --------------------------------------------------------------- helpers


def _invert(bits: str) -> str:
    return "".join("1" if b == "0" else "0" for b in bits)


def _chunks(bits: str, width: int, from_end: bool) -> list[int]:
    """Split in ``width``-bit integers, padding the first or last chunk."""
    if from_end:
        pad = (-len(bits)) % width
        bits = "0" * pad + bits
    else:
        bits = bits + "0" * ((-len(bits)) % width)
    return [int(bits[i : i + width], 2) for i in range(0, len(bits), width)]


def _crc(bits: str, width: int, poly: int) -> int:
    """MSB-first CRC with zero init (other inits = a constant XOR here)."""
    top = 1 << (width - 1)
    mask = (1 << width) - 1
    reg = 0
    for bit in bits:
        feedback = bool(reg & top) ^ (bit == "1")
        reg = (reg << 1) & mask
        if feedback:
            reg ^= poly
    return reg


def _reflect_bytes(bits: str) -> str:
    return "".join(bits[i : i + 8][::-1] for i in range(0, len(bits), 8))


def _checksum_functions(width: int) -> list[tuple[str, Callable[[str], int]]]:
    mask = (1 << width) - 1
    funcs: list[tuple[str, Callable[[str], int]]] = []
    for from_end in (False, True):
        align = "_end" if from_end else ""

        def _sum(bits: str, fe: bool = from_end) -> int:
            return sum(_chunks(bits, width, fe)) & mask

        def _xor(bits: str, fe: bool = from_end) -> int:
            out = 0
            for value in _chunks(bits, width, fe):
                out ^= value
            return out

        funcs.append((f"sum{align}", _sum))
        funcs.append((f"xor{align}", _xor))
    if width == 8:
        for poly in (0x07, 0x31, 0x1D, 0x2F, 0x39, 0x9B, 0xD5):
            funcs.append((f"crc8:0x{poly:02X}", lambda b, p=poly: _crc(b, 8, p)))
            funcs.append(
                (
                    f"crc8r:0x{poly:02X}",
                    lambda b, p=poly: int(
                        format(_crc(_reflect_bytes(b), 8, p), "08b")[::-1], 2
                    ),
                )
            )
    if width == 4:
        for poly in (0x3, 0x9):
            funcs.append((f"crc4:0x{poly:X}", lambda b, p=poly: _crc(b, 4, p)))
    return funcs


# --------------------------------------------------------------- analysis


def _fields(frames: list[str]) -> list[Field]:
    length = len(frames[0])
    constant = [len({f[i] for f in frames}) == 1 for i in range(length)]
    out: list[Field] = []
    start = 0
    for i in range(1, length + 1):
        if i == length or constant[i] != constant[start]:
            out.append(Field(start, i, constant[start], [f[start:i] for f in frames]))
            start = i
    return out


def _relations(frames: list[str], changing: list[int]) -> list[Relation]:
    """Windows (4 bits, or whole changing runs) equal/opposite to others."""
    found: list[Relation] = []
    length = len(frames[0])
    covered: set[tuple[int, int]] = set()
    for width in (8, 4, 3):
        windows = [
            (i, i + width)
            for i in range(length - width + 1)
            if all(p in changing for p in range(i, i + width))
        ]
        for a_index, first in enumerate(windows):
            for second in windows[a_index + 1 :]:
                if second[0] < first[1]:
                    continue  # overlapping
                if any(
                    first[0] >= c[0]
                    and first[1] <= c[1]
                    or second[0] >= c[0]
                    and second[1] <= c[1]
                    for c in covered
                ):
                    continue
                a = [f[first[0] : first[1]] for f in frames]
                b = [f[second[0] : second[1]] for f in frames]
                # Enough different values to rule out a coincidence.
                if len(set(a)) < {8: 2, 4: 3}.get(width, 4):
                    continue
                if a == b:
                    found.append(Relation(first, second, inverted=False))
                elif a == [_invert(v) for v in b]:
                    found.append(Relation(first, second, inverted=True))
                else:
                    continue
                covered |= {first, second}
    return found


def _checksums(frames: list[str]) -> list[Checksum]:
    """Final ``width`` bits = f(data) XOR/plus a constant, in every frame."""
    found: list[Checksum] = []
    length = len(frames[0])
    for width in (8, 4, 1):
        if length - width < 8:
            continue
        payloads = [f[:-width] for f in frames]
        checks = [int(f[-width:], 2) for f in frames]
        distinct = len(set(payloads))
        if width == 1:
            funcs: list[tuple[str, Callable[[str], int]]] = [
                ("parity", lambda b: b.count("1") & 1)
            ]
        else:
            funcs = _checksum_functions(width)
        starts = range(0, length - width - 7, 4 if width > 1 else 1)
        # Chance that one of all the tried functions matches by accident.
        tests = len(funcs) * len(starts) * 2
        random_match = min(1.0, tests * 2.0 ** (-width * (distinct - 1)))
        if distinct < 2 or random_match > MAX_RANDOM_MATCH:
            continue
        mask = (1 << width) - 1
        # The checksum may skip a preamble/ID at the start: try data starts.
        for data_start in starts:
            for name, func in funcs:
                computed = [func(d[data_start:]) for d in payloads]
                xors = {c ^ v for c, v in zip(checks, computed, strict=True)}
                if len(xors) == 1:
                    found.append(
                        Checksum(width, name, xors.pop(), data_start, random_match)
                    )
                    continue
                if name.startswith("sum"):
                    offsets = {
                        (c - v) & mask for c, v in zip(checks, computed, strict=True)
                    }
                    if len(offsets) == 1:
                        found.append(
                            Checksum(
                                width,
                                name,
                                offsets.pop(),
                                data_start,
                                random_match,
                                offset=True,
                            )
                        )
            if found:
                return found  # smallest data start explaining the frames
    return found


def _decode_value(bits: str, encoding: str) -> float | None:
    value = int(bits, 2)
    size = len(bits)
    if encoding == "unsigned/10":
        return value / 10
    if encoding == "signed/10":
        if value >= 1 << (size - 1):
            value -= 1 << size
        return value / 10
    if encoding.startswith("offset"):
        offset = int(encoding.split()[1].split("/")[0])
        return (value - offset) / 10
    if encoding == "BCD/10":
        digits = [int(bits[i : i + 4], 2) for i in range(0, size, 4)]
        if any(d > 9 for d in digits):
            return None
        return int("".join(map(str, digits))) / 10
    if encoding == "integer":
        return float(value)
    return None


TEMP_ENCODINGS = (
    "signed/10",
    "unsigned/10",
    "offset 400/10",
    "offset 500/10",
    "BCD/10",
)


def _values(
    frames: list[str],
    reference: float | None,
    humidity: float | None,
    changing: list[int],
    reserved: list[tuple[int, int]],
) -> list[ValueCandidate]:
    """Nibble-aligned windows reading as the temperature/humidity displayed.

    Searching blindly finds plausible numbers in random bits: a value read
    on the device (or a thermometer next to it) is required.
    """
    if reference is None and humidity is None:
        return []
    length = len(frames[0])
    out: list[ValueCandidate] = []
    starts = sorted(set(range(0, length, 4)) | set(range(length % 4, length, 4)))
    for size in (12, 10, 8):
        for start in starts:
            end = start + size
            if end > length:
                continue
            windows = [f[start:end] for f in frames]
            if all(int(w, 2) == 0 for w in windows):
                continue
            # A measured value has its last bits changing between readings
            # (when the frames differ at all inside it).
            moves = any(p in changing for p in range(start, end))
            if len(frames) > 2 and not moves:
                continue
            # Bits of check fields and checksums are not measured values.
            if any(start < b and a < end for a, b in reserved):
                continue
            # The least significant bits end the window: a changing run going
            # on past it means the window cuts another field (a checksum
            # right after the value is fine).
            if (
                end - 1 in changing
                and end in changing
                and not any(a <= end < b for a, b in reserved)
            ):
                continue
            encodings = TEMP_ENCODINGS if size >= 10 and reference is not None else ()
            for encoding in encodings:
                values = [_decode_value(w, encoding) for w in windows]
                if any(v is None for v in values):
                    continue
                vals = [float(v) for v in values if v is not None]
                if not all(-30 <= v <= 50 for v in vals):
                    continue
                if max(vals) - min(vals) > 5:
                    continue
                if (
                    min(abs(v - reference) for v in vals) > 0.6
                    or max(abs(v - reference) for v in vals) > 3
                ):
                    continue
                out.append(ValueCandidate("temperature", start, end, encoding, vals))
            if size == 8 and humidity is not None:
                vals = [float(int(w, 2)) for w in windows]
                if (
                    all(5 <= v <= 99 for v in vals)
                    and min(abs(v - humidity) for v in vals) <= 3
                    and max(abs(v - humidity) for v in vals) <= 10
                ):
                    out.append(ValueCandidate("humidity", start, end, "integer", vals))
    # Fewer candidates is more useful: keep the narrowest spreads, one
    # encoding per distinct reading, no humidity overlapping a temperature.
    out.sort(key=lambda c: (max(c.values) - min(c.values), c.end - c.start))
    temps: list[ValueCandidate] = []
    for cand in out:
        if cand.kind != "temperature" or any(
            t.start == cand.start and t.end == cand.end and t.values == cand.values
            for t in temps
        ):
            continue
        temps.append(cand)
    temps = temps[:3]
    hums = [
        c
        for c in out
        if c.kind == "humidity"
        and not any(c.start < t.end and t.start < c.end for t in temps)
    ][:2]
    return temps + hums


def analyse(
    frames: list[str],
    reference: float | None = None,
    humidity: float | None = None,
) -> Analysis:
    """Compare frames (bit strings) of one device."""
    lengths = {len(f) for f in frames}
    if not frames:
        return Analysis(0, 0, 0, warnings=["no_frames"])
    if len(lengths) != 1:
        # Keep the most common length.
        common = max(lengths, key=lambda n: sum(len(f) == n for f in frames))
        frames = [f for f in frames if len(f) == common]
        warnings = ["mixed_lengths"]
    else:
        warnings = []
    result = Analysis(len(frames[0]), len(frames), len(set(frames)), warnings=warnings)
    if result.distinct < 2:
        result.warnings.append("identical")
        result.fields = _fields(frames)
        result.id_bits = result.length
        return result

    result.fields = _fields(frames)
    first = result.fields[0]
    result.id_bits = first.size if first.constant else 0
    if result.id_bits < 8:
        result.warnings.append("different_devices")
    changing = [
        i for f in result.fields if not f.constant for i in range(f.start, f.end)
    ]
    # With two distinct frames, any two differing windows look related.
    if result.distinct >= 3:
        result.relations = _relations(frames, changing)
    result.checksums = _checksums(frames)
    reserved = [w for rel in result.relations for w in (rel.first, rel.second)]
    reserved += [(result.length - c.width, result.length) for c in result.checksums]
    result.values = _values(frames, reference, humidity, changing, reserved)
    if result.distinct == 2:
        result.warnings.append("few_frames")
    return result
