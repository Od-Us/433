"""Choice of the transmitter (RFLink gateway or ESPHome) of a device / button."""

import asyncio

from homeassistant.core import ServiceCall
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.rflink_ui import DOMAIN

ACTION = "esphome.rf433_esp8266_send_raw"
SETTINGS = {"esphome_action": ACTION, "esp_repeats": 1}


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


def _esp(hass):
    calls: list[ServiceCall] = []

    async def _send_raw(call: ServiceCall) -> None:
        calls.append(call)

    hass.services.async_register("esphome", "rf433_esp8266_send_raw", _send_raw)
    return calls


async def test_manual_device_sent_by_esp(hass, mock_serial_connection):
    calls = _esp(hass)
    entry = await _setup(hass, {"settings": dict(SETTINGS)})
    written = mock_serial_connection["writer"].written

    # A protocol the ESP cannot re-build
    result = await _menu(hass, entry, "add_manual")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "device_type": "Switch",
            "device_id": "RTS_123456_1",
            "name": "Volet",
            "tx_via": "esphome",
        },
    )
    assert result["errors"] == {"tx_via": "esp_not_encodable"}

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "device_type": "Switch",
            "device_id": "EV1527_0ABCDE_1",
            "name": "Prise",
            "tx_via": "esphome",
        },
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    assert entry.options["switches"]["EV1527_0ABCDE_1"] == {
        "name": "Prise",
        "tx_via": "esphome",
    }

    reg = er.async_get(hass)
    entity_id = reg.async_get_entity_id(
        "switch", DOMAIN, "rflink_switch_EV1527_0ABCDE_1"
    )
    before = len(written)
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": entity_id}, blocking=True
    )
    assert len(calls) == 1
    values = [int(v) for v in calls[0].data["code"].split(",")]
    assert len(values) == 49 and values[0] > 0
    # Nothing sent to the RFLink gateway
    assert not any(b"EV1527" in line for line in written[before:])
    assert hass.states.get(entity_id).state == "on"

    # Edit: back to the RFLink gateway
    result = await _menu(hass, entry, "edit")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"device_id": "[Switch] EV1527_0ABCDE_1"}
    )
    assert result["step_id"] == "edit_device"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"name": "Prise", "aliases": [], "tx_via": "rflink"}
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    assert "tx_via" not in entry.options["switches"]["EV1527_0ABCDE_1"]


async def test_button_sent_by_esp_and_without_esp(hass, mock_serial_connection):
    calls = _esp(hass)
    entry = await _setup(
        hass,
        {"settings": dict(SETTINGS), "switches": {"Kaku_41_1": "Lamp"}},
    )
    result = await _menu(hass, entry, "add_manual")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "device_type": "Switch",
            "device_id": "10;EV1527;0ABCDE;2;ON;",
            "name": "Bouton 2",
            "attach": "dev|Kaku_41_1",
            "tx_via": "esphome",
        },
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    button = next(iter(entry.options["buttons"].values()))
    assert button["command"] == "10;EV1527;0ABCDE;2;ON;"
    assert button["tx_via"] == "esphome"
    entity_id = hass.states.async_entity_ids("button")[0]
    await hass.services.async_call(
        "button", "press", {"entity_id": entity_id}, blocking=True
    )
    assert len(calls) == 1


async def test_esp_choice_needs_a_transmitter(hass, mock_serial_connection):
    entry = await _setup(hass, {})
    result = await _menu(hass, entry, "add_manual")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "device_type": "Switch",
            "device_id": "EV1527_0ABCDE_1",
            "name": "Prise",
            "tx_via": "esphome",
        },
    )
    assert result["errors"] == {"tx_via": "esp_not_configured"}


async def test_rflink_protocol_sent_by_esp(hass, mock_serial_connection):
    """A protocol of the gateway (Kaku) re-built for the ESP."""
    calls = _esp(hass)
    entry = await _setup(
        hass,
        {
            "settings": dict(SETTINGS),
            "switches": {"Kaku_00004d_1": {"name": "Lampe", "tx_via": "esphome"}},
        },
    )
    written = mock_serial_connection["writer"].written
    before = len(written)
    reg = er.async_get(hass)
    entity_id = reg.async_get_entity_id("switch", DOMAIN, "rflink_switch_Kaku_00004d_1")
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": entity_id}, blocking=True
    )
    assert len(calls) == 1
    values = [int(v) for v in calls[0].data["code"].split(",")]
    # Whole gateway transmission (9 frames) per RFLink repeat
    assert values[:4] == [360, -1080, 360, -1080]
    assert len(values) >= 449
    assert not any(b"Kaku" in line for line in written[before:])
