"""Signal monitor: line details, full pulses and command buttons."""

import asyncio

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.rflink_ui import DOMAIN


async def _setup(hass, options):
    entry = MockConfigEntry(domain=DOMAIN, data={"port": "COM1"}, options=options)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await asyncio.sleep(0.01)
    return entry


def _seq(hub, raw):
    return str(next(e["seq"] for e in hub.history if e["raw"] == raw))


async def _open_monitor(hass, entry, level="decoded"):
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "monitor"}
    )
    if level != "decoded":
        # The lines offered for selection are those of the displayed level.
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"level": level, "raw_mode": "off"}
        )
    return result


async def test_detail_shows_every_pulse(hass, mock_serial_connection):
    entry = await _setup(hass, {})
    hub = entry.runtime_data.hub
    pulses = ",".join(str(300 + i) for i in range(120))
    raw = f"20;05;DEBUG;Pulses=120;Pulses(uSec)={pulses};"
    hub.handle_line(raw)

    result = await _open_monitor(hass, entry, "raw")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"level": "raw", "raw_mode": "off", "line": _seq(hub, raw)}
    )
    assert result["step_id"] == "monitor_detail"
    text = result["description_placeholders"]["pulses"]
    assert "120 pulses" in text
    assert " 419" in text  # last pulse, not truncated
    # The complete line is offered for copy
    copy_key = next(k for k in result["data_schema"].schema if str(k) == "copy")
    assert copy_key.description["suggested_value"] == raw


async def test_create_button_on_new_device(hass, mock_serial_connection):
    entry = await _setup(hass, {})
    hub = entry.runtime_data.hub
    raw = "20;01;Kaku;ID=41;SWITCH=1;CMD=ON;"
    hub.handle_line(raw)

    result = await _open_monitor(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"level": "decoded", "raw_mode": "off", "line": _seq(hub, raw)},
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"action": "command"}
    )
    assert result["step_id"] == "monitor_command"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "command": "10;Kaku;41;1;ON;",
            "name": "Garage on",
            "device": "new",
            "device_name": "Garage remote",
        },
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()

    ((button_id, cfg),) = entry.options["buttons"].items()
    assert cfg["command"] == "10;Kaku;41;1;ON;"
    state = hass.states.get("button.garage_remote_garage_on")
    assert state is not None

    await hass.services.async_call(
        "button",
        "press",
        {"entity_id": "button.garage_remote_garage_on"},
        blocking=True,
    )
    assert b"10;Kaku;41;1;ON;\n" in mock_serial_connection["writer"].written

    # Removing the command removes the entity
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "remove"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"device_id": f"[cmd] {button_id}"}
    )
    assert result["step_id"] == "delete_confirm"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"confirm": True}
    )
    await hass.async_block_till_done()
    assert hass.states.get("button.garage_remote_garage_on") is None


async def test_invalid_command_rejected(hass, mock_serial_connection):
    entry = await _setup(hass, {"switches": {"Kaku_41_1": "Lamp"}})
    hub = entry.runtime_data.hub
    raw = "20;02;Oregon;ID=0A4C;TEMP=00ba;"
    hub.handle_line(raw)
    result = await _open_monitor(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"level": "decoded", "raw_mode": "off", "line": _seq(hub, raw)},
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"action": "command"}
    )
    assert result["description_placeholders"]["note"]  # cannot be converted
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"command": "hello", "name": "X", "device": "dev|Kaku_41_1"},
    )
    assert result["errors"] == {"command": "invalid_command"}


async def test_decode_ev1527_from_pulses(hass, mock_serial_connection):
    entry = await _setup(hass, {})
    hub = entry.runtime_data.hub
    code = "010110100001101100101100"
    pulses = []
    for _ in range(4):
        for bit in code:
            pulses += [1050, 360] if bit == "1" else [360, 1050]
        pulses += [360, 10860]
    raw = f"20;06;DEBUG;Pulses={len(pulses)};Pulses(uSec)={','.join(map(str, pulses))};"
    hub.handle_line(raw)

    result = await _open_monitor(hass, entry, "raw")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"level": "raw", "raw_mode": "off", "line": _seq(hub, raw)}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"action": "decode"}
    )
    assert result["step_id"] == "monitor_decode"
    text = result["description_placeholders"]["results"]
    assert "0x5A1B2C" in text
    assert "5A1B2" in text

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"bits": 32, "action": "decode"}
    )
    assert "0x5A1B2C" not in result["description_placeholders"]["results"]


REAL_EV1527 = (
    "20;80;DEBUG;Pulses=50;Pulses(uSec)=990,240,240,930,900,240,240,930,240,930,"
    "900,240,900,240,900,240,900,240,900,240,900,240,900,240,240,930,900,240,900,"
    "240,900,240,240,930,240,930,240,930,900,240,240,930,900,240,240,930,240,930,"
    "240,6990;"
)


async def test_decode_real_capture_and_create_device(hass, mock_serial_connection):
    entry = await _setup(hass, {})
    hub = entry.runtime_data.hub
    hub.handle_line(REAL_EV1527)

    result = await _open_monitor(hass, entry, "raw")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"level": "raw", "raw_mode": "off", "line": _seq(hub, REAL_EV1527)},
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"action": "decode"}
    )
    assert "EV1527_0A7F71_4" in result["description_placeholders"]["results"]

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"action": "add_device"}
    )
    assert result["step_id"] == "decode_add"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"name": "Portail", "device_type": "Switch"}
    )
    assert result["type"] == "create_entry"
    assert entry.options["switches"] == {"EV1527_0A7F71_4": "Portail"}


def _fan_line(command, counter):
    ident = "00001001101011011011"
    cmd = format(command, "04b")
    inv = "".join("1" if b == "0" else "0" for b in cmd)
    bits = ident + inv + "01" + cmd
    pulses = []
    for _ in range(4):
        for bit in bits:
            pulses += [1050, 360] if bit == "1" else [360, 1050]
        pulses += [1050 if bits[-1] == "1" else 360, 9000]
    pulses = pulses[:-1]
    return (
        f"20;{counter:02X};DEBUG;Pulses={len(pulses)};"
        f"Pulses(uSec)={','.join(map(str, pulses))};"
    )


async def test_compare_captures_finds_the_structure(hass, mock_serial_connection):
    entry = await _setup(hass, {})
    hub = entry.runtime_data.hub
    lines = [_fan_line(n, 0x10 + i) for i, n in enumerate((0, 3, 5, 9, 10))]
    for line in lines:
        hub.handle_line(line)

    result = await _open_monitor(hass, entry, "raw")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"level": "raw", "raw_mode": "off", "line": _seq(hub, lines[0])},
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"action": "decode"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"action": "compare"}
    )
    assert result["step_id"] == "monitor_compare"
    assert result["description_placeholders"]["count"] == "5"

    # A single capture is refused
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"captures": [_seq(hub, lines[0])], "action": "analyse"}
    )
    assert result["errors"] == {"captures": "compare_too_few"}

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"captures": [_seq(hub, line) for line in lines], "action": "analyse"},
    )
    assert result["step_id"] == "monitor_analysis"
    text = result["description_placeholders"]["results"]
    assert "bits 0–19" in text and "0x09ADB" in text
    assert "inverse" in text

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"action": "decode"}
    )
    assert result["step_id"] == "monitor_decode"
