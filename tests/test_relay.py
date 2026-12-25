"""Relay mode: a received signal presses a stored button."""

import asyncio

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.rflink_ui import DOMAIN
from custom_components.rflink_ui import relay as relay_mod
from flow_paths import pick

SOURCE_LINE = "20;30;NewKaku;ID=00c3a01;SWITCH=2;CMD=OFF;"
SOURCE = "10;NewKaku;00c3a01;2;OFF;"
TARGET = "10;Kaku;41;1;ON;"


def _options(relay_from=None):
    button = {"name": "Lampe", "command": TARGET, "device_id": "Kaku_41_1"}
    if relay_from:
        button["relay_from"] = relay_from
    return {"switches": {"Kaku_41_1": "Lamp"}, "buttons": {"b1": button}}


async def _setup(hass, options):
    entry = MockConfigEntry(domain=DOMAIN, data={"port": "COM1"}, options=options)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await asyncio.sleep(0.01)
    return entry


def _sent(written, frame):
    return sum(frame.encode() in line for line in written)


async def test_received_signal_presses_button(hass, mock_serial_connection):
    entry = await _setup(hass, _options([SOURCE]))
    hub = entry.runtime_data.hub
    written = mock_serial_connection["writer"].written

    hub.handle_line(SOURCE_LINE)
    await hass.async_block_till_done()
    await asyncio.sleep(0.05)
    assert _sent(written, TARGET) == 1

    # The same press reported again: relayed once only
    hub.handle_line(SOURCE_LINE.replace(";30;", ";31;"))
    await hass.async_block_till_done()
    await asyncio.sleep(0.05)
    assert _sent(written, TARGET) == 1

    # Another signal: nothing
    hub.handle_line("20;32;NewKaku;ID=00c3a01;SWITCH=3;CMD=OFF;")
    await hass.async_block_till_done()
    assert _sent(written, TARGET) == 1


async def test_relay_pauses_on_flood(hass, mock_serial_connection, monkeypatch):
    monkeypatch.setattr(relay_mod, "DEBOUNCE", 0.0)
    entry = await _setup(hass, _options([SOURCE]))
    hub = entry.runtime_data.hub
    written = mock_serial_connection["writer"].written
    for n in range(15):
        hub.handle_line(SOURCE_LINE.replace(";30;", f";{40 + n};"))
        await hass.async_block_till_done()
        await asyncio.sleep(0.02)
    assert _sent(written, TARGET) == relay_mod.BURST_MAX


async def _relay_form(hass, entry):
    flows = hass.config_entries.options
    result = await flows.async_init(entry.entry_id)
    result = await flows.async_configure(result["flow_id"], {"next_step_id": "manage"})
    result = await flows.async_configure(
        result["flow_id"], {"device": "device|switches|Kaku_41_1"}
    )
    result = await flows.async_configure(
        result["flow_id"], {"next_step_id": "manage_buttons"}
    )
    result = await flows.async_configure(result["flow_id"], {"button": "b1"})
    assert "manage_relay" in result["menu_options"]
    return await flows.async_configure(
        result["flow_id"], {"next_step_id": "manage_relay"}
    )


async def test_choose_relay_signals(hass, mock_serial_connection):
    entry = await _setup(hass, _options())
    hub = entry.runtime_data.hub
    flows = hass.config_entries.options

    result = await _relay_form(hass, entry)
    assert result["step_id"] == "manage_relay"
    hub.handle_line(SOURCE_LINE)
    await hass.async_block_till_done()
    # Refresh: the received signal is offered, nothing saved
    result = await flows.async_configure(
        result["flow_id"], {"relay_from": [], "refresh": True}
    )
    assert result["step_id"] == "manage_relay"
    offered = result["data_schema"].schema["relay_from"].config["options"]
    assert SOURCE in [o["value"] for o in offered]
    assert "relay_from" not in entry.options["buttons"]["b1"]

    # Its own signal would loop
    result = await flows.async_configure(
        result["flow_id"], {"relay_from": [TARGET], "refresh": False}
    )
    assert result["errors"] == {"relay_from": "relay_loop"}
    result = await flows.async_configure(
        result["flow_id"], {"relay_from": ["nonsense"], "refresh": False}
    )
    assert result["errors"] == {"relay_from": "invalid_command"}

    result = await flows.async_configure(
        result["flow_id"], {"relay_from": [SOURCE], "refresh": False}
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    assert entry.options["buttons"]["b1"]["relay_from"] == [SOURCE]

    # Kept when the button is edited
    result = await pick(hass, entry, "edit", "[cmd] b1")
    assert result["step_id"] == "edit_button"
    result = await flows.async_configure(
        result["flow_id"], {"name": "Lampe 2", "signal": TARGET}
    )
    assert result["type"] == "create_entry", result.get("errors")
    assert entry.options["buttons"]["b1"]["relay_from"] == [SOURCE]
