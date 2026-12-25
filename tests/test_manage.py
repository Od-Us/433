"""Manage my devices: device page, buttons, change id, confirmed deletion."""

import asyncio

from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.rflink_ui import DOMAIN

ON = "10;EV1527;0ABCDE;1;ON;"
OFF = "10;EV1527;0ABCDE;2;ON;"


def _options():
    remote = {"device_id": "remote_b_on", "device_name": "Salon"}
    return {
        "switches": {"Kaku_41_1": {"name": "Lampe", "aliases": ["Kaku_42_1"]}},
        "buttons": {
            "b_on": {"name": "Allumer", "command": ON, "entity": "light",
                     "off_button": "b_off"} | remote,
            "b_off": {"name": "Éteindre", "command": OFF, "off_of": "b_on"} | remote,
            "b_lamp": {"name": "Extra", "command": "10;Kaku;41;2;ON;",
                       "device_id": "Kaku_41_1"},
        },
    }  # fmt: skip


async def _setup(hass, options):
    entry = MockConfigEntry(domain=DOMAIN, data={"port": "COM1"}, options=options)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await asyncio.sleep(0.01)
    return entry


async def _open(hass, entry, device):
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "manage"}
    )
    assert result["step_id"] == "manage"
    assert device in result["data_schema"].schema["device"].container
    return await hass.config_entries.options.async_configure(
        result["flow_id"], {"device": device}
    )


async def test_device_page_and_cancelled_deletion(hass, mock_serial_connection):
    entry = await _setup(hass, _options())
    result = await _open(hass, entry, "device|switches|Kaku_41_1")
    assert result["type"] == "menu" and result["step_id"] == "manage_device"
    summary = result["description_placeholders"]["summary"]
    assert "Kaku_42_1" in summary and "Extra" in summary
    assert "manage_buttons" in result["menu_options"]

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "manage_delete"}
    )
    assert result["step_id"] == "delete_confirm"
    details = result["description_placeholders"]["details"]
    assert "switch." in details  # its entity
    assert "Extra" in details  # its attached button
    assert "Kaku_42_1" in details  # its alias
    # Not confirmed: nothing removed, back to the page
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"confirm": False}
    )
    assert result["step_id"] == "manage_device"
    assert "Kaku_41_1" in entry.options["switches"]


async def test_confirmed_deletion_and_undo(hass, mock_serial_connection):
    entry = await _setup(hass, _options())
    result = await _open(hass, entry, "device|switches|Kaku_41_1")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "manage_delete"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"confirm": True}
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    assert "Kaku_41_1" not in entry.options["switches"]
    assert "b_lamp" not in entry.options["buttons"]  # attached button too
    assert "b_on" in entry.options["buttons"]

    # Undo the last deletion
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "backup"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "backup_undo"}
    )
    assert result["step_id"] == "backup_confirm"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"confirm": True}
    )
    await hass.async_block_till_done()
    assert "Kaku_41_1" in entry.options["switches"]
    assert "b_lamp" in entry.options["buttons"]


async def test_button_deletion_side_effects(hass, mock_serial_connection):
    entry = await _setup(hass, _options())
    reg = er.async_get(hass)
    result = await _open(hass, entry, "remote|remote_b_on")
    assert "Allumer" in result["description_placeholders"]["summary"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "manage_buttons"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"button": "b_off"}
    )
    assert result["step_id"] == "manage_button"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "manage_button_delete"}
    )
    assert result["step_id"] == "delete_confirm"
    details = result["description_placeholders"]["details"]
    assert "Allumer" in details  # the light becomes a toggle
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"confirm": True}
    )
    await hass.async_block_till_done()
    buttons = entry.options["buttons"]
    assert "b_off" not in buttons
    assert "off_button" not in buttons["b_on"]
    assert reg.async_get_entity_id("light", DOMAIN, "rflink_remote_entity_b_on")

    # Last button of the remote: the remote goes too, and the screen says so
    result = await _open(hass, entry, "remote|remote_b_on")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "manage_buttons"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"button": "b_on"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "manage_button_delete"}
    )
    assert "Salon" in result["description_placeholders"]["details"]


async def test_change_id_keeps_buttons(hass, mock_serial_connection):
    entry = await _setup(hass, _options())
    result = await _open(hass, entry, "device|switches|Kaku_41_1")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "manage_change_id"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"new_device_id": "Kaku_43_1"}
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    assert "Kaku_43_1" in entry.options["switches"]
    assert entry.options["buttons"]["b_lamp"]["device_id"] == "Kaku_43_1"


async def test_main_menu_and_add_menu(hass, mock_serial_connection):
    entry = await _setup(hass, _options())
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["menu_options"] == [
        "manage",
        "add",
        "monitor",
        "activity",
        "settings",
        "backup",
    ]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "add"}
    )
    assert result["type"] == "menu" and result["step_id"] == "add"
    assert "remote" in result["menu_options"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "add_unknown"}
    )
    assert result["step_id"] == "monitor"


async def test_add_buttons_from_device_page(hass, mock_serial_connection):
    entry = await _setup(hass, _options())
    hub = entry.runtime_data.hub
    result = await _open(hass, entry, "device|switches|Kaku_41_1")
    assert "manage_add_buttons" in result["menu_options"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "manage_add_buttons"}
    )
    assert result["step_id"] == "remote_listen"
    hub.handle_line("20;30;NewKaku;ID=00c3a01;SWITCH=2;CMD=OFF;")
    await hass.async_block_till_done()
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"action": "listen"}
    )
    assert result["step_id"] == "remote_button"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"name": "Off 2", "action": "save_finish"}
    )
    assert result["type"] == "create_entry"
    added = [b for b in entry.options["buttons"].values() if b["name"] == "Off 2"]
    assert added[0]["device_id"] == "Kaku_41_1"
    assert "device_name" not in added[0]


async def test_add_buttons_to_virtual_remote(hass, mock_serial_connection):
    entry = await _setup(hass, _options())
    hub = entry.runtime_data.hub
    result = await _open(hass, entry, "remote|remote_b_on")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "manage_add_buttons"}
    )
    hub.handle_line("20;31;NewKaku;ID=00c3a01;SWITCH=3;CMD=ON;")
    await hass.async_block_till_done()
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"action": "listen"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"name": "Trois", "action": "save_finish"}
    )
    assert result["type"] == "create_entry"
    added = [b for b in entry.options["buttons"].values() if b["name"] == "Trois"]
    assert added[0]["device_id"] == "remote_b_on"
    assert added[0]["device_name"] == "Salon"
