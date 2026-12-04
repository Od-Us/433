"""RFLink commands re-built as pulses for the ESPHome transmitter."""

import importlib

from conftest import PKG
from conftest import decoder as dec
from conftest import devices as d

enc = importlib.import_module(f"{PKG}.encoder")


def _received(pulses, repeats=4, gap=10850):
    """Unsigned capture of the frame repeated as a remote would send it."""
    frame = [abs(v) for v in pulses]
    out = []
    for _ in range(repeats):
        out += frame + [gap]
    return out


def test_ev1527_round_trip():
    command = "10;EV1527;0ABCDE;12;ON;"
    pulses = enc.command_pulses(command)
    assert len(pulses) == 49  # 24 bits x 2 + sync mark
    assert pulses[0] > 0 and pulses[-1] > 0
    best = dec.decode(_received(pulses))[0]
    assert best.details["rflink_id"] == "EV1527_0ABCDE_12"
    assert enc.result_command(best) == command
    assert dec.check_esphome_code(enc.command_esphome_code(command)) is None


def test_switch_hex_and_decimal():
    a = enc.command_pulses("10;EV1527;01234;0a;ON;")
    b = enc.command_pulses("10;EV1527;01234;10;ON;")
    assert a == b  # 0x0a and decimal 10 are the same 4 data bits
    assert enc.command_pulses("10;EV1527;01234;2;OFF;") == enc.command_pulses(
        "10;EV1527;01234;02;ON;"
    )


def test_unsupported():
    assert enc.command_pulses("10;Kaku;41;1;ON;") is None
    assert enc.command_pulses("10;EV1527;zz;1;ON;") is None
    assert enc.command_pulses("10;EV1527;1FFFFF;1;ON;") is None  # > 20 bits
    assert enc.command_pulses("garbage") is None
    assert not enc.can_send_by_esphome(None)
    assert enc.can_send_by_esphome("10;ev1527;00001;1;ON;")
    assert enc.result_command(None) is None


def test_transmit_via():
    options = {
        "switches": {
            "EV1527_0ABCDE_1": {"name": "Plug", "tx_via": "esphome"},
            "Kaku_41_1": "Lamp",
        }
    }
    assert d.transmit_via(options, "EV1527_0ABCDE_1") == "esphome"
    assert d.transmit_via(options, "Kaku_41_1") == "rflink"
    # A button has its own choice, whatever its device's
    assert d.transmit_via(options, "EV1527_0ABCDE_1", {"command": "x"}) == "rflink"
    button = {"command": "x", "tx_via": "esphome"}
    assert d.transmit_via(options, "Kaku_41_1", button) == "esphome"
