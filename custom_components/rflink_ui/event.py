"""Event platform for RFLink UI: RF remotes, wall buttons and doorbells.

An event entity fires every time the button is pressed, which is what
automations want for remotes (a switch entity only keeps the last state and
misses repeated presses of the same button).

Three flavours:
* one button: device id ``protocol_id_switch`` (e.g. ``Kaku_41_1``);
* whole remote: device id ``protocol_id`` (e.g. ``Kaku_41``), the pressed
  button is available in the ``button`` attribute of the event;
* learned buttons: one entity per device holding command buttons (virtual
  remote or configured device). When the real remote sends one of these
  commands, the event type is the name of the matching button. Only commands
  decoded by the RFLink firmware are recognised (not ESPHome raw codes).
"""

from __future__ import annotations

import logging
import time
from typing import Any

from homeassistant.components.event import EventDeviceClass, EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import RFLinkConfigEntry
from .const import (
    BUTTONS_EVENT_UNIQUE_ID_PREFIX,
    DOMAIN,
    OPT_BUTTONS,
    OPT_EVENTS,
    UNIQUE_ID_PREFIXES,
    device_config_name,
    signal_command_rx,
    signal_remote,
)
from .entity import (
    DeviceHandle,
    RFLinkEntity,
    async_setup_dynamic_platform,
    gateway_link,
)
from .protocol import split_device_id, split_remote_id

_LOGGER = logging.getLogger(__name__)

COMMAND_EVENTS = {
    "ON": "on",
    "OFF": "off",
    "ALLON": "all_on",
    "ALLOFF": "all_off",
    "UP": "up",
    "DOWN": "down",
    "STOP": "stop",
    "PAIR": "pair",
}
EVENT_TYPES = [*dict.fromkeys(COMMAND_EVENTS.values()), "dim", "ring", "other"]


def event_from_fields(data: dict[str, str]) -> tuple[str, dict[str, Any]] | None:
    """Translate an RFLink packet into (event type, event attributes)."""
    attrs: dict[str, Any] = {}
    if "SWITCH" in data:
        attrs["button"] = data["SWITCH"]

    if "CMD" in data:
        cmd = data["CMD"].upper()
        attrs["command"] = cmd
        if cmd in COMMAND_EVENTS:
            return COMMAND_EVENTS[cmd], attrs
        level = cmd.split("=", 1)[1] if cmd.startswith("SET_LEVEL=") else cmd
        if level.isdigit():
            attrs["level"] = int(level)
            return "dim", attrs
        return "other", attrs

    if "CHIME" in data:
        attrs["melody"] = data["CHIME"]
        return "ring", attrs
    return None


def _is_whole_remote(device_id: str) -> bool:
    try:
        split_device_id(device_id)
    except ValueError:
        return True
    return False


async def async_setup_entry(
    hass: HomeAssistant,
    entry: RFLinkConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up RFLink event entities."""

    def factory(device_id: str, config: Any) -> DeviceHandle:
        return DeviceHandle(
            [
                RFLinkEvent(
                    entry, device_id, device_config_name(config, device_id), config
                )
            ]
        )

    await async_setup_dynamic_platform(
        hass, entry, async_add_entities, OPT_EVENTS, factory
    )
    await _async_setup_learned_buttons(hass, entry, async_add_entities)


def learned_button_maps(buttons: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Per device: received command (upper case) -> button name.

    Only buttons sending an RFLink command: the firmware decodes the real
    remote, so its presses can be recognised without the raw pulse mode.
    """
    out: dict[str, dict[str, Any]] = {}
    for button_id, cfg in buttons.items():
        # ESPHome buttons count when the RFLink command of their signal is
        # known (EV1527 decoded on capture).
        if not isinstance(cfg, dict):
            continue
        command = str(cfg.get("command") or "").strip()
        if not command:
            continue
        device_id = cfg.get("device_id") or f"remote_{button_id}"
        item = out.setdefault(device_id, {"commands": {}, "device_name": None})
        item["commands"][command.upper()] = cfg.get("name") or command
        if cfg.get("device_name"):
            item["device_name"] = cfg["device_name"]
    return out


async def _async_setup_learned_buttons(
    hass: HomeAssistant,
    entry: RFLinkConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """One event entity per device with learned buttons, kept in sync."""
    entities: dict[str, LearnedButtonsEvent] = {}
    ent_reg = er.async_get(hass)

    async def _sync() -> None:
        wanted = learned_button_maps(dict(entry.options.get(OPT_BUTTONS, {})))
        for device_id in list(entities):
            if device_id not in wanted:
                entity = entities.pop(device_id)
                if entity.hass is not None:
                    await entity.async_remove(force_remove=True)
        # Registry entries of devices without learned buttons any more.
        for reg in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
            unique_id = reg.unique_id or ""
            if (
                unique_id.startswith(BUTTONS_EVENT_UNIQUE_ID_PREFIX)
                and unique_id[len(BUTTONS_EVENT_UNIQUE_ID_PREFIX) :] not in wanted
            ):
                ent_reg.async_remove(reg.entity_id)
        new: list[LearnedButtonsEvent] = []
        for device_id, item in wanted.items():
            if device_id in entities:
                entities[device_id].set_buttons(item["commands"])
            else:
                entities[device_id] = LearnedButtonsEvent(entry, device_id, item)
                new.append(entities[device_id])
        if new:
            async_add_entities(new)

    await _sync()
    entry.runtime_data.platform_syncs.append(_sync)


class LearnedButtonsEvent(EventEntity):
    """Which learned button of the real remote was pressed."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "learned_buttons"
    _attr_device_class = EventDeviceClass.BUTTON
    # The gateway may report one press several times (repeated frames).
    DEBOUNCE = 1.0

    def __init__(
        self, entry: RFLinkConfigEntry, device_id: str, item: dict[str, Any]
    ) -> None:
        self._entry = entry
        self._device_id = device_id
        self._attr_unique_id = f"{BUTTONS_EVENT_UNIQUE_ID_PREFIX}{device_id}"
        if item.get("device_name"):
            self._attr_device_info = DeviceInfo(
                identifiers={(DOMAIN, device_id)},
                name=item["device_name"],
                manufacturer="RFLink",
                model="Virtual remote",
                **gateway_link(entry),
            )
        else:
            self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, device_id)})
        self._commands: dict[str, str] = {}
        self._last: tuple[str, float] = ("", 0.0)
        self.set_buttons(item["commands"], write=False)

    @callback
    def set_buttons(self, commands: dict[str, str], write: bool = True) -> None:
        if commands == self._commands:
            return
        self._commands = dict(commands)
        self._attr_event_types = sorted(set(commands.values()))
        if write and self.hass is not None:
            self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, signal_command_rx(self._entry.entry_id), self._received
            )
        )

    @callback
    def _received(self, command: str) -> None:
        name = self._commands.get(command.strip().upper())
        if name is None:
            return
        now = time.monotonic()
        if self._last[0] == name and now - self._last[1] < self.DEBOUNCE:
            self._last = (name, now)
            return
        self._last = (name, now)
        _LOGGER.debug("Learned button pressed on %s: %s", self._device_id, name)
        self._trigger_event(name, {"command": command})
        self.async_write_ha_state()


class RFLinkEvent(RFLinkEntity, EventEntity):
    """Fires an event for every received command of an RF button or remote."""

    _attr_name = None
    _attr_translation_key = "remote"
    _attr_event_types = EVENT_TYPES
    _attr_device_class = EventDeviceClass.BUTTON

    def __init__(
        self, entry: RFLinkConfigEntry, device_id: str, name: str, config: Any = None
    ) -> None:
        self._whole_remote = _is_whole_remote(device_id)
        protocol = (
            split_remote_id(device_id)[0]
            if self._whole_remote
            else split_device_id(device_id)[0]
        )
        super().__init__(entry, device_id, name, protocol, config)
        self._attr_unique_id = self._unique_id_for(device_id)

    def _unique_id_for(self, device_id: str) -> str | None:
        return f"{UNIQUE_ID_PREFIXES[OPT_EVENTS]}{device_id}"

    def _set_device_id(self, device_id: str) -> bool:
        # Switching between one button and a whole remote re-creates the entity.
        if _is_whole_remote(device_id) != self._whole_remote:
            return False
        return super()._set_device_id(device_id)

    def _signals(self) -> list[str]:
        # Packets addressed to the id itself (one button, or sensor-style
        # packets such as doorbell CHIME frames), plus every button of each
        # remote for a whole remote.
        signals = super()._signals()
        if self._whole_remote:
            signals += [signal_remote(self._entry_id, i) for i in self._all_ids]
        return signals

    @callback
    def _handle_rflink_update(self, data: dict[str, str]) -> None:
        if (event := event_from_fields(data)) is None:
            return
        event_type, attrs = event
        _LOGGER.debug("Event %s: %s %s", self._device_id, event_type, attrs)
        self._trigger_event(event_type, attrs)
        self.async_write_ha_state()
