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


REMOTE = {
    "buttons": {
        "b1": {
            "name": "Lampe",
            "command": "10;Kaku;41;1;ON;",
            "device_id": "remote_b1",
            "device_name": "Salon",
        },
        "b2": {
            "name": "Tout éteindre",
            "command": "10;NewKaku;00c3a01;2;OFF;",
            "device_id": "remote_b1",
            "device_name": "Salon",
        },
        "b3": {
            "name": "Ventilateur",
            "transport": "esphome",
            "code": ",".join(["330", "-1080"] * 6),
            "device_id": "remote_b1",
            "device_name": "Salon",
        },
    }
}


def _event_entity(hass):
    from homeassistant.helpers import entity_registry as er

    return er.async_get(hass).async_get_entity_id(
        "event", DOMAIN, "rflink_buttons_event_remote_b1"
    )


async def test_learned_buttons_event(hass, mock_serial_connection):
    entry = await _setup(hass, REMOTE)
    hub = entry.runtime_data.hub
    entity_id = _event_entity(hass)
    assert entity_id is not None
    state = hass.states.get(entity_id)
    # ESPHome codes cannot be recognised on reception
    assert sorted(state.attributes["event_types"]) == ["Lampe", "Tout éteindre"]

    hub.handle_line("20;30;Kaku;ID=41;SWITCH=1;CMD=ON;")
    await hass.async_block_till_done()
    state = hass.states.get(entity_id)
    assert state.attributes["event_type"] == "Lampe"
    first = state.state

    # Repeated report of the same press: ignored
    hub.handle_line("20;31;Kaku;ID=41;SWITCH=1;CMD=ON;")
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == first

    # Another button (case of the id does not matter)
    hub.handle_line("20;32;NewKaku;ID=00C3A01;SWITCH=2;CMD=OFF;")
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).attributes["event_type"] == "Tout éteindre"

    # A command that is not a learned button
    hub.handle_line("20;33;Kaku;ID=41;SWITCH=1;CMD=OFF;")
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).attributes["event_type"] == "Tout éteindre"


async def test_edit_and_remove_buttons(hass, mock_serial_connection):
    entry = await _setup(hass, REMOTE)

    # Edit the command of an RFLink button
    result = await _menu(hass, entry, "edit")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"device_id": "[cmd] b1"}
    )
    assert result["step_id"] == "edit_button"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "name": "Lampe",
            "signal": "pas une commande",
            "device": "remote|remote_b1|Salon",
        },
    )
    assert result["errors"] == {"signal": "invalid_command"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "name": "Lampe éteinte",
            "signal": "10;Kaku;41;1;OFF;",
            "device": "remote|remote_b1|Salon",
        },
    )
    assert result["type"] == "create_entry"
    assert entry.options["buttons"]["b1"]["command"] == "10;Kaku;41;1;OFF;"
    assert entry.options["buttons"]["b1"]["name"] == "Lampe éteinte"
    await hass.async_block_till_done()
    state = hass.states.get(_event_entity(hass))
    assert "Lampe éteinte" in state.attributes["event_types"]

    # Edit the code of an ESPHome button: checked
    result = await _menu(hass, entry, "edit")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"device_id": "[cmd] b3"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "name": "Ventilateur",
            "signal": "330,330",
            "device": "remote|remote_b1|Salon",
        },
    )
    assert result["errors"] == {"signal": "invalid_code"}

    # Remove one button
    result = await _menu(hass, entry, "remove")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"device_id": "[cmd] b2"}
    )
    assert result["step_id"] == "delete_confirm"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"confirm": True}
    )
    assert result["type"] == "create_entry"
    assert set(entry.options["buttons"]) == {"b1", "b3"}

    # Remove the whole virtual remote: buttons and event entity go away
    result = await _menu(hass, entry, "remove")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"device_id": "[remote] remote_b1"}
    )
    assert result["step_id"] == "delete_confirm"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"confirm": True}
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    assert entry.options["buttons"] == {}
    assert _event_entity(hass) is None
    assert hass.states.async_entity_ids("button") == []


async def test_repetitions_per_remote_and_device(hass, mock_serial_connection):
    calls: list[ServiceCall] = []

    async def _send_raw(call: ServiceCall) -> None:
        calls.append(call)

    hass.services.async_register("esphome", "rf433_esp8266_send_raw", _send_raw)
    options = {
        **REMOTE,
        "switches": {"Kaku_50_1": "Lamp"},
        "settings": {"esphome_action": ACTION, "repeats": 1, "esp_repeats": 6},
    }
    entry = await _setup(hass, options)
    written = mock_serial_connection["writer"].written

    # Virtual remote: 3 RFLink sends, 2 ESPHome frames
    result = await _menu(hass, entry, "edit")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"device_id": "[remote] remote_b1"}
    )
    assert result["step_id"] == "edit_remote"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"name": "Séjour", "tx_repeats": 3, "tx_esp_repeats": 2},
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    buttons = entry.options["buttons"]
    assert {b["device_name"] for b in buttons.values()} == {"Séjour"}
    assert all(b["tx_repeats"] == 3 for b in buttons.values())

    from homeassistant.helpers import entity_registry as er

    reg = er.async_get(hass)
    lamp = reg.async_get_entity_id("button", DOMAIN, "rflink_button_b1")
    fan = reg.async_get_entity_id("button", DOMAIN, "rflink_button_b3")
    written.clear()
    await hass.services.async_call(
        "button", "press", {"entity_id": lamp}, blocking=True
    )
    assert written.count(b"10;Kaku;41;1;ON;\n") == 3
    await hass.services.async_call("button", "press", {"entity_id": fan}, blocking=True)
    code = calls[-1].data["code"].split(",")
    assert len(code) == 2 * 11 + 1  # 2 frames (final space dropped) + pause

    # A learned button joins the remote with the same repetitions
    hub = entry.runtime_data.hub
    result = await _menu(hass, entry, "remote")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"device": "remote|remote_b1|Séjour"}
    )
    hub.handle_line("20;40;Kaku;ID=41;SWITCH=2;CMD=ON;")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"action": "listen"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"name": "Lampe 2", "action": "save_finish"}
    )
    new = [b for b in entry.options["buttons"].values() if b["name"] == "Lampe 2"]
    assert new[0]["tx_repeats"] == 3 and new[0]["tx_esp_repeats"] == 2

    # Configured device: its own value, used by its entities
    result = await _menu(hass, entry, "edit")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"device_id": "[Switch] Kaku_50_1"}
    )
    assert result["step_id"] == "edit_device"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"name": "Lamp", "aliases": [], "tx_repeats": 4}
    )
    assert entry.options["switches"]["Kaku_50_1"]["tx_repeats"] == 4
    await hass.async_block_till_done()
    switch = reg.async_get_entity_id("switch", DOMAIN, "rflink_switch_Kaku_50_1")
    written.clear()
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": switch}, blocking=True
    )
    assert written.count(b"10;Kaku;50;1;ON;\n") == 4
