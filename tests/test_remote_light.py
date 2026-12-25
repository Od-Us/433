"""Buttons of a remote shown as a light / switch."""

import asyncio

from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.rflink_ui import DOMAIN

ON = "10;EV1527;0ABCDE;1;ON;"
OFF = "10;EV1527;0ABCDE;2;ON;"


def _options():
    remote = {"device_id": "remote_b_on", "device_name": "Salon"}
    return {
        "buttons": {
            "b_on": {"name": "Lumière", "command": ON} | remote,
            "b_off": {"name": "Éteindre", "command": OFF} | remote,
        }
    }


async def _setup(hass, options):
    entry = MockConfigEntry(domain=DOMAIN, data={"port": "COM1"}, options=options)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await asyncio.sleep(0.01)
    return entry


async def _edit(hass, entry, button_id, data):
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "edit"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"device_id": f"[cmd] {button_id}"}
    )
    assert result["step_id"] == "edit_button"
    result = await hass.config_entries.options.async_configure(result["flow_id"], data)
    assert result["type"] == "create_entry", result.get("errors")
    await hass.async_block_till_done()


async def test_button_to_light_and_back(hass, mock_serial_connection):
    entry = await _setup(hass, _options())
    written = mock_serial_connection["writer"].written
    reg = er.async_get(hass)
    assert len(hass.states.async_entity_ids("button")) == 2

    await _edit(
        hass,
        entry,
        "b_on",
        {"name": "Lumière", "signal": ON, "entity": "light", "off_button": "b_off"},
    )
    buttons = entry.options["buttons"]
    assert buttons["b_on"]["entity"] == "light"
    assert buttons["b_on"]["off_button"] == "b_off"
    assert buttons["b_off"]["off_of"] == "b_on"
    assert hass.states.async_entity_ids("button") == []
    assert reg.async_get_entity_id("button", DOMAIN, "rflink_button_b_on") is None
    light = reg.async_get_entity_id("light", DOMAIN, "rflink_remote_entity_b_on")
    assert light is not None
    device_id = reg.async_get(light).device_id
    assert device_id is not None
    # Linked to the gateway device (via_device_id on recent Home Assistant)
    from homeassistant.helpers import device_registry as dr

    dev_reg = dr.async_get(hass)
    gateway_id = entry.runtime_data.gateway_device_id
    assert dev_reg.async_get(device_id).via_device_id == gateway_id

    await hass.services.async_call(
        "light", "turn_on", {"entity_id": light}, blocking=True
    )
    assert hass.states.get(light).state == "on"
    assert any(ON.encode() in line for line in written)
    await hass.services.async_call(
        "light", "turn_off", {"entity_id": light}, blocking=True
    )
    assert hass.states.get(light).state == "off"
    assert any(OFF.encode() in line for line in written)

    # The real remote: on button pressed
    hub = entry.runtime_data.hub
    hub.handle_line("20;30;EV1527;ID=0ABCDE;SWITCH=1;CMD=ON;")
    await hass.async_block_till_done()
    assert hass.states.get(light).state == "on"

    # Back to a plain button: the off button is shown again
    await _edit(
        hass, entry, "b_on", {"name": "Lumière", "signal": ON, "entity": "button"}
    )
    assert "off_of" not in entry.options["buttons"]["b_off"]
    assert reg.async_get_entity_id("light", DOMAIN, "rflink_remote_entity_b_on") is None
    assert len(hass.states.async_entity_ids("button")) == 2


async def test_toggle_switch(hass, mock_serial_connection):
    entry = await _setup(hass, _options())
    written = mock_serial_connection["writer"].written
    await _edit(
        hass,
        entry,
        "b_on",
        {"name": "Ventilo", "signal": ON, "entity": "switch", "off_button": "same"},
    )
    reg = er.async_get(hass)
    switch = reg.async_get_entity_id("switch", DOMAIN, "rflink_remote_entity_b_on")
    assert hass.states.get(switch).attributes["mode"] == "toggle"
    # The other button stays a button
    assert len(hass.states.async_entity_ids("button")) == 1

    before = sum(ON.encode() in line for line in written)
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": switch}, blocking=True
    )
    sent = sum(ON.encode() in line for line in written)
    assert sent > before and hass.states.get(switch).state == "on"
    # Already on: nothing sent (it would turn it off)
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": switch}, blocking=True
    )
    assert sum(ON.encode() in line for line in written) == sent

    # A press of the real remote toggles, its repeats do not
    hub = entry.runtime_data.hub
    hub.handle_line("20;31;EV1527;ID=0ABCDE;SWITCH=1;CMD=ON;")
    hub.handle_line("20;32;EV1527;ID=0ABCDE;SWITCH=1;CMD=ON;")
    await hass.async_block_till_done()
    assert hass.states.get(switch).state == "off"

    # Removing the switch's button
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "remove"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"device_id": "[cmd] b_on"}
    )
    assert result["step_id"] == "delete_confirm"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"confirm": True}
    )
    await hass.async_block_till_done()
    assert (
        reg.async_get_entity_id("switch", DOMAIN, "rflink_remote_entity_b_on") is None
    )
