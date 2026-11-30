"""Structure analysis of several frames of the same device."""

import random

from conftest import analysis as an
from conftest import decoder as dec

FAN_ID = "00001001101011011011"  # 0x09ADB


def _invert(bits):
    return "".join("1" if b == "0" else "0" for b in bits)


def fan(pair, command):
    cmd = format(command, "04b")
    return FAN_ID + _invert(cmd) + pair + cmd


def crc8(bits, poly=0x31):
    return format(an._crc(bits, 8, poly), "08b")


def sensor(temp_tenths, hum, ident="10110010"):
    data = ident + "0110" + "1001" + format(temp_tenths, "012b") + format(hum, "08b")
    return data + format(int(crc8(data), 2) ^ 0x5A, "08b")


def test_fan_remote_structure():
    frames = [fan("01", n) for n in (0, 1, 2, 9, 10, 11)] + [fan("10", 6)]
    result = an.analyse(frames)
    assert result.id_bits == 20  # the identifier is found exactly
    assert result.mask.startswith("=" * 20)
    rel = result.relations[0]
    assert rel.inverted and rel.first == (20, 24) and rel.second == (26, 30)
    assert not result.values and not result.warnings


def test_sensor_crc_and_values():
    frames = [sensor(215 + 3 * i, 48 + i) for i in range(5)]
    result = an.analyse(frames, reference=21.8, humidity=50)
    chk = result.checksums[0]
    assert chk.width == 8 and chk.name == "crc8:0x31"
    assert chk.random_match < 1e-4
    temps = [v for v in result.values if v.kind == "temperature"]
    assert (temps[0].start, temps[0].end) == (16, 28)
    assert temps[0].values[0] == 21.5
    hums = [v for v in result.values if v.kind == "humidity"]
    assert (hums[0].start, hums[0].end) == (28, 36)


def test_negative_temperature_signed():
    frames = [sensor((t + 4096) % 4096, 60) for t in (-52, -49, -45, -40)]
    result = an.analyse(frames, reference=-4.9)
    temp = next(v for v in result.values if v.kind == "temperature")
    assert temp.encoding == "signed/10" and temp.values[0] == -5.2


def test_sum_checksum_with_offset():
    rnd = random.Random(2)
    frames = []
    for _ in range(5):
        data = "1100" + "".join(rnd.choice("01") for _ in range(20))
        words = [int(data[i : i + 4], 2) for i in range(0, 24, 4)]
        frames.append(data + format((sum(words) + 7) & 0xF, "04b"))
    chk = an.analyse(frames).checksums[0]
    assert chk.name == "sum" and chk.offset and chk.constant == 7


def test_no_values_without_reference():
    frames = [sensor(215 + 3 * i, 48 + i) for i in range(5)]
    assert an.analyse(frames).values == []


def test_identical_and_different_devices():
    assert "identical" in an.analyse([fan("01", 1)] * 3).warnings
    rnd = random.Random(7)
    noise = ["".join(rnd.choice("01") for _ in range(32)) for _ in range(5)]
    result = an.analyse(noise)
    assert "different_devices" in result.warnings
    assert not result.checksums


def test_random_frames_give_few_false_findings():
    false = 0
    for seed in range(200):
        rnd = random.Random(seed)
        size = rnd.choice([24, 32, 36, 40])
        ident = "".join(rnd.choice("01") for _ in range(16))
        frames = [
            ident + "".join(rnd.choice("01") for _ in range(size - 16))
            for _ in range(rnd.randint(3, 8))
        ]
        result = an.analyse(frames, reference=rnd.uniform(-5, 30))
        false += bool(result.checksums) + bool(result.values)
    assert false <= 10  # under 5 %


def test_mixed_lengths_ignored():
    frames = [fan("01", n) for n in range(4)] + ["1010"]
    result = an.analyse(frames)
    assert "mixed_lengths" in result.warnings and result.frames == 4


def test_from_pulses_to_structure():
    """Decode several captures like the monitor does, then compare them."""

    def pulses_of(bits):
        out = []
        for _ in range(4):
            for bit in bits:
                out += [1050, 360] if bit == "1" else [360, 1050]
            out.append(1050 if bits[-1] == "1" else 360)
            out.append(9000)
        return out[:-1]

    frames = []
    for n in (0, 3, 5, 9):
        best = next(
            r for r in dec.decode(pulses_of(fan("01", n))) if r.method == "id20_cmd"
        )
        frames.append(best.bits)
    result = an.analyse(frames)
    assert result.id_bits == 20 and result.relations[0].inverted
