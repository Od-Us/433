"""Light / switch made from the stored buttons of a remote.

One button (``entity`` = light / switch) turns it on, an optional second
button (``off_button``) turns it off; without it the same signal toggles.
The state is assumed (restored after a restart) and follows the presses of
the real remote when RFLink recognises them.
"""

from __future__ import annotations

import time
from typing import Any

from homeassistant.components.light import ColorMode, LightEntity
from homeassistant.components.switch import SwitchEntity
from homeassistant.const import STATE_ON
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from . import RFLinkConfigEntry
from .button import async_send_button, button_device_info
from .const import (
    CONF_ENTITY,
    CONF_OFF_BUTTON,
    OPT_BUTTONS,
    REMOTE_ENTITY_UNIQUE_ID_PREFIX,
    signal_command_rx,
)
from .entity import DeviceHandle, async_setup_dynamic_platform

# Received repeats of one press arrive within this delay (s).
DEBOUNCE = 1.0


class RemoteOnOff(RestoreEntity):
    """On / off made of one or two stored buttons."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_assumed_state = True

    def __init__(
        self, entry: RFLinkConfigEntry, button_id: str, config: dict[str, Any]
    ) -> None:
        self._entry = entry
        self._button_id = button_id
        self._attr_name = config.get("name") or button_id
        self._attr_unique_id = f"{REMOTE_ENTITY_UNIQUE_ID_PREFIX}{button_id}"
        self._attr_device_info = button_device_info(entry, button_id, config)
        self._attr_is_on = False
        self._last_rx = 0.0

    def _buttons(self) -> tuple[dict[str, Any], dict[str, Any] | None]:
        buttons = self._entry.options.get(OPT_BUTTONS, {})
        on = buttons.get(self._button_id) or {}
        off_id = on.get(CONF_OFF_BUTTON)
        off = buttons.get(off_id) if off_id else None
        return on, off if isinstance(off, dict) else None

    async def async_added_to_hass(self) -> None:
        if (last := await self.async_get_last_state()) is not None:
            self._attr_is_on = last.state == STATE_ON
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, signal_command_rx(self._entry.entry_id), self._received
            )
        )

    @callback
    def _received(self, command: str) -> None:
        """The real remote was pressed: follow it."""
        on, off = self._buttons()
        wanted = command.strip().upper()

        def _match(cfg: dict[str, Any] | None) -> bool:
            return bool(cfg) and str(cfg.get("command") or "").strip().upper() == wanted

        now = time.monotonic()
        if _match(off):
            state = False
        elif _match(on):
            if off is None:  # toggle: one change per press, not per repeat
                if now - self._last_rx < DEBOUNCE:
                    self._last_rx = now
                    return
                state = not self._attr_is_on
            else:
                state = True
        else:
            return
        self._last_rx = now
        if state != self._attr_is_on:
            self._attr_is_on = state
            self.async_write_ha_state()

    async def async_turn_on(self, **kwargs: Any) -> None:
        on, off = self._buttons()
        if off is None and self._attr_is_on:
            return  # toggle: sending again would turn it off
        await async_send_button(self.hass, self._entry, on)
        self._attr_is_on = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        on, off = self._buttons()
        if off is None and not self._attr_is_on:
            return
        await async_send_button(self.hass, self._entry, off or on)
        self._attr_is_on = False
        self.async_write_ha_state()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        _on, off = self._buttons()
        return {"mode": "on_off" if off else "toggle"}


class RemoteLight(RemoteOnOff, LightEntity):
    """Light switched by remote buttons."""

    _attr_color_mode = ColorMode.ONOFF
    _attr_icon = "mdi:lightbulb"

    def __init__(
        self, entry: RFLinkConfigEntry, button_id: str, config: dict[str, Any]
    ) -> None:
        super().__init__(entry, button_id, config)
        self._attr_supported_color_modes = {ColorMode.ONOFF}


class RemoteSwitch(RemoteOnOff, SwitchEntity):
    """Switch driven by remote buttons."""

    _attr_icon = "mdi:remote"


async def async_setup_remote_entities(
    hass: HomeAssistant,
    entry: RFLinkConfigEntry,
    async_add_entities: AddEntitiesCallback,
    kind: str,
    cls: type[RemoteOnOff],
) -> None:
    """Entities of the buttons stored as ``kind`` (light / switch)."""

    def factory(button_id: str, config: Any) -> DeviceHandle | None:
        if not isinstance(config, dict) or config.get(CONF_ENTITY) != kind:
            return None
        entity: Entity = cls(entry, button_id, config)
        return DeviceHandle([entity], apply=lambda _id, _config: False)

    await async_setup_dynamic_platform(
        hass, entry, async_add_entities, OPT_BUTTONS, factory
    )
