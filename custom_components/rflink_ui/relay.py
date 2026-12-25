"""Relay mode: a signal received by the gateway presses a stored button.

Each button may list ``relay_from``: RFLink commands (``10;...;``) of received
signals. When the gateway decodes one of them, the button's own signal is
transmitted (RFLink gateway or ESP, as configured for the button).

Guards against loops and floods:
- one press of a remote is reported several times: a button relays at most
  once per ``DEBOUNCE`` seconds;
- what a relay transmits may be received back (ESP emission heard by the
  gateway): a received command equal to one just relayed is ignored;
- above ``BURST_MAX`` relays in ``BURST_WINDOW`` seconds the relay pauses
  for ``PAUSE`` seconds and logs a warning.
"""

from __future__ import annotations

import logging
import time
from collections import deque
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from .const import CONF_RELAY_FROM, OPT_BUTTONS, signal_command_rx

_LOGGER = logging.getLogger(__name__)

DEBOUNCE = 1.5
ECHO_WINDOW = 3.0
BURST_MAX = 10
BURST_WINDOW = 10.0
PAUSE = 60.0


def normalize(command: str) -> str:
    return str(command or "").strip().upper()


def relay_triggers(config: Any) -> list[str]:
    """Received commands that press this button."""
    if not isinstance(config, dict):
        return []
    return [str(c).strip() for c in config.get(CONF_RELAY_FROM) or [] if c]


def relay_map(buttons: dict[str, Any]) -> dict[str, list[str]]:
    """Received command (upper case) -> ids of the buttons it presses."""
    out: dict[str, list[str]] = {}
    for button_id, cfg in buttons.items():
        for trigger in relay_triggers(cfg):
            out.setdefault(normalize(trigger), []).append(button_id)
    return out


class Relay:
    """Listens to received commands and presses the matching buttons."""

    def __init__(self, hass: HomeAssistant, entry: Any) -> None:
        self._hass = hass
        self._entry = entry
        self._last_press: dict[str, float] = {}
        self._sent: dict[str, float] = {}
        self._burst: deque[float] = deque()
        self._paused_until = 0.0

    def start(self) -> None:
        self._entry.async_on_unload(
            async_dispatcher_connect(
                self._hass,
                signal_command_rx(self._entry.entry_id),
                self._received,
            )
        )

    @callback
    def _received(self, command: str) -> None:
        buttons = dict(self._entry.options.get(OPT_BUTTONS, {}))
        targets = relay_map(buttons).get(normalize(command))
        if not targets:
            return
        now = time.monotonic()
        if now - self._sent.get(normalize(command), -1e9) < ECHO_WINDOW:
            return  # our own transmission heard back
        if now < self._paused_until:
            return
        for button_id in targets:
            cfg = buttons.get(button_id)
            if not isinstance(cfg, dict):
                continue
            if now - self._last_press.get(button_id, -1e9) < DEBOUNCE:
                self._last_press[button_id] = now
                continue
            self._last_press[button_id] = now
            while self._burst and now - self._burst[0] > BURST_WINDOW:
                self._burst.popleft()
            if len(self._burst) >= BURST_MAX:
                self._paused_until = now + PAUSE
                _LOGGER.warning(
                    "Relay paused for %ss: more than %s relays in %ss "
                    "(loop between buttons?)",
                    int(PAUSE),
                    BURST_MAX,
                    int(BURST_WINDOW),
                )
                return
            self._burst.append(now)
            if own := normalize(cfg.get("command") or ""):
                self._sent[own] = now
            _LOGGER.debug("Relay: %s -> button %s", command, cfg.get("name"))
            self._entry.async_create_background_task(
                self._hass, self._press(cfg), f"rflink_ui relay {button_id}"
            )

    async def _press(self, cfg: dict[str, Any]) -> None:
        # Imported here: button.py imports the platform machinery.
        from .button import async_send_button

        try:
            await async_send_button(self._hass, self._entry, cfg)
        except HomeAssistantError as err:
            _LOGGER.warning("Relay of %s failed: %s", cfg.get("name"), err)
