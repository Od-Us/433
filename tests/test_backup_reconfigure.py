"""Disconnection alert, reconfigure (change port) and configuration backup."""

import asyncio
from datetime import timedelta

from homeassistant.config_entries import SOURCE_RECONFIGURE
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.rflink_ui import DOMAIN

OPTIONS = {
    "switches": {"Kaku_41_1": "Lamp"},
    "sensors": {"Oregon_0A4C": {"name": "Garden", "aliases": ["Oregon_0B12"]}},
    "settings": {"repeats": 2, "alert_after": 1},
}


async def _setup(hass, port="COM1", options=None):
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=f"RF433Link ({port})",
        data={"port": port},
        options=options if options is not None else OPTIONS,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await asyncio.sleep(0.01)
    return entry


async def test_disconnection_alert(hass, mock_serial_connection):
    entry = await _setup(hass)
    hub = entry.runtime_data.hub
    issue_id = f"gateway_disconnected_{entry.entry_id}"
    registry = ir.async_get(hass)

    hub._set_connected(False)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=30))
    await hass.async_block_till_done()
    assert registry.async_get_issue(DOMAIN, issue_id) is None  # not yet

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=2))
    await hass.async_block_till_done()
    assert registry.async_get_issue(DOMAIN, issue_id) is not None

    hub._set_connected(True)
    await hass.async_block_till_done()
    assert registry.async_get_issue(DOMAIN, issue_id) is None


async def test_reconfigure_port(hass, mock_serial_connection):
    entry = await _setup(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
    )
    assert result["step_id"] == "reconfigure"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"port": "Enter manually", "manual_port": "COM9"},
    )
    assert result["type"] == "abort"
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert entry.data["port"] == "COM9"
    assert entry.title == "RF433Link (COM9)"
    assert entry.options["switches"] == {"Kaku_41_1": "Lamp"}


async def test_backup_export_then_import_on_other_gateway(
    hass, mock_serial_connection
):
    source = await _setup(hass)

    result = await hass.config_entries.options.async_init(source.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "backup"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "backup_export"}
    )
    assert result["step_id"] == "backup_export"
    key = next(k for k in result["data_schema"].schema if str(k) == "backup")
    text = key.description["suggested_value"]
    assert '"Kaku_41_1": "Lamp"' in text
    assert result["description_placeholders"]["path"].endswith(".json")

    # Restore on a second gateway that already has another device
    target = await _setup(
        hass, port="COM2", options={"switches": {"Kaku_42_1": "Fan"}}
    )
    result = await hass.config_entries.options.async_init(target.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "backup"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "backup_import"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"file": "", "text": "nope", "mode": "merge"}
    )
    assert result["errors"] == {"base": "backup_invalid"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"file": "", "text": text, "mode": "merge", "settings": False},
    )
    assert result["step_id"] == "backup_confirm"
    assert "Kaku_41_1" in result["description_placeholders"]["added"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"confirm": True}
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    assert target.options["switches"] == {"Kaku_42_1": "Fan", "Kaku_41_1": "Lamp"}
    assert target.options["sensors"]["Oregon_0A4C"]["aliases"] == ["Oregon_0B12"]
    assert target.options.get("settings", {}) == {}


async def test_backup_action(hass, mock_serial_connection):
    await _setup(hass)
    response = await hass.services.async_call(
        DOMAIN, "backup", {}, blocking=True, return_response=True
    )
    assert len(response["files"]) == 1
    assert response["files"][0].endswith(".json")
