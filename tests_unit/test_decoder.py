"""Tests for the offline pulse decoder, on synthetic RFLink debug signals."""

import random

from conftest import decoder as dec


def _round30(value):
    # RFLink prints pulse durations in steps of ~30 µs
    return int(round(value / 30) * 30)


def ev1527(bits, t=350, repeats=5, jitter=60, seed=1):
    rnd = random.Random(seed)
    j = lambda v: _round30(v + rnd.uniform(-jitter, jitter))
    pulses = [j(t), j(31 * t)]  # leading sync (seen mid-transmission)
    for _ in range(repeats):
        for bit in bits:
            pulses += [j(3 * t), j(t)] if bit == "1" else [j(t), j(3 * t)]
        pulses += [j(t), j(31 * t)]  # sync
    return pulses


def ppm(bits, mark=500, zero=1000, one=2000, repeats=4, seed=2):
    rnd = random.Random(seed)
    j = lambda v: _round30(v + rnd.uniform(-50, 50))
    pulses = []
    for _ in range(repeats):
        for bit in bits:
            pulses += [j(mark), j(one if bit == "1" else zero)]
        pulses += [j(mark), j(9000)]
    return pulses


CODE = "010110100001101100101100"  # 0x5A1B2C


def test_ev1527_decoded_with_id_and_data():
    results = dec.decode(ev1527(CODE))
    best = results[0]
    assert best.method == dec.METHOD_EV1527
    assert best.bits == CODE
    assert best.hex == "5A1B2C"
    assert best.repeats == 5 and best.frames == 5
    assert 300 <= best.unit <= 400
    assert 2.5 <= best.ratio <= 3.5
    assert best.details["ev1527_id"] == "5A1B2"
    assert best.details["ev1527_data"] == "1100"


def test_pt2262_tristate():
    # PT2262 trits 0=00, 1=11, F=01
    trits = "0F1F0011FF10"
    bits = "".join({"0": "00", "1": "11", "F": "01"}[t] for t in trits)
    best = dec.decode(ev1527(bits))[0]
    assert best.details["pt2262"] == trits


def test_expected_bits_filter_and_generic_pwm():
    # 1:2 ratio pulse width, 32 bits: not EV1527, generic PWM finds it
    bits = "11001010111100000101010111001100"
    rnd = random.Random(3)
    pulses = []
    for _ in range(3):
        for b in bits:
            pulses += [400, 800] if b == "0" else [800, 400]
        pulses += [400, 8000]
    pulses = [_round30(v + rnd.uniform(-40, 40)) for v in pulses]
    results = dec.decode(pulses)
    assert results[0].method == dec.METHOD_PWM
    assert results[0].bits == bits
    assert all(r.method != dec.METHOD_EV1527 for r in results)
    assert dec.decode(pulses, expected_bits=24) == []


def test_ppm_weather_like():
    bits = "100110100011110000101101" + "010011001010"
    results = dec.decode(ppm(bits))
    best = next(r for r in results if r.method == dec.METHOD_PPM)
    assert best.bits == bits
    assert best.repeats == 4


def test_one_corrupted_repeat_does_not_win():
    pulses = ev1527(CODE, repeats=4)
    # corrupt one bit of the second frame: swap mark/space of bit 3
    start = 2 + 49 + 1 + 2 * 3
    pulses[start], pulses[start + 1] = pulses[start + 1], pulses[start]
    best = dec.decode(pulses)[0]
    assert best.bits == CODE
    assert best.repeats == 3 and best.frames == 4


def test_noise_gives_nothing_reliable():
    rnd = random.Random(5)
    noise = [rnd.choice([120, 180, 240, 3000, 60]) for _ in range(200)]
    for result in dec.decode(noise):
        assert result.confidence < 0.5


def test_frames_summary():
    count, size, gap = dec.frames_summary(ev1527(CODE))
    assert count == 5 and size == 49
    assert 10 < gap < 11.5
    assert dec.frames_summary([1, 2]) == (0, 0, None)


def test_sequence_starting_with_a_space():
    pulses = [5000] + ev1527(CODE)[2:]  # starts with a silence
    best = dec.decode(pulses)[0]
    assert best.bits == CODE and best.method == dec.METHOD_EV1527


# Real capture of an RFLink gateway, known to be EV1527_0A7F71_4.
REAL_EV1527 = (
    "990,240,240,930,900,240,240,930,240,930,900,240,900,240,900,240,900,240,"
    "900,240,900,240,900,240,240,930,900,240,900,240,900,240,240,930,240,930,"
    "240,930,900,240,240,930,900,240,240,930,240,930,240,6990"
)


def test_real_single_frame_ev1527():
    pulses = [int(v) for v in REAL_EV1527.split(",")]
    results = dec.decode(pulses)
    best = results[0]
    assert best.method == dec.METHOD_EV1527
    assert best.hex == "A7F714"
    assert best.details["rflink_id"] == "EV1527_0A7F71_4"
    assert best.sync_ok and best.confidence >= 0.7
    # Not mistaken for pulse distance coding (marks are not constant)
    assert all(r.method != dec.METHOD_PPM for r in results)
    # Invalid PT2262 codes are not shown
    assert "pt2262" not in best.details


def id20_cmd(device_bits, command, pair="01", repeats=3, seed=7, merged_tail=False):
    rnd = random.Random(seed)
    j = lambda v: _round30(v + rnd.uniform(-60, 60))
    cmd = format(command, "04b")
    check = "".join("1" if b == "0" else "0" for b in cmd)
    bits = device_bits + check + pair + cmd
    pulses = []
    for _ in range(repeats):
        for bit in bits:
            # 0: short mark (320-450) + long space; 1: long mark (1070-1250)
            pulses += [j(1160), j(390)] if bit == "1" else [j(390), j(1160)]
        if merged_tail:
            # Real remote: the space of the last bit is the frame gap.
            pulses[-1] = j(6800)
        else:
            pulses += [j(390), j(12000)]
    return bits, pulses


DEVICE20 = "01011010000110110010"  # 5A1B2


def test_id20_command_with_check():
    bits, pulses = id20_cmd(DEVICE20, 3)
    best = dec.decode(pulses)[0]
    assert best.method == dec.METHOD_ID20_CMD
    assert best.bits == bits
    assert best.details["id20"] == "5A1B2"
    assert best.details["command"] == "3"
    assert best.details["check_bits"] == "1100"
    assert best.details["pair"] == "01"
    assert best.confidence == 1.0


def test_id20_single_frame_trusted_by_check():
    _, pulses = id20_cmd(DEVICE20, 9, pair="10", repeats=1)
    best = dec.decode(pulses)[0]
    assert best.method == dec.METHOD_ID20_CMD
    assert best.details["command"] == "9"
    assert best.confidence == 0.75


def test_id20_bad_check_rejected():
    bits, _ = id20_cmd(DEVICE20, 3, repeats=2)
    assert dec.id20_cmd_check(bits)
    broken = bits[:20] + "0000" + bits[24:]
    assert not dec.id20_cmd_check(broken)
    assert not dec.id20_cmd_check(bits[:24] + "11" + bits[26:])
    # EV1527 (24 bits) never matches this hypothesis
    assert all(r.method != dec.METHOD_ID20_CMD for r in dec.decode(ev1527(CODE)))


def test_real_fan_remote_light_toggle():
    """Real capture: the 30th bit is carried by the mark before the gap."""
    from pathlib import Path

    raw = (Path(__file__).parent / "fan_light_toggle.txt").read_text().strip()
    pulses = [int(v) for v in raw.split("=")[-1].strip(";").split(",")]
    best = dec.decode(pulses)[0]
    assert best.method == dec.METHOD_ID20_CMD
    assert best.bits == "000010011010110110111001100110"
    assert best.details["id20"] == "09ADB"
    assert best.bits[20:] == "1001100110"
    assert best.details["name_fr"] == "lumière marche/arrêt"
    assert best.repeats == 5 and best.confidence > 0.8


def test_id20_tail_bit_one():
    # Command ending with 1: the final mark is long.
    bits, pulses = id20_cmd(DEVICE20, 7, repeats=3, merged_tail=True)
    best = dec.decode(pulses)[0]
    assert best.method == dec.METHOD_ID20_CMD
    assert best.bits == bits
    assert best.details["command"] == "7"
    assert best.details["name_fr"] == "lumière couleur plus chaude"


def _replay(signed, repeats=3, gap=10000):
    """What a receiver gets when ESPHome repeats the frame."""
    seq = []
    for _ in range(repeats):
        seq += [abs(v) for v in signed] + [gap]
    return seq


def test_encode_roundtrip_all_methods():
    # Real fan capture -> clean frame -> decodes to the same bits
    from pathlib import Path

    raw = (Path(__file__).parent / "fan_light_toggle.txt").read_text().strip()
    pulses = [int(v) for v in raw.split("=")[-1].strip(";").split(",")]
    best = dec.decode(pulses)[0]
    clean = dec.encode_result(best)
    assert len(clean) == 59 and clean[0] > 0 and clean[-1] > 0
    assert all(abs(v) % 10 == 0 for v in clean)
    again = dec.decode(_replay(clean))[0]
    assert again.method == dec.METHOD_ID20_CMD and again.bits == best.bits

    # EV1527 real capture
    real = [int(v) for v in REAL_EV1527.split(",")]
    best = dec.decode(real)[0]
    again = dec.decode(_replay(dec.encode_result(best)))[0]
    assert again.details["rflink_id"] == "EV1527_0A7F71_4"

    # Pulse distance
    bits = "100110100011110000101101" + "010011001010"
    best = next(r for r in dec.decode(ppm(bits)) if r.method == dec.METHOD_PPM)
    again = dec.decode(_replay(dec.encode_result(best), gap=9000))
    assert any(r.method == dec.METHOD_PPM and r.bits == bits for r in again)


def test_raw_capture_frame_and_code():
    from pathlib import Path

    raw = (Path(__file__).parent / "fan_light_toggle.txt").read_text().strip()
    pulses = [int(v) for v in raw.split("=")[-1].strip(";").split(",")]
    frame = dec.raw_capture_frame(pulses)
    assert len(frame) == 59 and frame[0] > 0 and frame[1] < 0 and frame[-1] > 0
    assert dec.esphome_code([330, -1080, 330]) == "330,-1080,330"
    assert dec.decode(_replay(frame))[0].bits.endswith("1001100110")


# --------------------------------------------------------------- timing variants


def pwm_frames(bits, t, ratio, repeats=4, gap=12000, preamble=(), jitter=30, seed=3):
    rnd = random.Random(seed)
    j = lambda v: _round30(v + rnd.uniform(-jitter, jitter))
    pulses = []
    for _ in range(repeats):
        pulses += [j(v) for v in preamble]
        for bit in bits:
            pulses += [j(ratio * t), j(t)] if bit == "1" else [j(t), j(ratio * t)]
        pulses += [j(t), gap]
    return pulses


def test_ev1527_clone_with_ratio_two():
    pulses = pwm_frames(CODE, t=320, ratio=2, gap=320 * 20)
    best = dec.decode(pulses)[0]
    assert best.method == dec.METHOD_EV1527
    assert best.bits == CODE and best.sync_ok
    assert best.details["rflink_id"] == "EV1527_05A1B2_12"


def test_ev1527_clone_with_ratio_four_and_half():
    pulses = pwm_frames(CODE, t=250, ratio=4.5, gap=250 * 36)
    best = dec.decode(pulses)[0]
    assert best.method == dec.METHOD_EV1527 and best.bits == CODE


def test_start_pulse_is_trimmed_and_re_emitted():
    # Start pulse: 9 T space, shorter than the gap between frames
    pulses = pwm_frames(CODE, t=250, ratio=3, preamble=(250, 2250), gap=9000)
    best = dec.decode(pulses, expected_bits=24)[0]
    assert best.bits == CODE
    assert best.details["timing"] == dec.TIMING_TRIMMED
    assert len(best.preamble) == 2 and 2100 <= best.preamble[1] <= 2400
    code = dec.encode_result(best)
    assert code[0] > 0 and code[1] < -2000  # start pulse first
    assert len(code) == 2 + 48 + 1  # start pulse, 24 bits, sync mark


def test_long_symbols_need_a_larger_gap_threshold():
    # Long symbol 7 T: longer than the 6 T split threshold
    bits = "1011001110001011"
    pulses = pwm_frames(bits, t=450, ratio=7, gap=20000)
    results = {r.method: r for r in dec.decode(pulses)}
    best = results[dec.METHOD_PWM]
    assert best.bits == bits and best.repeats == 4
    assert best.details["gap_factor"] in ("10", "16")


def test_relative_variant_survives_a_strong_drift():
    # Clock slows down along the frame: a late "short" is longer than an
    # early "long", one threshold cannot separate them
    bits = "0110100111010010"
    frame = []
    for i, bit in enumerate(bits):
        t = 150 + 40 * i
        frame += [3 * t, t] if bit == "1" else [t, 3 * t]
    frame.append(150)
    assert dec._decode_pwm_frame(frame) is None
    decoded = dec._decode_pwm_relative(frame)
    assert decoded is not None and decoded[0] == bits
    pulses = (frame + [15000]) * 3
    best = next(r for r in dec.decode(pulses) if r.method == dec.METHOD_PWM)
    assert best.bits == bits and best.details["timing"] == dec.TIMING_RELATIVE


def test_tail_bit_on_any_length():
    # 20 bits, no sync: the last space merges with the gap
    bits = "10110010111000110101"
    rnd = random.Random(9)
    pulses = []
    for _ in range(3):
        for bit in bits:
            pulses += [900, 300] if bit == "1" else [300, 900]
        pulses[-1] = 10000 + rnd.randint(0, 300)
    results = dec.decode(pulses, expected_bits=20)
    best = next(r for r in results if r.method == dec.METHOD_PWM)
    assert best.bits == bits and best.details["timing"] == dec.TIMING_TAIL


def test_ppm_with_start_pulse():
    bits = "110100101100101001110001"
    rnd = random.Random(4)
    pulses = []
    for _ in range(3):
        pulses += [500, 2400]  # start pulse: longer space than any bit
        for bit in bits:
            pulses += [500 + rnd.randint(-30, 30), 1900 if bit == "1" else 950]
        pulses += [500, 9000]
    best = next(r for r in dec.decode(pulses) if r.method == dec.METHOD_PPM)
    assert best.bits == bits


def test_repeat_code():
    assert dec.repeat_code("300,-900,900,-300", 1, 7000) == "300,-900,900"
    assert (
        dec.repeat_code("300,-900,900", 3, 7000)
        == "300,-900,900,-7000,300,-900,900,-7000,300,-900,900"
    )
    assert dec.repeat_code("300, -900 ,900,-12000", 2, 5000) == (
        "300,-900,900,-5000,300,-900,900"
    )


def test_check_esphome_code():
    good = ",".join(["330", "-1080"] * 6)
    assert dec.check_esphome_code(good) is None
    assert "short" in dec.check_esphome_code("330,-1080")
    assert "start" in dec.check_esphome_code("-" + good)
    assert "alternate" in dec.check_esphome_code("330,1080," + good)
    assert "range" in dec.check_esphome_code("10,-1080," + good)
    assert "number" in dec.check_esphome_code("abc," + good)
