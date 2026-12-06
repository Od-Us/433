"""RFLink transmit plugins re-built as pulses for the ESP."""

import importlib

import pytest
from conftest import PKG
from conftest import decoder as dec

tx = importlib.import_module(f"{PKG}.rflink_tx")
enc = importlib.import_module(f"{PKG}.encoder")


def _pairs(pulses, start, count, size):
    return [
        tuple(pulses[start + i * size : start + (i + 1) * size]) for i in range(count)
    ]


def test_kaku_frame():
    pulses = tx.rflink_pulses("10;Kaku;00004d;1;OFF;")
    # 9 frames of 12 tri-state bits + sync, last silence dropped
    assert len(pulses) == 9 * 50 - 1
    zero, floating = (360, -1080, 360, -1080), (360, -1080, 1080, -360)
    bits = [1 if q == floating else 0 for q in _pairs(pulses, 0, 12, 4)]
    # house M (0x4d - 'A' = 12), unit 1, OFF: 0x60C sent LSB first
    value = sum(b << i for i, b in enumerate(bits))
    assert value == 0x60C
    assert pulses[48:50] == [360, -11160]
    on = tx.rflink_pulses("10;Kaku;00004d;1;ON;")
    bits_on = [1 if q == floating else 0 for q in _pairs(on, 0, 12, 4)]
    assert sum(b << i for i, b in enumerate(bits_on)) == 0xE0C


def test_newkaku_frame_and_dim():
    pulses = tx.rflink_pulses("10;NewKaku;00c142;1;ON;")
    assert len(pulses) == 5 * 132 - 1
    assert pulses[:2] == [335, -2730]
    one, zero = (260, -1300, 260, -260), (260, -260, 260, -1300)
    frame = _pairs(pulses, 2, 32, 4)
    assert all(q in (one, zero) for q in frame)
    value = 0
    for q in frame:
        value = (value << 1) | (q == one)
    # 26-bit address, group, on/off, unit - 1
    assert value == (0xC142 << 6) | (1 << 4) | 0
    dim = tx.rflink_pulses("10;NewKaku;00c142;1;7;")
    assert len(dim) == 5 * 148 - 1
    assert tuple(dim[2 + 27 * 4 : 2 + 28 * 4]) == (260, -260, 260, -260)


def test_x10_frame():
    pulses = tx.rflink_pulses("10;X10;000041;1;ON;")
    assert pulses[:2] == [4500, -3750]
    value = 0
    for q in _pairs(pulses, 2, 32, 2):
        value = (value << 1) | (q == (375, -1500))
    assert value == 0x609F00FF  # A1 ON, the classic X10 RF code


@pytest.mark.parametrize(
    "command",
    [
        "10;Kaku;00004d;3;ON;",
        "10;NewKaku;0cac142;2;OFF;",
        "10;NewKaku;0cac142;2;ALLON;",
        "10;AB400D;00004d;1;OFF;",
        "10;Impuls;00004d;1;ON;",
        "10;PT2262;000041;1;OFF;",
        "10;TriState;08000a;2;OFF;",
        "10;Eurodomest;123456;1;ON;",
        "10;Blyss;ff98aa;A1;OFF;",
        "10;Avidsen;ff98aa;B2;ON;",
        "10;Conrad;ff0607;1;OFF;",
        "10;Kambrook;050325;a1;ON;",
        "10;HomeEasy;7900b100;3;ON;",
        "10;FA500;0d00b90;1;ON;",
        "10;Powerfix;000080;0;ON;",
        "10;SelectPlus;001c33;1;ON;",
        "10;Byron;112233;01;OFF;",
        "10;Byron MP;001c33;1;ON;",
        "10;Deltronic;001c33;1;ON;",
        "10;FA20RF;67f570;1;ON;",
        "10;BrelMotor;123456;01;UP;",
        "10;HomeConfort;01b523;D3;ON;",
        "10;TRC02RGB;03023c;00;ON;",
    ],
)
def test_valid_esphome_code(command):
    pulses = tx.rflink_pulses(command)
    assert pulses, command
    code = ",".join(str(v) for v in pulses)
    assert dec.check_esphome_code(code) is None
    assert len(pulses) <= 2000
    assert enc.can_send_by_esphome(command)
    signal = enc.command_signal(command)
    assert signal[1] is True and len(signal[0]) == len(pulses)  # Blyss: time stamp


def test_unknown_and_silent():
    assert tx.rflink_pulses("10;RTS;123456;1;UP;") is None
    assert tx.rflink_pulses("10;Kaku;41;1;ON;") is None  # not the gateway's format
    assert tx.rflink_pulses("garbage") is None
    assert tx.rflink_pulses("10;FA20RF;67f570;1;OFF;") == []  # accepted, nothing sent
    assert not enc.can_send_by_esphome("10;RTS;123456;1;UP;")
    # EV1527 keeps its own single frame
    assert enc.command_signal("10;EV1527;0ABCDE;1;ON;")[1] is False


def test_bursts_code_limit():
    frame = [300, -900] * 300
    code = enc.bursts_code(frame, 10, 7000)
    values = [int(v) for v in code.split(",")]
    assert len(values) <= 2000
    assert values.count(-7000) == 2  # 3 bursts fit


def test_ab400d_round_trip_with_received_id():
    # Received as 20;..;AB400D;ID=41;SWITCH=1;CMD=ON; -> house A, button 1
    assert enc.normalize_command("10;AB400D;41;1;ON;") == "10;AB400D;000041;1;ON;"
    pulses, complete = enc.command_signal("10;AB400D;41;1;ON;")
    assert complete
    floating = (360, -1080, 1080, -360)
    bits = [1 if q == floating else 0 for q in _pairs(pulses, 0, 12, 4)]
    value = sum(b << i for i, b in enumerate(bits))
    # What the gateway's receiver expects for AB400D A1 ON (Sartano layout)
    house = (~value & 0x1F) + 0x41
    unit = {0x1E: 1, 0x1D: 2, 0x1B: 3, 0x17: 4, 0x0F: 5}[(value >> 5) & 0x1F]
    assert (chr(house), unit, (value >> 10) & 3) == ("A", 1, 2)
    off = enc.command_signal("10;AB400D;41;3;OFF;")[0]
    bits = [1 if q == floating else 0 for q in _pairs(off, 0, 12, 4)]
    value = sum(b << i for i, b in enumerate(bits))
    assert ((value >> 5) & 0x1F, (value >> 10) & 3) == (0x1B, 1)
    # Buttons 1 to 5 only
    assert enc.command_signal("10;AB400D;41;6;ON;") is None
    # Other protocols untouched
    assert enc.normalize_command("10;NewKaku;00c142;1;ON;") == "10;NewKaku;00c142;1;ON;"
