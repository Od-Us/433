"""Transmission of a frame by the RFLink gateway or the ESPHome transmitter."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .const import (
    CONF_ESP_GAP,
    CONF_ESP_REPEATS,
    CONF_ESPHOME_ACTION,
    DEFAULT_ESP_GAP,
    DEFAULT_ESP_REPEATS,
    ESPHOME_CODE_FIELD,
    OPT_SETTINGS,
    TRANSPORT_ESPHOME,
)
from .decoder import esphome_code, repeat_code
from .encoder import bursts_code, command_parts, command_signal
from .hub import RFLinkCommandError, RFLinkHub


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


async def async_send_command(
    hass: HomeAssistant,
    hub: RFLinkHub,
    options: Mapping[str, Any],
    command: str,
    via: str,
    repeats: int | None = None,
    esp_repeats: int | None = None,
) -> None:
    """Send an RFLink command with the chosen transmitter.

    ``via`` = ``esphome``: the command is re-built as pulses (supported
    protocols only) and sent by the ESPHome transmitter.
    """
    command = command.strip()
    if via == TRANSPORT_ESPHOME:
        signal = command_signal(command)
        if signal is None:
            parts = command_parts(command)
            protocol = parts[0] if parts else command
            raise HomeAssistantError(
                f"Protocol {protocol} cannot be re-built for the ESP: "
                "choose the RFLink transmitter for this device"
            )
        pulses, complete = signal
        if not pulses:
            return  # accepted by the gateway without transmission
        settings = options.get(OPT_SETTINGS, {})
        if complete:
            # The gateway's whole transmission, sent as many times as the
            # gateway would be asked to send the command.
            code = bursts_code(
                pulses,
                repeats or hub.repeats,
                int(settings.get(CONF_ESP_GAP, DEFAULT_ESP_GAP)),
            )
            await async_send_esphome(hass, settings, code, 1)
        else:
            await async_send_esphome(hass, settings, esphome_code(pulses), esp_repeats)
        return
    try:
        await hub.async_send_command(command, repeats=repeats)
    except RFLinkCommandError as err:
        raise HomeAssistantError(str(err)) from err
