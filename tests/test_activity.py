"""Radio activity sensors of the gateway device."""

import asyncio

from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.rflink_ui import DOMAIN


async def test_activity_sensors(hass, mock_serial_connection):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"port": "COM1"},
        options={"switches": {"Kaku_41_1": "Lamp"}},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await asyncio.sleep(0.01)
    hub = entry.runtime_data.hub
    reg = er.async_get(hass)

    def entity(key):
        return reg.async_get_entity_id(
            "sensor", DOMAIN, f"rflink_{key}_{entry.entry_id}"
        )

    for key in ("rf_activity", "rf_known", "rf_other", "rf_collision", "rf_saturation"):
        assert entity(key) is not None
    assert hass.states.get(entity("rf_saturation")).state == "low"

    hub.handle_line("20;10;Kaku;ID=41;SWITCH=1;CMD=ON;")  # my device
    hub.handle_line("20;11;Kaku;ID=99;SWITCH=1;CMD=ON;")  # a neighbour
    hub.handle_line("20;12;Oregon TempHygro;ID=0A4C;TEMP=00ba;HUM=40;")
    hub.handle_line("20;13;DEBUG;Pulses=4;Pulses(uSec)=300,900,300,9000;")
    summary = hub.activity.summary()
    assert summary["decoded"] > 0 and summary["raw"] > 0
    # 3 decoded, 1 known: rates scaled to the elapsed minute (x 60)
    assert summary["known"] * 3 == summary["decoded"]

    # The sensors refresh every minute
    from datetime import timedelta

    from homeassistant.util import dt as dt_util
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()
    state = hass.states.get(entity("rf_activity"))
    assert int(state.state) == summary["total"]
    assert state.attributes["undecoded"] == summary["raw"]
    assert int(hass.states.get(entity("rf_known")).state) == summary["known"]
    assert int(hass.states.get(entity("rf_other")).state) == summary["other"]

    # Unknown emitters: the neighbour switch and the Oregon sensor, not mine.
    for _ in range(5):
        hub.handle_line("20;14;Oregon TempHygro;ID=0A4C;TEMP=00ba;HUM=40;")
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=122))
    await hass.async_block_till_done()
    state = hass.states.get(entity("rf_unknown_emitters"))
    assert int(state.state) == 2
    top = state.attributes["top"]
    assert top[0]["id"].startswith("Oregon") and top[0]["count"] == 6
    assert all(not row["id"].startswith("Kaku_41") for row in top)
    talker = hass.states.get(entity("rf_top_talker"))
    assert talker.state == top[0]["id"]
    assert talker.attributes["level"] in ("low", "moderate", "high", "excessive")

    # Options flow view
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "activity"}
    )
    assert result["step_id"] == "activity"
    assert "Oregon" in result["description_placeholders"]["talkers"]
    assert result["description_placeholders"]["count"] == "2"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"close": False}
    )
    assert result["step_id"] == "activity"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"close": True}
    )
    assert result["type"] == "menu"
