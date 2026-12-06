"""Button platform for RF433Link: re-emit a stored gateway command.

Buttons are created from the signal monitor ("re-emit this signal"). Each
button sends one ``10;...;`` command and belongs either to a device already
configured in the integration or to a new "virtual remote" device.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import RFLinkConfigEntry
from .const import (
    BUTTON_UNIQUE_ID_PREFIX,
    CONF_ENTITY,
    CONF_OFF_OF,
    DOMAIN,
    OPT_BUTTONS,
    OPT_SETTINGS,
    TRANSPORT_ESPHOME,
)
from .devices import transmit_repeats, transmit_via
from .entity import DeviceHandle, async_setup_dynamic_platform, gateway_link
from .transmit import async_send_command, async_send_esphome

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: RFLinkConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the command buttons."""

    def factory(button_id: str, config: Any) -> DeviceHandle | None:
        if not is_plain_button(config):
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

        self._attr_device_info = button_device_info(entry, button_id, config)

    async def async_press(self) -> None:
        """Send the command."""
        button = self._entry.options.get(OPT_BUTTONS, {}).get(self._button_id) or {}
        await async_send_button(self.hass, self._entry, button)


def button_device_info(
    entry: RFLinkConfigEntry, button_id: str, config: dict[str, Any]
) -> DeviceInfo:
    """Device of a button: its virtual remote, or the configured device."""
    device_id = config.get("device_id") or f"remote_{button_id}"
    if config.get("device_name"):
        return DeviceInfo(
            identifiers={(DOMAIN, device_id)},
            name=config["device_name"],
            manufacturer="RFLink",
            model="Virtual remote",
            **gateway_link(entry),
        )
    return DeviceInfo(identifiers={(DOMAIN, device_id)})


def is_plain_button(config: Any) -> bool:
    """A stored signal shown as a button entity (not a light / switch)."""
    return (
        isinstance(config, dict)
        and not config.get(CONF_ENTITY)
        and not config.get(CONF_OFF_OF)
    )


async def async_send_button(
    hass: HomeAssistant, entry: RFLinkConfigEntry, button: dict[str, Any]
) -> None:
    """Transmit the signal of a stored button (RFLink command or ESPHome code)."""
    options = entry.options
    device_id = button.get("device_id") or ""
    repeats, esp_repeats = transmit_repeats(options, device_id, button)
    if button.get("transport") == TRANSPORT_ESPHOME:
        await async_send_esphome(
            hass,
            options.get(OPT_SETTINGS, {}),
            str(button.get("code") or "").strip(),
            esp_repeats,
        )
        return
    await async_send_command(
        hass,
        entry.runtime_data.hub,
        options,
        str(button.get("command") or ""),
        transmit_via(options, device_id, button),
        repeats,
        esp_repeats,
    )
