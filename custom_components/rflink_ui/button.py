"""Button platform for RF433Link: re-emit a stored gateway command.

Buttons are created from the signal monitor ("re-emit this signal"). Each
button sends one ``10;...;`` command and belongs either to a device already
configured in the integration or to a new "virtual remote" device.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import RFLinkConfigEntry
from .const import (
    BUTTON_UNIQUE_ID_PREFIX,
    CONF_ESP_GAP,
    CONF_ESP_REPEATS,
    CONF_ESPHOME_ACTION,
    DEFAULT_ESP_GAP,
    DEFAULT_ESP_REPEATS,
    DOMAIN,
    ESPHOME_CODE_FIELD,
    OPT_BUTTONS,
    OPT_SETTINGS,
    TRANSPORT_ESPHOME,
)
from .decoder import repeat_code
from .devices import transmit_repeats
from .entity import DeviceHandle, async_setup_dynamic_platform
from .hub import RFLinkCommandError

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: RFLinkConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the command buttons."""

    def factory(button_id: str, config: Any) -> DeviceHandle | None:
        if not isinstance(config, dict):
            return None
        if not config.get("command") and not (
            config.get("transport") == TRANSPORT_ESPHOME and config.get("code")
        ):
            return None
        return DeviceHandle([RFLinkCommandButton(entry, button_id, config)])

    await async_setup_dynamic_platform(
        hass, entry, async_add_entities, OPT_BUTTONS, factory
    )


class RFLinkCommandButton(ButtonEntity):
    """Sends a stored RFLink command when pressed."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_icon = "mdi:remote"

    def __init__(
        self, entry: RFLinkConfigEntry, button_id: str, config: dict[str, Any]
    ) -> None:
        self._entry = entry
        self._esphome = config.get("transport") == TRANSPORT_ESPHOME
        self._command = str(config.get("command") or "").strip()
        self._code = str(config.get("code") or "").strip()
        self._attr_name = config.get("name") or self._command or button_id
        self._button_id = button_id
        self._attr_unique_id = f"{BUTTON_UNIQUE_ID_PREFIX}{button_id}"
        if self._esphome:
            self._attr_icon = "mdi:access-point"
            self._attr_extra_state_attributes = {
                "transport": TRANSPORT_ESPHOME,
                "pulses": self._code.count(",") + 1,
            }
        else:
            self._attr_extra_state_attributes = {"command": self._command}

        device_id = config.get("device_id") or f"remote_{button_id}"
        if config.get("device_name"):
            # New virtual remote created with the button.
            self._attr_device_info = DeviceInfo(
                identifiers={(DOMAIN, device_id)},
                name=config["device_name"],
                manufacturer="RFLink",
                model="Virtual remote",
                via_device=(DOMAIN, entry.entry_id),
            )
        else:
            # Device already configured: link without renaming it.
            self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, device_id)})

    async def async_press(self) -> None:
        """Send the command."""
        options = self._entry.options
        button = options.get(OPT_BUTTONS, {}).get(self._button_id) or {}
        repeats, esp_repeats = transmit_repeats(
            options, button.get("device_id") or "", button
        )
        if self._esphome:
            await async_send_esphome(
                self.hass, options.get(OPT_SETTINGS, {}), self._code, esp_repeats
            )
            return
        try:
            await self._entry.runtime_data.hub.async_send_command(
                self._command, repeats=repeats
            )
        except RFLinkCommandError as err:
            raise HomeAssistantError(str(err)) from err


async def async_send_esphome(
    hass: HomeAssistant,
    settings: Mapping[str, Any],
    code: str,
    repeats: int | None = None,
) -> None:
    """Call the ESPHome action transmitting a raw code, repeated as configured."""
    action = settings.get(CONF_ESPHOME_ACTION)
    if not action or "." not in action:
        raise HomeAssistantError(
            "No ESPHome transmitter configured (Configure > Gateway settings)"
        )
    domain, service = action.split(".", 1)
    if not hass.services.has_service(domain, service):
        raise HomeAssistantError(
            f"ESPHome action {action} not found: is the ESPHome device online?"
        )
    code = repeat_code(
        code,
        repeats or int(settings.get(CONF_ESP_REPEATS, DEFAULT_ESP_REPEATS)),
        int(settings.get(CONF_ESP_GAP, DEFAULT_ESP_GAP)),
    )
    await hass.services.async_call(
        domain, service, {ESPHOME_CODE_FIELD: code}, blocking=True
    )
