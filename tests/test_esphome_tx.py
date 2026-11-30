"""Re-emission of undecoded signals through an ESPHome transmitter."""

import asyncio
from pathlib import Path

from homeassistant.core import ServiceCall
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.rflink_ui import DOMAIN

ACTION = "esphome.rf433_esp8266_send_raw"
FAN = (Path(__file__).parent / "fan_light_toggle.txt").read_text().strip()


async def test_decode_and_emit_with_esphome(hass, mock_serial_connection):
    calls: list[ServiceCall] = []

    async def _send_raw(call: ServiceCall) -> None:
        calls.append(call)

    hass.services.async_register("esphome", "rf433_esp8266_send_raw", _send_raw)

    entry = MockConfigEntry(domain=DOMAIN, data={"port": "COM1"}, options={})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await asyncio.sleep(0.01)

    # Gateway settings: ESPHome action
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "settings"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"repeats": 1, "esphome_action": "esphome.nope"}
    )
    assert result["errors"] == {"esphome_action": "esphome_action_unknown"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"repeats": 1, "esphome_action": ACTION, "esp_repeats": 3, "esp_gap": 6750},
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()

    hub = entry.runtime_data.hub
    hub.handle_line(FAN)
    seq = str(next(e["seq"] for e in hub.history if e["raw"] == FAN))

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "monitor"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"level": "raw", "raw_mode": "off"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"level": "raw", "raw_mode": "off", "line": seq}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"action": "decode"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"action": "esp_decoded"}
    )
    assert result["step_id"] == "esp_button"

    # Test: sends once, stays on the form
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "name": "Lumière",
            "device": "new",
            "device_name": "Ventilateur",
            "test": True,
        },
    )
    assert result["step_id"] == "esp_button"
    assert len(calls) == 1
    code = calls[0].data["code"]
    values = [int(v) for v in code.split(",")]
    # 3 frames of 59 durations, separated by the configured pause
    assert len(values) == 3 * 59 + 2
    assert values[59] == -6750 and values[119] == -6750
    assert values[:59] == values[60:119] == values[120:]
    # Starts with "0" bits: short mark (~320-450 us) then long space (~1070 us)
    assert 300 <= values[0] <= 460 and -1300 <= values[1] <= -1000
    assert all((v > 0) == (i % 2 == 0) for i, v in enumerate(values))

    # Create the button, then press it
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "name": "Lumière",
            "device": "new",
            "device_name": "Ventilateur",
            "test": False,
        },
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    await hass.services.async_call(
        "button", "press", {"entity_id": "button.ventilateur_lumiere"}, blocking=True
    )
    assert len(calls) == 2 and calls[1].data["code"] == code
