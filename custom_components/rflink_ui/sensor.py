"""Sensor platform for RFLink UI.

Entities are created on demand: a configured sensor device gets one entity per
measurement it actually transmits (temperature, humidity, wind, rain, ...).
Entities created by previous releases are restored at startup.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import (
    DEGREE,
    LIGHT_LUX,
    PERCENTAGE,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UV_INDEX,
    UnitOfPower,
    UnitOfPrecipitationDepth,
    UnitOfPressure,
    UnitOfSpeed,
    UnitOfTemperature,
    UnitOfVolumetricFlux,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.restore_state import async_get as async_get_restore_data
from homeassistant.util import dt as dt_util

from . import RFLinkConfigEntry
from .activity import saturation_level
from .const import (
    DEVICE_OPTION_KEYS,
    DOMAIN,
    OPT_BUTTONS,
    OPT_SENSORS,
    SENSOR_UNIQUE_ID_PREFIX,
    TRANSPORT_ESPHOME,
    device_config_name,
    signal_update,
)
from .devices import device_aliases
from .entity import DeviceHandle, RFLinkEntity, async_setup_dynamic_platform
from .protocol import FORECAST, HUMIDITY_STATUS, SENSOR_FIELDS, decode_sensor_values

_LOGGER = logging.getLogger(__name__)

# Present in recent Home Assistant releases only.
_WIND_DIRECTION_CLASS = getattr(SensorDeviceClass, "WIND_DIRECTION", None)
_ANGLE_STATE_CLASS = getattr(SensorStateClass, "MEASUREMENT_ANGLE", None)

# Sensors created unconditionally by releases <= 1.2.x.
LEGACY_KEYS = ("temperature", "humidity", "battery", "total_rain")


@dataclass(frozen=True)
class SensorSpec:
    device_class: SensorDeviceClass | None = None
    state_class: SensorStateClass | None = SensorStateClass.MEASUREMENT
    unit: str | None = None
    icon: str | None = None
    options: tuple[str, ...] | None = None


SENSOR_SPECS: dict[str, SensorSpec] = {
    "temperature": SensorSpec(
        SensorDeviceClass.TEMPERATURE, unit=UnitOfTemperature.CELSIUS
    ),
    "humidity": SensorSpec(SensorDeviceClass.HUMIDITY, unit=PERCENTAGE),
    "humidity_status": SensorSpec(
        SensorDeviceClass.ENUM, None, options=tuple(HUMIDITY_STATUS.values())
    ),
    "pressure": SensorSpec(
        SensorDeviceClass.ATMOSPHERIC_PRESSURE, unit=UnitOfPressure.HPA
    ),
    "forecast": SensorSpec(
        SensorDeviceClass.ENUM, None, options=tuple(FORECAST.values())
    ),
    "uv": SensorSpec(unit=UV_INDEX, icon="mdi:weather-sunny-alert"),
    "illuminance": SensorSpec(SensorDeviceClass.ILLUMINANCE, unit=LIGHT_LUX),
    "total_rain": SensorSpec(
        SensorDeviceClass.PRECIPITATION,
        SensorStateClass.TOTAL_INCREASING,
        UnitOfPrecipitationDepth.MILLIMETERS,
    ),
    "rain_rate": SensorSpec(
        SensorDeviceClass.PRECIPITATION_INTENSITY,
        unit=UnitOfVolumetricFlux.MILLIMETERS_PER_HOUR,
    ),
    "wind_speed": SensorSpec(
        SensorDeviceClass.WIND_SPEED, unit=UnitOfSpeed.KILOMETERS_PER_HOUR
    ),
    "wind_average": SensorSpec(
        SensorDeviceClass.WIND_SPEED, unit=UnitOfSpeed.KILOMETERS_PER_HOUR
    ),
    "wind_gust": SensorSpec(
        SensorDeviceClass.WIND_SPEED, unit=UnitOfSpeed.KILOMETERS_PER_HOUR
    ),
    "wind_direction": SensorSpec(
        _WIND_DIRECTION_CLASS, _ANGLE_STATE_CLASS, DEGREE, icon="mdi:compass-outline"
    ),
    "wind_chill": SensorSpec(
        SensorDeviceClass.TEMPERATURE, unit=UnitOfTemperature.CELSIUS
    ),
    "wind_temperature": SensorSpec(
        SensorDeviceClass.TEMPERATURE, unit=UnitOfTemperature.CELSIUS
    ),
    "power": SensorSpec(SensorDeviceClass.POWER, unit=UnitOfPower.WATT),
    "battery": SensorSpec(state_class=None, icon="mdi:battery"),
}
assert set(SENSOR_SPECS) == {f.key for f in SENSOR_FIELDS}


def sensor_unique_id(key: str, device_id: str) -> str:
    return f"{SENSOR_UNIQUE_ID_PREFIX}{key}_{device_id}"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: RFLinkConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the RFLink sensor platform."""
    ent_reg = er.async_get(hass)
    try:
        last_states = async_get_restore_data(hass).last_states
    except Exception:  # noqa: BLE001 - restore data not available
        last_states = {}
    # Legacy placeholder cleanup is based on the states saved at startup, so it
    # is only applied while the platform is being set up.
    setup = {"initial": True}

    def existing_keys(device_id: str) -> list[str]:
        """Keys of entities already registered for this device."""
        keys = []
        for key in SENSOR_SPECS:
            entity_id = ent_reg.async_get_entity_id(
                "sensor", DOMAIN, sensor_unique_id(key, device_id)
            )
            if entity_id is None:
                continue
            stored = last_states.get(entity_id)
            if (
                setup["initial"]
                and key in LEGACY_KEYS
                and (
                    stored is None
                    or stored.state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE)
                )
            ):
                # Placeholder created by an old release for a value this device
                # never sent: drop it. It is re-created if the value shows up.
                ent_reg.async_remove(entity_id)
                continue
            keys.append(key)
        return keys

    def factory(device_id: str, config: Any) -> DeviceHandle:
        manager = SensorDeviceManager(
            hass,
            entry,
            device_id,
            device_config_name(config, device_id),
            async_add_entities,
            device_aliases(config),
        )
        handle = DeviceHandle(manager.entities_list, apply=manager.apply_config)
        for key in existing_keys(device_id):
            manager.create(key)
        manager.start()
        handle.unsubs.append(manager.stop)
        return handle

    await async_setup_dynamic_platform(
        hass, entry, async_add_entities, OPT_SENSORS, factory
    )
    setup["initial"] = False
    await _setup_activity_sensors(hass, entry, async_add_entities)


# --------------------------------------------------------- radio activity

ACTIVITY_UNIT = "/h"
# key, summary field, unit, icon
ACTIVITY_SENSORS: tuple[tuple[str, str, str | None, str], ...] = (
    ("rf_activity", "total", ACTIVITY_UNIT, "mdi:radio-tower"),
    ("rf_decoded", "decoded", ACTIVITY_UNIT, "mdi:text-recognition"),
    ("rf_known", "known", ACTIVITY_UNIT, "mdi:home-import-outline"),
    ("rf_other", "other", ACTIVITY_UNIT, "mdi:home-export-outline"),
    ("rf_peak", "peak_per_minute", "/min", "mdi:chart-bell-curve"),
    ("rf_collision", "collision", PERCENTAGE, "mdi:car-brake-alert"),
    ("rf_saturation", "saturation", None, "mdi:signal-cellular-3"),
    ("rf_unknown_emitters", "unknown_emitters", None, "mdi:account-question"),
    ("rf_top_talker", "top_talker", None, "mdi:bullhorn"),
)
TOP_TALKERS = 10
ACTIVITY_INTERVAL = timedelta(seconds=60)


async def _setup_activity_sensors(
    hass: HomeAssistant,
    entry: RFLinkConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Radio activity sensors of the gateway and of each configured device,
    refreshed every minute."""
    entities = [
        RFActivitySensor(entry, key, field, unit, icon)
        for key, field, unit, icon in ACTIVITY_SENSORS
    ]
    async_add_entities(entities)
    per_device: dict[str, DeviceActivitySensor] = {}
    ent_reg = er.async_get(hass)
    prefix = f"{DEVICE_ACTIVITY_PREFIX}{entry.entry_id}_"

    async def _sync() -> None:
        wanted = activity_devices(entry.options)
        for device_id in list(per_device):
            if device_id not in wanted:
                entity = per_device.pop(device_id)
                if entity.hass is not None:
                    await entity.async_remove(force_remove=True)
        for reg in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
            unique_id = reg.unique_id or ""
            if unique_id.startswith(prefix) and unique_id[len(prefix) :] not in wanted:
                ent_reg.async_remove(reg.entity_id)
        new = [
            DeviceActivitySensor(entry, device_id, item)
            for device_id, item in wanted.items()
            if device_id not in per_device
        ]
        for entity in new:
            per_device[entity.device_id] = entity
        if new:
            async_add_entities(new)

    await _sync()
    entry.runtime_data.platform_syncs.append(_sync)

    @callback
    def _refresh(_now: Any = None) -> None:
        summary = activity_summary(entry)
        for entity in entities:
            if entity.hass is not None:
                entity.update_from(summary)
        for device_entity in per_device.values():
            if device_entity.hass is not None:
                device_entity.refresh()

    entry.async_on_unload(async_track_time_interval(hass, _refresh, ACTIVITY_INTERVAL))


DEVICE_ACTIVITY_PREFIX = "rflink_device_activity_"


def activity_devices(options: Any) -> dict[str, dict[str, Any]]:
    """Devices whose received frames are counted: configured devices and
    the virtual remotes holding RFLink command buttons."""
    out: dict[str, dict[str, Any]] = {}
    for key in DEVICE_OPTION_KEYS:
        for device_id, config in options.get(key, {}).items():
            out[device_id] = {
                "name": device_config_name(config, device_id),
                "virtual": False,
            }
    for button_id, cfg in options.get(OPT_BUTTONS, {}).items():
        if (
            not isinstance(cfg, dict)
            or cfg.get("transport") == TRANSPORT_ESPHOME
            or not cfg.get("command")
        ):
            continue
        device_id = str(cfg.get("device_id") or f"remote_{button_id}")
        item = out.setdefault(device_id, {"name": None, "virtual": True})
        if cfg.get("device_name"):
            item["name"] = cfg["device_name"]
    return out


class DeviceActivitySensor(SensorEntity):
    """Frames received per hour from one of our devices (sliding hour)."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "device_activity"
    _attr_icon = "mdi:radio-tower"
    _attr_native_unit_of_measurement = ACTIVITY_UNIT
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self, entry: RFLinkConfigEntry, device_id: str, item: dict[str, Any]
    ) -> None:
        self._entry = entry
        self.device_id = device_id
        self._attr_unique_id = f"{DEVICE_ACTIVITY_PREFIX}{entry.entry_id}_{device_id}"
        if item.get("name"):
            info = DeviceInfo(
                identifiers={(DOMAIN, device_id)},
                name=item["name"],
                manufacturer="RFLink",
                via_device=(DOMAIN, entry.entry_id),
            )
            if item.get("virtual"):
                info["model"] = "Virtual remote"
            self._attr_device_info = info
        else:
            self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, device_id)})

    async def async_added_to_hass(self) -> None:
        self.refresh()

    @callback
    def refresh(self) -> None:
        stats = self._entry.runtime_data.hub.activity.device_stats(self.device_id)
        self._attr_native_value = stats["per_hour"]
        last = stats["last_seen"]
        self._attr_extra_state_attributes = {
            "count": stats["count"],
            "level": stats["level"],
            "share": stats["share"],
            "last_seen": (
                dt_util.utc_from_timestamp(float(last)).isoformat(timespec="seconds")
                if last
                else None
            ),
            "window_minutes": stats["window_minutes"],
        }
        self.async_write_ha_state()


def activity_summary(entry: RFLinkConfigEntry) -> dict[str, Any]:
    hub = entry.runtime_data.hub
    summary: dict[str, Any] = hub.activity.summary()
    summary["saturation"] = saturation_level(summary)
    summary["debug"] = hub.debug_mode is not None
    count, talkers = hub.activity.talkers(limit=TOP_TALKERS)
    summary["unknown_emitters"] = count
    summary["talkers"] = [
        {
            key: (
                dt_util.utc_from_timestamp(value).isoformat(timespec="seconds")
                if key in ("last_seen", "first_seen")
                else value
            )
            for key, value in row.items()
            if value is not None
        }
        for row in talkers
    ]
    summary["top_talker"] = talkers[0]["id"] if talkers else None
    return summary


class RFActivitySensor(SensorEntity):
    """Radio activity seen by the gateway (sliding hour)."""

    # The emitter list changes every minute: not worth keeping in history.
    _unrecorded_attributes = frozenset({"top"})
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self,
        entry: RFLinkConfigEntry,
        key: str,
        field: str,
        unit: str | None,
        icon: str,
    ) -> None:
        self._entry = entry
        self._field = field
        self._attr_translation_key = key
        self._attr_unique_id = f"rflink_{key}_{entry.entry_id}"
        self._attr_icon = icon
        self._attr_native_unit_of_measurement = unit
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)})
        if field == "saturation":
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = ["low", "moderate", "high", "saturated"]
        elif field == "top_talker":
            pass  # text: id of the emitter
        else:
            self._attr_state_class = SensorStateClass.MEASUREMENT
            if field == "collision":
                self._attr_suggested_display_precision = 1

    async def async_added_to_hass(self) -> None:
        self.update_from(activity_summary(self._entry))

    @callback
    def update_from(self, summary: dict[str, Any]) -> None:
        self._attr_native_value = summary[self._field]
        attributes: dict[str, Any] = {"window_minutes": summary["window_minutes"]}
        if self._field == "total":
            attributes |= {
                "decoded": summary["decoded"],
                "undecoded": summary["raw"],
                # Undecoded signals are only reported in raw pulse mode.
                "undecoded_counted": summary["debug"],
            }
        if self._field in ("collision", "saturation"):
            attributes |= {
                "channel_occupancy": summary["occupancy"],
                "busiest_minute_collision": summary["peak_collision"],
                "signal_duration_ms": summary["airtime_ms"],
                "signal_duration_measured": summary["airtime_measured"],
            }
        if self._field == "unknown_emitters":
            attributes["top"] = summary["talkers"]
        if self._field == "top_talker" and summary["talkers"]:
            top = dict(summary["talkers"][0])
            top.pop("id", None)
            attributes |= top
        self._attr_extra_state_attributes = attributes
        self.async_write_ha_state()


class SensorDeviceManager:
    """Routes packets of one sensor device and creates entities on demand."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: RFLinkConfigEntry,
        device_id: str,
        name: str,
        async_add_entities: AddEntitiesCallback,
        aliases: list[str] | None = None,
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.device_id = device_id
        self.name = name
        self.protocol = device_id.rsplit("_", 1)[0]
        self.async_add_entities = async_add_entities
        self.entities: dict[str, RFLinkSensor] = {}
        # Shared with the DeviceHandle so that entities created later are
        # removed together with the device.
        self.entities_list: list[RFLinkSensor] = []
        self.aliases: list[str] = list(aliases or [])
        self._unsubs: list[Any] = []

    def create(
        self, key: str, value: Any = None, attrs: dict | None = None
    ) -> RFLinkSensor:
        entity = RFLinkSensor(self.entry, self.device_id, self.name, self.protocol, key)
        if value is not None:
            entity.set_value(value, attrs or {})
        self.entities[key] = entity
        self.entities_list.append(entity)
        return entity

    @callback
    def start(self) -> None:
        """Listen to the packets of the primary id and of every alias."""
        self.stop()
        for device_id in dict.fromkeys([self.device_id, *self.aliases]):
            self._unsubs.append(
                async_dispatcher_connect(
                    self.hass,
                    signal_update(self.entry.entry_id, device_id),
                    self._handle,
                )
            )

    @callback
    def stop(self) -> None:
        while self._unsubs:
            self._unsubs.pop()()

    @callback
    def apply_config(self, device_id: str, config: Any) -> bool:
        """Change the id / additional ids without re-creating the entities."""
        if device_id != self.device_id:
            for entity in self.entities_list:
                entity.move_to(device_id)
            self.device_id = device_id
        self.aliases = device_aliases(config)
        self.start()
        return True

    @callback
    def _handle(self, data: dict[str, str]) -> None:
        values, extra = decode_sensor_values(data)
        _LOGGER.debug("Sensor %s received %s", self.device_id, values)
        attrs = dict(extra)
        if "ID" in data:
            # Which RF id sent the last values (useful with additional ids).
            attrs["rflink_id"] = data["ID"]
        if "battery" in values:
            attrs["battery"] = values["battery"]
        new: list[RFLinkSensor] = []
        for key, value in values.items():
            if key not in SENSOR_SPECS:
                continue
            if (entity := self.entities.get(key)) is None:
                new.append(self.create(key, value, attrs))
            else:
                entity.async_update_value(value, attrs)
        if new:
            _LOGGER.info(
                "RFLink sensor %s: adding %s",
                self.device_id,
                ", ".join(e.key for e in new),
            )
            self.async_add_entities(new)


class RFLinkSensor(RFLinkEntity, RestoreSensor):
    """One measurement of an RFLink sensor device."""

    _attr_force_update = True
    _subscribe_updates = False

    def __init__(
        self,
        entry: RFLinkConfigEntry,
        device_id: str,
        name: str,
        protocol: str,
        key: str,
    ) -> None:
        super().__init__(entry, device_id, name, protocol)
        self.key = key
        spec = SENSOR_SPECS[key]
        self._attr_translation_key = key
        self._attr_unique_id = sensor_unique_id(key, device_id)
        self._attr_device_class = spec.device_class
        self._attr_state_class = spec.state_class
        self._attr_native_unit_of_measurement = spec.unit
        if spec.icon:
            self._attr_icon = spec.icon
        if spec.options:
            self._attr_options = list(spec.options)
        self._attr_native_value = None
        self._attr_extra_state_attributes = {}
        self._has_value = False

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self._has_value:
            return
        if (data := await self.async_get_last_sensor_data()) is not None:
            self._attr_native_value = data.native_value
        if (state := await self.async_get_last_state()) is not None:
            self._attr_extra_state_attributes = {
                k: v
                for k, v in state.attributes.items()
                if k
                not in (
                    "unit_of_measurement",
                    "device_class",
                    "state_class",
                    "friendly_name",
                    "icon",
                    "options",
                )
            }

    @callback
    def move_to(self, device_id: str) -> None:
        """Follow a change of the device primary id (registry already updated)."""
        self._device_id = device_id
        self._attr_unique_id = sensor_unique_id(self.key, device_id)

    def set_value(self, value: Any, attrs: dict[str, Any]) -> None:
        self._attr_native_value = value
        self._attr_extra_state_attributes = {
            **self._attr_extra_state_attributes,
            **attrs,
        }
        self._has_value = True

    @callback
    def async_update_value(self, value: Any, attrs: dict[str, Any]) -> None:
        self.set_value(value, attrs)
        if self.hass is not None:
            self.async_write_ha_state()

    @property
    def icon(self) -> str | None:
        if self.key == "battery":
            return (
                "mdi:battery-alert"
                if self._attr_native_value == "LOW"
                else "mdi:battery"
            )
        return super().icon
