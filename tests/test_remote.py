"""Remote learning mode and buttons added to existing devices."""

import asyncio
from pathlib import Path

from homeassistant.core import ServiceCall
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.rflink_ui import DOMAIN

ACTION = "esphome.rf433_esp8266_send_raw"
FAN = (Path(__file__).parent / "fan_light_toggle.txt").read_text().strip()


async def _setup(hass, options):
    entry = MockConfigEntry(domain=DOMAIN, data={"port": "COM1"}, options=options)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await asyncio.sleep(0.01)
    return entry


async def _menu(hass, entry, step):
    result = await hass.config_entries.options.async_init(entry.entry_id)
    return await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": step}
    )


async def test_learn_mixed_remote(hass, mock_serial_connection):
    calls: list[ServiceCall] = []

    async def _send_raw(call: ServiceCall) -> None:
        calls.append(call)

    hass.services.async_register("esphome", "rf433_esp8266_send_raw", _send_raw)
    entry = await _setup(hass, {"settings": {"esphome_action": ACTION}})
    hub = entry.runtime_data.hub
    written = mock_serial_connection["writer"].written

    result = await _menu(hass, entry, "remote")
    assert result["step_id"] == "remote"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"device": "new"}
    )
    assert result["errors"] == {"device_name": "missing_name"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"device": "new", "device_name": "Salon"}
    )
    assert result["step_id"] == "remote_listen"
    # Raw pulses enabled for the learning session
    assert b"10;RFUDEBUG=ON;\n" in written

    # Nothing pressed yet
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"action": "listen"}
    )
    assert result["errors"] == {"base": "nothing_received"}

    # 1st button: a command decoded by RFLink
    hub.handle_line("20;10;Kaku;ID=41;SWITCH=1;CMD=ON;")
    hub.handle_line("20;11;Kaku;ID=41;SWITCH=1;CMD=ON;")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"action": "listen"}
    )
    assert result["step_id"] == "remote_button"
    assert "10;Kaku;41;1;ON;" in result["description_placeholders"]["via"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"name": "Lampe", "action": "save_next"}
    )
    assert result["step_id"] == "remote_listen"
    # Saved at once
    buttons = entry.options["buttons"]
    assert [b["name"] for b in buttons.values()] == ["Lampe"]
    device_id = next(iter(buttons.values()))["device_id"]

    # 2nd button: undecoded by RFLink, decoded here, emitted by ESPHome
    hub.handle_line(FAN)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"action": "listen"}
    )
    assert result["step_id"] == "remote_button"
    assert "09ADB" in result["description_placeholders"]["signal"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"name": "Ventilateur lumière", "action": "test"}
    )
    assert result["step_id"] == "remote_button" and len(calls) == 1
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"name": "Ventilateur lumière", "action": "save_finish"}
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    assert b"10;RFUDEBUG=OFF;\n" in written

    buttons = list(entry.options["buttons"].values())
    assert {b["device_id"] for b in buttons} == {device_id}
    assert buttons[0]["command"] == "10;Kaku;41;1;ON;"
    assert buttons[1]["transport"] == "esphome" and buttons[1]["code"]
    assert {b["device_name"] for b in buttons} == {"Salon"}
    assert len(hass.states.async_entity_ids("button")) == 2


async def test_remote_without_esp_explains(hass, mock_serial_connection):
    entry = await _setup(hass, {})
    hub = entry.runtime_data.hub
    result = await _menu(hass, entry, "remote")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"device": "new", "device_name": "Salon"}
    )
    # No ESPHome transmitter: no raw pulses requested
    assert b"10;RFUDEBUG=ON;\n" not in mock_serial_connection["writer"].written
    hub.handle_line(FAN)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"action": "listen"}
    )
    assert result["errors"] == {"base": "esp_needed"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"action": "finish"}
    )
    assert result["type"] == "create_entry"


async def test_detected_signal_as_button_of_existing_device(
    hass, mock_serial_connection
):
    entry = await _setup(hass, {"switches": {"Kaku_41_1": "Lamp"}})
    hub = entry.runtime_data.hub
    hub.handle_line("20;20;NewKaku;ID=00c3a01;SWITCH=2;CMD=OFF;")
    hub.handle_line("20;21;Oregon TempHygro;ID=0A4C;TEMP=00ba;HUM=40;")
    await hass.async_block_till_done()

    result = await _menu(hass, entry, "add_learned")
    # A measurement cannot become a button
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"device_id": "Oregon TempHygro_0A4C", "name": "T", "attach": "dev|Kaku_41_1"},
    )
    assert result["errors"] == {"attach": "not_a_command"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "device_id": "NewKaku_00c3a01_2",
            "name": "Tout éteindre",
            "attach": "dev|Kaku_41_1",
        },
    )
    assert result["type"] == "create_entry"
    (button,) = entry.options["buttons"].values()
    assert button == {
        "name": "Tout éteindre",
        "command": "10;NewKaku;00c3a01;2;OFF;",
        "device_id": "Kaku_41_1",
    }
    # Not added as a device of its own
    assert "NewKaku_00c3a01_2" not in entry.options.get("switches", {})


async def test_manual_button_of_existing_device(hass, mock_serial_connection):
    entry = await _setup(hass, {"switches": {"Kaku_41_1": "Lamp"}})
    result = await _menu(hass, entry, "add_manual")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "device_type": "Switch",
            "device_id": "bad id",
            "name": "X",
            "attach": "dev|Kaku_41_1",
        },
    )
    assert result["errors"] == {"device_id": "invalid_command"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "device_type": "Switch",
            "device_id": "Unitec_1a4a_4",
            "name": "Prise",
            "attach": "dev|Kaku_41_1",
            "command": "OFF",
        },
    )
    assert result["type"] == "create_entry"
    (button,) = entry.options["buttons"].values()
    assert button["command"] == "10;Unitec;1a4a;4;OFF;"
    assert button["device_id"] == "Kaku_41_1"
