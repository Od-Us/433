"""The RFLink UI integration."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import serialx
import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import CONF_PORT, EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import (
    Event,
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from .activity import KNOWN
from .backup import build_backup, dumps, write_backup_file
from .const import (
    BACKUP_DIR,
    BUTTON_UNIQUE_ID_PREFIX,
    CONF_ALERT_AFTER,
    CONF_REPEATS,
    DEFAULT_ALERT_AFTER,
    DEFAULT_REPEATS,
    DEFAULT_TITLE,
    DEVICE_OPTION_KEYS,
    DOMAIN,
    EVENT_RECEIVED,
    ISSUE_DISCONNECTED,
    OPT_BUTTONS,
    OPT_SENSORS,
    OPT_SETTINGS,
    SENSOR_UNIQUE_ID_PREFIX,
    UNIQUE_ID_PREFIXES,
    signal_command_rx,
    signal_connection,
    signal_remote,
    signal_update,
)
from .devices import command_from_packet, known_owners
from .hub import RFLinkHub
from .protocol import SENSOR_FIELDS, Packet
from .relay import Relay

_LOGGER = logging.getLogger(__name__)

__all__ = ["DOMAIN", "RFLinkRuntimeData"]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

PLATFORMS: list[Platform] = [
    Platform("radio_frequency"),
    Platform.SWITCH,
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.LIGHT,
    Platform.COVER,
    Platform.EVENT,
    Platform.BUTTON,
]

SERVICE_SIMULATE_PACKET = "simulate_packet"
SERVICE_BACKUP = "backup"
ATTR_PACKET = "packet"
ATTR_CONFIG_ENTRY_ID = "config_entry_id"

SIMULATE_PACKET_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_PACKET): cv.string,
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
    }
)


@dataclass
class RFLinkRuntimeData:
    """Runtime data stored on the config entry."""

    hub: RFLinkHub
    # Callbacks registered by the platforms to (re)synchronise their entities
    # with the options, so that adding/removing a device does not reload the
    # integration (which would close the serial port and reset the board).
    platform_syncs: list[Callable[[], Awaitable[None]]] = field(default_factory=list)
    # new id -> old id, set by the options flow when a device id is changed so
    # that the platforms move the live entities instead of re-creating them.
    pending_renames: dict[str, str] = field(default_factory=dict)
    # Pending "disconnected for too long" alert timer.
    alert_unsub: Callable[[], None] | None = None
    # Set while the entry is unloaded or Home Assistant stops: the disconnection
    # caused by closing the port must not arm the alert again.
    stopping: bool = False
    # Registry id of the gateway device (parent of the RF devices).
    gateway_device_id: str | None = None


type RFLinkConfigEntry = ConfigEntry[RFLinkRuntimeData]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the integration-wide services."""

    async def async_simulate_packet(call: ServiceCall) -> None:
        packet = call.data[ATTR_PACKET]
        wanted = call.data.get(ATTR_CONFIG_ENTRY_ID)
        entries = [
            entry
            for entry in hass.config_entries.async_entries(DOMAIN)
            if entry.state is ConfigEntryState.LOADED
            and (wanted is None or entry.entry_id == wanted)
        ]
        if not entries:
            raise ServiceValidationError(
                "No loaded RFLink gateway matches this request"
            )
        for entry in entries:
            if entry.runtime_data.hub.handle_line(packet) is None:
                raise ServiceValidationError(f"'{packet}' is not a valid RFLink packet")

    hass.services.async_register(
        DOMAIN,
        SERVICE_SIMULATE_PACKET,
        async_simulate_packet,
        schema=SIMULATE_PACKET_SCHEMA,
    )

    async def async_backup(call: ServiceCall) -> ServiceResponse:
        """Write a configuration backup of every gateway."""
        now = dt_util.now()
        files = []
        for entry in hass.config_entries.async_entries(DOMAIN):
            document = build_backup(
                entry.options,
                entry.title,
                entry.data.get(CONF_PORT, ""),
                now.isoformat(timespec="seconds"),
            )
            name = f"rf433link_{slugify(entry.title)}_{now:%Y%m%d-%H%M%S}.json"
            files.append(
                await hass.async_add_executor_job(
                    write_backup_file,
                    hass.config.path(BACKUP_DIR),
                    name,
                    dumps(document),
                )
            )
        return {"files": files}

    hass.services.async_register(
        DOMAIN,
        SERVICE_BACKUP,
        async_backup,
        supports_response=SupportsResponse.OPTIONAL,
    )
    return True


def _settings(entry: ConfigEntry) -> dict:
    return entry.options.get(OPT_SETTINGS, {})


async def async_setup_entry(hass: HomeAssistant, entry: RFLinkConfigEntry) -> bool:
    """Set up RFLink UI from a config entry."""
    entry_id = entry.entry_id

    # Rename entries created with the former default title (custom titles kept).
    if entry.title == f"RFLink ({entry.data[CONF_PORT]})":
        hass.config_entries.async_update_entry(
            entry, title=f"{DEFAULT_TITLE} ({entry.data[CONF_PORT]})"
        )

    @callback
    def _on_packet(packet: Packet) -> None:
        for device_id in (packet.device_id, packet.alias_id):
            if device_id:
                async_dispatcher_send(
                    hass, signal_update(entry_id, device_id), packet.fields
                )
        if packet.remote_id:
            async_dispatcher_send(
                hass, signal_remote(entry_id, packet.remote_id), packet.fields
            )
        # Presses of a real remote whose buttons were learned as commands.
        command = command_from_packet(packet.protocol, packet.fields)
        if command:
            async_dispatcher_send(hass, signal_command_rx(entry_id), command)
        activity = entry.runtime_data.hub.activity
        if owners := known_owners(
            entry.options,
            (packet.device_id, packet.alias_id, packet.remote_id),
            command,
        ):
            activity.record(KNOWN)
            for owner in owners:
                activity.record_device(owner)
        elif source := packet.remote_id or packet.device_id:
            activity.record_unknown(source, packet.protocol, packet.device_type)
        hass.bus.async_fire(
            EVENT_RECEIVED,
            {
                ATTR_CONFIG_ENTRY_ID: entry_id,
                "device_id": packet.device_id,
                "protocol": packet.protocol,
                "type": packet.device_type,
                "fields": packet.fields,
                "packet": packet.raw,
            },
        )

    @callback
    def _on_connection(connected: bool) -> None:
        async_dispatcher_send(hass, signal_connection(entry_id), connected)
        _update_disconnect_alert(hass, entry, connected)

    async def _opener(port: str, baudrate: int):
        return await serialx.open_serial_connection(url=port, baudrate=baudrate)

    hub = RFLinkHub(
        entry.data[CONF_PORT],
        opener=_opener,
        on_packet=_on_packet,
        on_connection=_on_connection,
        repeats=_settings(entry).get(CONF_REPEATS, DEFAULT_REPEATS),
        create_task=lambda coro, name: entry.async_create_background_task(
            hass, coro, name
        ),
    )
    entry.runtime_data = RFLinkRuntimeData(hub=hub)

    # The gateway device must exist before the devices linked to it.
    gateway = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry_id,
        identifiers={(DOMAIN, entry_id)},
        name=f"{DEFAULT_TITLE} ({entry.data[CONF_PORT]})",
        manufacturer="RFLink",
        model="Arduino RFLink",
    )
    entry.runtime_data.gateway_device_id = gateway.id
    async_cleanup_registries(hass, entry)

    hub.start()
    # Raise the alert if the gateway never connects.
    _update_disconnect_alert(hass, entry, False)

    async def _stop(_: Event) -> None:
        _stop_alert(entry)
        await hub.stop()

    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _stop))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    Relay(hass, entry).start()
    entry.async_on_unload(entry.add_update_listener(update_listener))
    return True


def _parse_unique_id(unique_id: str) -> tuple[str, str] | None:
    """Return (options key, device id) for a device entity unique id."""
    if unique_id.startswith(BUTTON_UNIQUE_ID_PREFIX):
        return OPT_BUTTONS, unique_id[len(BUTTON_UNIQUE_ID_PREFIX) :]
    for option_key, prefix in UNIQUE_ID_PREFIXES.items():
        if unique_id.startswith(prefix):
            return option_key, unique_id[len(prefix) :]
    if unique_id.startswith(SENSOR_UNIQUE_ID_PREFIX):
        rest = unique_id[len(SENSOR_UNIQUE_ID_PREFIX) :]
        # Longest keys first so "wind_speed" is not mistaken for another key.
        for key in sorted((f.key for f in SENSOR_FIELDS), key=len, reverse=True):
            if rest.startswith(f"{key}_"):
                return OPT_SENSORS, rest[len(key) + 1 :]
    return None


@callback
def async_cleanup_registries(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove entities and devices that are no longer in the options."""
    configured = {key: set(entry.options.get(key, {})) for key in DEVICE_OPTION_KEYS}
    buttons = entry.options.get(OPT_BUTTONS, {})
    configured[OPT_BUTTONS] = set(buttons)
    all_ids = set().union(*configured.values())
    # Devices of the command buttons (existing devices or virtual remotes).
    all_ids |= {
        cfg.get("device_id") or f"remote_{button_id}"
        for button_id, cfg in buttons.items()
        if isinstance(cfg, dict)
    }

    ent_reg = er.async_get(hass)
    for ent in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
        parsed = _parse_unique_id(ent.unique_id)
        if parsed and parsed[1] not in configured[parsed[0]]:
            ent_reg.async_remove(ent.entity_id)

    dev_reg = dr.async_get(hass)
    for dev in dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
        ids = {ident for domain, ident in dev.identifiers if domain == DOMAIN}
        if ids and not ids & (all_ids | {entry.entry_id}):
            dev_reg.async_remove_device(dev.id)


def _issue_id(entry: ConfigEntry) -> str:
    return f"{ISSUE_DISCONNECTED}_{entry.entry_id}"


@callback
def _stop_alert(entry: RFLinkConfigEntry) -> None:
    """Cancel the disconnection alert for good (unload / shutdown)."""
    runtime = entry.runtime_data
    runtime.stopping = True
    if runtime.alert_unsub is not None:
        runtime.alert_unsub()
        runtime.alert_unsub = None


@callback
def _update_disconnect_alert(
    hass: HomeAssistant, entry: RFLinkConfigEntry, connected: bool
) -> None:
    """Raise a repair issue after a long disconnection, clear it on reconnect."""
    runtime = getattr(entry, "runtime_data", None)
    if runtime is None:
        return
    if runtime.alert_unsub is not None:
        runtime.alert_unsub()
        runtime.alert_unsub = None
    if connected:
        ir.async_delete_issue(hass, DOMAIN, _issue_id(entry))
        return
    if runtime.stopping:
        return
    minutes = int(_settings(entry).get(CONF_ALERT_AFTER, DEFAULT_ALERT_AFTER))
    if minutes <= 0:
        ir.async_delete_issue(hass, DOMAIN, _issue_id(entry))
        return

    @callback
    def _raise(_now: Any) -> None:
        runtime.alert_unsub = None
        if runtime.hub.connected:
            return
        ir.async_create_issue(
            hass,
            DOMAIN,
            _issue_id(entry),
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key=ISSUE_DISCONNECTED,
            translation_placeholders={
                "title": entry.title,
                "port": runtime.hub.port,
                "minutes": str(minutes),
            },
        )

    runtime.alert_unsub = async_call_later(hass, minutes * 60, _raise)


async def update_listener(hass: HomeAssistant, entry: RFLinkConfigEntry) -> None:
    """Apply options changes without reconnecting to the gateway."""
    runtime = entry.runtime_data
    runtime.hub.repeats = max(
        1, int(_settings(entry).get(CONF_REPEATS, DEFAULT_REPEATS))
    )
    for sync in runtime.platform_syncs:
        await sync()
    runtime.pending_renames.clear()
    _update_disconnect_alert(hass, entry, runtime.hub.connected)
    async_cleanup_registries(hass, entry)


async def async_unload_entry(hass: HomeAssistant, entry: RFLinkConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        runtime = entry.runtime_data
        _stop_alert(entry)
        await runtime.hub.stop()
        ir.async_delete_issue(hass, DOMAIN, _issue_id(entry))
    return unload_ok
