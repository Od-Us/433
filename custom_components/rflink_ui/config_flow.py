"""Config flow for the RFLink UI integration."""

from __future__ import annotations

import copy
import glob
import os
import uuid
from typing import Any

import serialx
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.const import CONF_PORT
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
)
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from .activity import saturation_level
from .analysis import Analysis, analyse
from .backup import (
    BackupError,
    build_backup,
    dumps,
    merge_options,
    parse_backup,
    read_backup_file,
    summary,
    write_backup_file,
)
from .binary_sensor import _detect_device_class
from .button import async_send_esphome
from .const import (
    BACKUP_DIR,
    CONF_ALERT_AFTER,
    CONF_ENTITY,
    CONF_ESP_GAP,
    CONF_ESP_REPEATS,
    CONF_ESPHOME_ACTION,
    CONF_OFF_BUTTON,
    CONF_OFF_OF,
    CONF_REPEATS,
    CONF_TX_ESP_REPEATS,
    CONF_TX_REPEATS,
    CONF_TX_VIA,
    DEFAULT_ALERT_AFTER,
    DEFAULT_ESP_GAP,
    DEFAULT_ESP_REPEATS,
    DEFAULT_REPEATS,
    DEFAULT_TITLE,
    DEVICE_OPTION_KEYS,
    DOMAIN,
    OPT_BINARY_SENSORS,
    OPT_BUTTONS,
    OPT_COVERS,
    OPT_EVENTS,
    OPT_LIGHTS,
    OPT_SENSORS,
    OPT_SETTINGS,
    OPT_SWITCHES,
    SENSOR_UNIQUE_ID_PREFIX,
    TRANSPORT_ESPHOME,
    TX_KEYS,
    TX_RFLINK,
    UNIQUE_ID_PREFIXES,
    device_config_name,
)
from .decoder import (
    METHOD_EV1527,
    METHOD_ID20_CMD,
    METHOD_PPM,
    METHOD_PWM,
    TIMING_RELATIVE,
    TIMING_TAIL,
    TIMING_TRIMMED,
    check_esphome_code,
    decode,
    encode_result,
    esphome_code,
    frames_summary,
    raw_capture_frame,
)
from .devices import (
    CONF_ALIASES,
    LEVEL_DECODED,
    LEVEL_RAW,
    alias_candidates,
    command_from_packet,
    describe_fields,
    describe_seen,
    device_aliases,
    devices_for_learned,
    format_pulses,
    id_index,
    monitor_rows,
    pulse_summary,
    pulse_values,
    recent_info_for,
    valid_command,
    with_aliases,
)
from .encoder import can_send_by_esphome, result_command
from .entity import find_device
from .hub import RFLinkCommandError
from .manage_flow import ManageFlowMixin
from .protocol import SENSOR_FIELDS, TYPE_COVER, TYPE_SENSOR, TYPE_SWITCH
from .transmit import async_send_command

ENTER_MANUALLY = "Enter manually"

# User facing type label -> options key
TYPE_LABELS = {
    "Switch": OPT_SWITCHES,
    "Sensor": OPT_SENSORS,
    "Binary Sensor": OPT_BINARY_SENSORS,
    "Light": OPT_LIGHTS,
    "Cover": OPT_COVERS,
    "Event": OPT_EVENTS,
}
LABEL_BY_KEY = {v: k for k, v in TYPE_LABELS.items()}

# Number of "_" separated parts expected in the id of each kind.
ID_PARTS = {
    OPT_SWITCHES: (3,),
    OPT_LIGHTS: (3,),
    OPT_COVERS: (3,),
    OPT_BINARY_SENSORS: (2, 3),
    OPT_EVENTS: (2, 3),
    OPT_SENSORS: (2, 3),
}

# Fields of sensor-style packets that are really triggers (PIR, smoke, bell).
TRIGGER_FIELDS = {"PIR", "SMOKEALERT", "CHIME"}


def _valid_id(option_key: str, device_id: str) -> bool:
    parts = device_id.split("_")
    return (
        bool(device_id.strip())
        and all(parts)
        and (min(len(parts), 3) in ID_PARTS[option_key])
    )


class RFLinkTransmitterConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for RFLink."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Get the options flow for this handler."""
        return RFLinkOptionsFlowHandler()

    async def _async_try_create(
        self, port: str
    ) -> config_entries.ConfigFlowResult | None:
        self._async_abort_entries_match({CONF_PORT: port})
        try:
            await self.hass.async_add_executor_job(self._test_serial_port, port)
        except Exception:  # noqa: BLE001
            return None
        return self.async_create_entry(
            title=f"{DEFAULT_TITLE} ({port})", data={CONF_PORT: port}
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}
        if user_input is not None:
            port = user_input[CONF_PORT]
            if port == ENTER_MANUALLY:
                return await self.async_step_manual_port()
            if result := await self._async_try_create(port):
                return result
            errors["base"] = "cannot_connect"

        port_list = await self._async_port_list()
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {vol.Required(CONF_PORT, default=port_list[0]): vol.In(port_list)}
            ),
            errors=errors,
        )

    async def _async_port_list(self, current: str | None = None) -> list[str]:
        """Serial ports of the host, by-id links, then manual entry."""
        ports = await self.hass.async_add_executor_job(serialx.list_serial_ports)
        port_list = [port.device for port in ports]
        by_id = await self.hass.async_add_executor_job(glob.glob, "/dev/serial/by-id/*")
        port_list.extend(by_id)
        if current and current not in port_list:
            port_list.insert(0, current)
        port_list.append(ENTER_MANUALLY)
        return port_list

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Change the port (or the gateway) without losing the devices."""
        entry = self._get_reconfigure_entry()
        old_port = entry.data[CONF_PORT]
        errors: dict[str, str] = {}

        if user_input is not None:
            port = user_input[CONF_PORT]
            if port == ENTER_MANUALLY:
                port = (user_input.get("manual_port") or "").strip()
            others = {
                e.data.get(CONF_PORT)
                for e in self._async_current_entries()
                if e.entry_id != entry.entry_id
            }
            if not port:
                errors["manual_port"] = "missing_port"
            elif port in others:
                errors["base"] = "port_in_use"
            else:
                reachable = port == old_port
                if not reachable:
                    try:
                        await self.hass.async_add_executor_job(
                            self._test_serial_port, port
                        )
                        reachable = True
                    except Exception:  # noqa: BLE001
                        reachable = False
                if not reachable and not user_input.get("force"):
                    errors["base"] = "cannot_connect_force"
                else:
                    # The connection sensor unique id contains the port.
                    ent_reg = er.async_get(self.hass)
                    if entity_id := ent_reg.async_get_entity_id(
                        "binary_sensor", DOMAIN, f"rflink_connection_{old_port}"
                    ):
                        ent_reg.async_update_entity(
                            entity_id, new_unique_id=f"rflink_connection_{port}"
                        )
                    title = entry.title
                    if title in (
                        f"{DEFAULT_TITLE} ({old_port})",
                        f"RFLink ({old_port})",
                    ):
                        title = f"{DEFAULT_TITLE} ({port})"
                    return self.async_update_reload_and_abort(
                        entry, data_updates={CONF_PORT: port}, title=title
                    )

        port_list = await self._async_port_list(old_port)
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_PORT, default=old_port): vol.In(port_list),
                    vol.Optional("manual_port"): str,
                    vol.Optional("force", default=False): bool,
                }
            ),
            description_placeholders={"port": old_port},
            errors=errors,
        )

    async def async_step_manual_port(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Handle manual port entry."""
        errors: dict[str, str] = {}
        if user_input is not None:
            if result := await self._async_try_create(user_input[CONF_PORT].strip()):
                return result
            errors["base"] = "cannot_connect"

        return self.async_show_form(
            step_id="manual_port",
            data_schema=vol.Schema({vol.Required(CONF_PORT): str}),
            errors=errors,
        )

    def _test_serial_port(self, port: str) -> None:
        """Test if the serial port can be opened."""
        with serialx.serial_for_url(port, 57600, timeout=1):
            pass


class RFLinkOptionsFlowHandler(ManageFlowMixin, config_entries.OptionsFlow):
    """Manage the RF devices of a gateway."""

    def __init__(self) -> None:
        self.options: dict[str, Any] = {}
        self._temp_device_id: str | None = None
        self._temp_name: str | None = None
        self._edit_key: str = OPT_SWITCHES
        self._edit_button: str = ""
        self._monitor: dict[str, Any] = {
            "level": LEVEL_DECODED,
            "raw_mode": "off",
            "filter": "",
        }
        self._monitor_debug = False
        self._selected: dict[str, Any] | None = None
        self._command_prefill: str | None = None
        # Remote learning: target device, history mark, captured signal.
        self._remote_target = "new"
        self._remote_device_name = ""
        self._remote_mark = 0
        self._remote_capture: dict[str, Any] | None = None
        self._remote_added: list[str] = []
        self._decode_bits: int | None = None
        self._decoded_id: str | None = None
        self._backup: dict[str, Any] = {}
        self._backup_mode = "merge"
        self._backup_settings = True
        self._backup_error = ""
        self._decode_best: Any = None
        # seq -> bits of the other captures decoded like the selected one.
        self._compare_bits: dict[str, tuple[str, float]] = {}
        self._compare_selection: list[str] = []
        self._compare_refs: dict[str, float | None] = {}
        self._esp_code = ""
        self._esp_name = ""
        self._esp_source = ""
        # RFLink command equivalent to the ESPHome code (decoded EV1527).
        self._esp_command: str | None = None
        # Transmitter chosen for the device being created.
        self._temp_tx_via = TX_RFLINK

    # ------------------------------------------------------- transmitter

    def _via_choices(self, command: str | None, code: str | None) -> dict[str, str]:
        """Transmitters able to send a signal (RFLink command / ESPHome code)."""
        choices: dict[str, str] = {}
        if command:
            choices[TX_RFLINK] = self._txt("RFLink gateway", "Passerelle RFLink")
        if code or can_send_by_esphome(command):
            choices[TRANSPORT_ESPHOME] = self._txt(
                "ESPHome transmitter (ESP)", "Émetteur ESPHome (ESP)"
            )
        return choices

    def _via_field(
        self, choices: dict[str, str], default: str | None = None
    ) -> dict[Any, Any]:
        """Optional "Transmit with" field, shown when there is a choice."""
        if len(choices) < 2:
            return {}
        if default not in choices:
            default = next(iter(choices))
        return {vol.Required(CONF_TX_VIA, default=default): vol.In(choices)}

    def _via_error(self, via: str, command: str | None, code: str | None) -> str | None:
        """Error key if the signal cannot be sent with ``via``."""
        if via == TRANSPORT_ESPHOME:
            if not self._esphome_action():
                return "esp_not_configured"
            if not code and not can_send_by_esphome(command):
                return "esp_not_encodable"
        elif not command:
            return "rflink_not_possible"
        return None

    @staticmethod
    def _signal_config(command: str | None, code: str | None, via: str) -> dict:
        """Button keys storing a signal and its transmitter."""
        if via == TRANSPORT_ESPHOME:
            if code:
                config: dict[str, Any] = {"transport": TRANSPORT_ESPHOME, "code": code}
                if command:  # presses of the real remote stay recognised
                    config["command"] = command
                return config
            return {"command": command, CONF_TX_VIA: TRANSPORT_ESPHOME}
        return {"command": command}

    def _tx_choices_static(self) -> dict[str, str]:
        return {
            TX_RFLINK: self._txt("RFLink gateway", "Passerelle RFLink"),
            TRANSPORT_ESPHOME: self._txt(
                "ESPHome transmitter (ESP)",
                "Émetteur ESPHome (ESP)",
            ),
        }

    def _with_tx_via(self, config: Any) -> Any:
        """Device config carrying the transmitter chosen at creation."""
        if self._temp_tx_via != TRANSPORT_ESPHOME:
            return config
        new = dict(config) if isinstance(config, dict) else {"name": config}
        new[CONF_TX_VIA] = TRANSPORT_ESPHOME
        return new

    def _device_command(self, device_id: str) -> str | None:
        """Sample command of a ``Protocol_ID_Switch`` device (for the checks)."""
        parts = device_id.split("_")
        if len(parts) != 3:
            return None
        return f"10;{parts[0]};{parts[1]};{parts[2]};ON;"

    def _load_options(self) -> None:
        if self.options:
            return
        self.options = dict(self.config_entry.options)
        for key in (*DEVICE_OPTION_KEYS, OPT_SETTINGS, OPT_BUTTONS):
            self.options[key] = dict(self.options.get(key, {}))

    def _hub(self):
        runtime = getattr(self.config_entry, "runtime_data", None)
        return getattr(runtime, "hub", None)

    def _configured(self, device_id: str) -> bool:
        """True if the id is used by a device, as primary or additional id."""
        return device_id in id_index(self.options)

    def _recent(self) -> dict[str, dict[str, Any]]:
        hub = self._hub()
        return dict(hub.recent_devices) if hub else {}

    def _fr(self) -> bool:
        return str(self.hass.config.language or "").lower().startswith("fr")

    def _txt(self, en: str, fr: str) -> str:
        """Text for labels built at runtime (not covered by translations)."""
        return fr if self._fr() else en

    def _timing_label(self, details: dict[str, str]) -> str:
        """Timing variants used for a decoding, empty for the standard one."""
        labels = {
            TIMING_RELATIVE: self._txt(
                "each bit compares its own mark and space (distorted durations)",
                "chaque bit compare sa propre impulsion et son silence "
                "(durées déformées)",
            ),
            TIMING_TRIMMED: self._txt(
                "start pulse removed (kept for re-emission)",
                "impulsion de départ retirée (conservée pour la réémission)",
            ),
            TIMING_TAIL: self._txt(
                "last bit read from the final pulse",
                "dernier bit lu sur l'impulsion finale",
            ),
        }
        parts = []
        if label := labels.get(details.get("timing", "")):
            parts.append(label)
        if (factor := details.get("gap_factor", "6")) != "6":
            parts.append(
                self._txt(
                    f"frames split on silences > {factor} T",
                    f"trames séparées sur les silences > {factor} T",
                )
            )
        return " · ".join(parts)

    def _fmt_ts(self, ts: float) -> str:
        """Local time of a timestamp (date added when it is not today)."""
        local = dt_util.as_local(dt_util.utc_from_timestamp(ts))
        if local.date() == dt_util.now().date():
            return local.strftime("%H:%M:%S")
        return local.strftime("%d/%m %H:%M:%S")

    def _describe(self, info: dict[str, Any] | None) -> str | None:
        """Last values plus first / last reception time of a received id."""
        if not info:
            return None
        seen = describe_seen(
            info,
            self._fmt_ts,
            self._txt("first", "1re"),
            self._txt("last", "dern."),
        )
        return f"{describe_fields(info.get('data', {}))} — {seen}"

    def _preview_of(self, device_id: str) -> str:
        text = self._describe(recent_info_for(self._recent(), device_id))
        return text or self._txt("not received recently", "pas reçu récemment")

    def _names(self) -> dict[str, str]:
        """Name of the configured device for every id (primary and aliases)."""
        return {
            any_id: device_config_name(self.options[key][primary], primary)
            for any_id, (key, primary) in id_index(self.options).items()
        }

    def _save(self) -> config_entries.ConfigFlowResult:
        return self.async_create_entry(title="", data=self.options)

    # ------------------------------------------------------------------ menu

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        self._load_options()
        return self.async_show_menu(
            step_id="init",
            menu_options=[
                "manage",
                "add_learned",
                "add_manual",
                "remote",
                "edit",
                "modify",
                "remove",
                "monitor",
                "activity",
                "settings",
                "backup",
            ],
        )

    # -------------------------------------------------------- radio activity

    async def async_step_activity(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Radio activity of the last hour and the most active unknown emitters."""
        hub = self._hub()
        if hub is None:
            return self.async_abort(reason="not_loaded")
        if user_input is not None and user_input.get("close"):
            return await self.async_step_init()

        summary = hub.activity.summary()
        count, talkers = hub.activity.talkers(limit=15)
        level_labels = {
            "low": self._txt("low", "faible"),
            "moderate": self._txt("moderate", "modérée"),
            "high": self._txt("high", "élevée"),
            "saturated": self._txt("saturated", "saturée"),
            "excessive": self._txt("excessive", "excessive"),
        }
        icons = {"low": "🟢", "moderate": "🟡", "high": "🟠", "excessive": "🔴"}
        lines = []
        for row in talkers:
            kind = f" · {row['type']}" if row.get("type") else ""
            lines.append(
                f"{icons.get(str(row['level']), '')} **{row['id']}**{kind}  \n"
                + self._txt(
                    f"{row['per_hour']}/h ({row['share']} % of the signals) · "
                    f"{level_labels[str(row['level'])]} · last "
                    f"{self._fmt_ts(float(row['last_seen']))}",
                    f"{row['per_hour']}/h ({row['share']} % des signaux) · "
                    f"{level_labels[str(row['level'])]} · dernier "
                    f"{self._fmt_ts(float(row['last_seen']))}",
                )
            )
        if not lines:
            lines.append(
                self._txt(
                    "No unknown emitter heard yet.",
                    "Aucun émetteur inconnu entendu pour l'instant.",
                )
            )
        undecoded = (
            str(summary["raw"])
            if hub.debug_mode is not None
            else self._txt(
                "not counted (pulse mode off)", "non comptés (mode impulsions coupé)"
            )
        )
        overview = self._txt(
            f"Over {summary['window_minutes']} min: **{summary['total']}/h** signals "
            f"({summary['known']}/h from your devices, {summary['other']}/h from "
            f"others, undecoded: {undecoded}) · busiest minute "
            f"{summary['peak_per_minute']} · collision risk "
            f"{summary['collision']} % · saturation "
            f"**{level_labels[saturation_level(summary)]}**",
            f"Sur {summary['window_minutes']} min : **{summary['total']}/h** signaux "
            f"({summary['known']}/h de vos appareils, {summary['other']}/h d'autres "
            f"appareils, non décodés : {undecoded}) · minute la plus chargée "
            f"{summary['peak_per_minute']} · risque de collision "
            f"{summary['collision']} % · saturation "
            f"**{level_labels[saturation_level(summary)]}**",
        )
        return self.async_show_form(
            step_id="activity",
            data_schema=vol.Schema({vol.Optional("close", default=False): bool}),
            description_placeholders={
                "overview": overview,
                "count": str(count),
                "talkers": "\n\n".join(lines),
            },
        )

    # ------------------------------------------------------- signal monitor

    async def async_step_monitor(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Show the signals exchanged with the gateway. Submit to refresh."""
        hub = self._hub()
        if hub is None:
            return self.async_abort(reason="not_loaded")
        errors: dict[str, str] = {}

        if user_input is not None:
            self._monitor = {
                "level": user_input.get("level", LEVEL_DECODED),
                "raw_mode": user_input.get("raw_mode", "off"),
                "filter": user_input.get("filter") or "",
            }
            wanted = (
                self._monitor["raw_mode"]
                if self._monitor["level"] == LEVEL_RAW
                and self._monitor["raw_mode"] != "off"
                else None
            )
            try:
                await hub.async_set_debug_mode(wanted)
            except RFLinkCommandError:
                errors["base"] = "debug_failed"
            self._monitor_debug = self._monitor_debug or hub.debug_mode is not None
            if (selected := user_input.get("line")) and (
                entry := next(
                    (e for e in hub.history if str(e.get("seq")) == selected), None
                )
            ):
                # Copy: the line may leave the history while it is displayed.
                self._selected = dict(entry)
                return await self.async_step_monitor_detail()

        level = self._monitor["level"]
        rows = monitor_rows(
            list(hub.history),
            level,
            self._fmt_ts,
            names=self._names(),
            text_filter=self._monitor["filter"],
            limit=40 if level == LEVEL_DECODED else 25,
        )
        line_options = [
            SelectOptionDict(
                value=str(entry.get("seq")),
                label=text if len(text) <= 150 else text[:149] + "…",
            )
            for entry, text in reversed(rows)  # most recent first
        ]
        debug_labels = {
            None: self._txt("off", "désactivé"),
            "unknown": self._txt(
                "unrecognised signals (RFUDEBUG)", "signaux non reconnus (RFUDEBUG)"
            ),
            "all": self._txt("all signals (RFDEBUG)", "tous les signaux (RFDEBUG)"),
        }
        status = self._txt(
            f"Gateway {'connected' if hub.connected else 'DISCONNECTED'}"
            f" · firmware {hub.firmware or '?'} · raw pulse mode: "
            f"{debug_labels.get(hub.debug_mode)}",
            f"Passerelle {'connectée' if hub.connected else 'DÉCONNECTÉE'}"
            f" · firmware {hub.firmware or '?'} · mode impulsions brutes : "
            f"{debug_labels.get(hub.debug_mode)}",
        )

        schema: dict[Any, Any] = {
            vol.Required("level", default=level): vol.In(
                {
                    LEVEL_DECODED: self._txt(
                        "Decoded (recognised protocols)",
                        "Décodé (protocoles reconnus)",
                    ),
                    LEVEL_RAW: self._txt(
                        "Raw (every line from the gateway)",
                        "Brut (toutes les lignes de la passerelle)",
                    ),
                }
            ),
            vol.Required("raw_mode", default=self._monitor["raw_mode"]): vol.In(
                {
                    "off": self._txt(
                        "No pulse sequences", "Pas de séquences d'impulsions"
                    ),
                    "unknown": debug_labels["unknown"],
                    "all": debug_labels["all"],
                }
            ),
            vol.Optional(
                "filter",
                description={"suggested_value": self._monitor["filter"]},
            ): str,
        }
        if line_options:
            schema[vol.Optional("line")] = SelectSelector(
                SelectSelectorConfig(options=line_options, mode=SelectSelectorMode.LIST)
            )

        return self.async_show_form(
            step_id="monitor",
            data_schema=vol.Schema(schema),
            description_placeholders={
                "status": status,
                "count": str(len(rows)),
                "lines": (
                    ""
                    if rows
                    else self._txt(
                        "*(nothing received yet)*", "*(rien reçu pour l'instant)*"
                    )
                ),
            },
            errors=errors,
        )

    async def async_step_monitor_detail(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Details of the selected line: decoded fields, every pulse, copy."""
        entry = self._selected or {}
        if user_input is not None:
            if user_input.get("action") == "command":
                return await self.async_step_monitor_command()
            if user_input.get("action") == "decode":
                return await self.async_step_monitor_decode()
            if user_input.get("action") == "esp_raw":
                pulses = pulse_values((self._selected or {}).get("fields") or {})
                self._esp_code = esphome_code(raw_capture_frame(pulses))
                self._esp_command = None
                self._esp_name = ""
                self._esp_source = self._txt("raw capture", "capture brute")
                return await self.async_step_esp_button()
            return await self.async_step_monitor()

        raw = entry.get("raw", "")
        fields = entry.get("fields") or {}
        outgoing = entry.get("dir") == "out"
        when = self._fmt_ts(entry["ts"]) if entry.get("ts") else "?"
        direction = (
            self._txt("sent by Home Assistant", "envoyée par Home Assistant")
            if outgoing
            else self._txt("received from the gateway", "reçue de la passerelle")
        )
        header = f"**{when}** · {direction}"
        if entry.get("protocol") and entry.get("kind") == "device":
            header += f" · {entry['protocol']}"
            if name := self._names().get(entry.get("device_id") or ""):
                header += f" [{name}]"

        details = ""
        if fields and entry.get("kind") == "device":
            details = "\n".join(
                f"- `{key}` = `{value}`" for key, value in fields.items()
            )
            details += f"\n\n{describe_fields(fields)}"

        pulses = pulse_values(fields)
        pulses_text = (
            f"{pulse_summary(pulses)}\n\n```\n{format_pulses(pulses)}\n```"
            if pulses
            else ""
        )

        self._command_prefill = (
            raw if outgoing and valid_command(raw) else None
        ) or command_from_packet(entry.get("protocol"), fields)

        actions = {
            "back": self._txt("Back to the monitor", "Retour au moniteur"),
        }
        if pulses and self._esphome_action():
            actions["esp_raw"] = self._txt(
                "Re-emit this capture with ESPHome (button entity)",
                "Réémettre cette capture via ESPHome (entité bouton)",
            )
        if pulses:
            actions["decode"] = self._txt(
                "Try to decode the pulses (EV1527/PT2262, pulse width, distance)",
                "Tenter un décodage des impulsions (EV1527/PT2262, largeur, distance)",
            )
        actions |= {
            "command": self._txt(
                "Create a command to re-emit (button entity)",
                "Créer une commande à réémettre (entité bouton)",
            ),
        }
        return self.async_show_form(
            step_id="monitor_detail",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        "copy", description={"suggested_value": raw}
                    ): TextSelector(TextSelectorConfig(multiline=True)),
                    vol.Required("action", default="back"): vol.In(actions),
                }
            ),
            description_placeholders={
                "header": header,
                "details": details or "-",
                "pulses": pulses_text
                or self._txt(
                    "*No pulse sequence in this line. Enable a pulse mode at "
                    "the raw level to receive them.*",
                    "*Pas de séquence d'impulsions dans cette ligne. Activez un "
                    "mode d'impulsions au niveau brut pour les recevoir.*",
                ),
            },
        )

    async def async_step_monitor_decode(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Decode the selected pulse sequence with several hypotheses."""
        entry = self._selected or {}
        pulses = pulse_values(entry.get("fields") or {})
        expected: int | None = None
        if user_input is not None:
            if user_input.get("action") == "detail":
                return await self.async_step_monitor_detail()
            if user_input.get("action") == "monitor":
                return await self.async_step_monitor()
            if user_input.get("action") == "add_device" and self._decoded_id:
                return await self.async_step_decode_add()
            if user_input.get("action") == "compare" and self._decode_best:
                self._compare_selection = []
                return await self.async_step_monitor_compare()
            if user_input.get("action") == "esp_decoded" and self._decode_best:
                best = self._decode_best
                self._esp_code = esphome_code(encode_result(best))
                self._esp_command = result_command(best)
                self._esp_name = (
                    self._txt(
                        best.details.get("name_en", ""), best.details.get("name_fr", "")
                    )
                    or f"0x{best.hex}"
                )
                self._esp_source = self._txt(
                    f"clean frame rebuilt from 0x{best.hex}",
                    f"trame propre reconstruite depuis 0x{best.hex}",
                )
                return await self.async_step_esp_button()
            if user_input.get("action") == "command" and self._decoded_id:
                _, device, button = self._decoded_id.rsplit("_", 2)
                self._command_prefill = f"10;EV1527;{device};{button};ON;"
                return await self.async_step_monitor_command()
            bits = user_input.get("bits")
            expected = int(bits) if bits else None
            self._decode_bits = expected
        else:
            expected = self._decode_bits

        results = decode(pulses, expected_bits=expected)
        self._decode_best = results[0] if results else None
        self._decoded_id = next(
            (res.details["rflink_id"] for res in results if "rflink_id" in res.details),
            None,
        )
        count, size, gap = frames_summary(pulses)
        summary = self._txt(
            f"{len(pulses)} pulses · {count} frame(s) of {size} pulses",
            f"{len(pulses)} impulsions · {count} trame(s) de {size} impulsions",
        )
        if gap:
            summary += self._txt(
                f", separated by ~{gap:.1f} ms", f", séparées par ~{gap:.1f} ms"
            )

        method_labels = {
            METHOD_EV1527: self._txt(
                "EV1527 / PT2262 (pulse width ~1:3)",
                "EV1527 / PT2262 (largeur d'impulsion ~1:3)",
            ),
            METHOD_ID20_CMD: self._txt(
                "30 bits: 20-bit ID + checked command (pulse width ~1:3)",
                "30 bits : ID 20 bits + commande vérifiée (largeur ~1:3)",
            ),
            METHOD_PWM: self._txt(
                "Pulse width (generic)", "Largeur d'impulsion (générique)"
            ),
            METHOD_PPM: self._txt(
                "Pulse distance (weather sensors...)",
                "Distance entre impulsions (sondes météo...)",
            ),
        }

        def grouped(bits: str) -> str:
            return " ".join(bits[i : i + 4] for i in range(0, len(bits), 4))

        blocks = []
        for rank, res in enumerate(results, 1):
            lines = [
                f"**{rank}. {method_labels[res.method]}** — "
                + self._txt("confidence", "confiance")
                + f" {round(res.confidence * 100)} %",
                f"- {len(res.bits)} bits · T ≈ {res.unit} µs · "
                + self._txt("ratio", "rapport")
                + f" 1:{res.ratio:g} · {res.repeats}/{res.frames} "
                + self._txt("identical frames", "trames identiques"),
                f"- `{grouped(res.bits)}` = `0x{res.hex}`",
            ]
            details = res.details
            if variant := self._timing_label(details):
                lines.append("- " + self._txt("timing", "timing") + f" : {variant}")
            if "ev1527_id" in details:
                line = (
                    f"- EV1527 : ID `{details['ev1527_id']}`, "
                    + self._txt("data", "données")
                    + f" `{details['ev1527_data']}`"
                )
                if "pt2262" in details:
                    line += f" · PT2262 : `{details['pt2262']}`"
                lines.append(line)
            if "id20" in details:
                lines.append(
                    f"- ID `{details['id20']}` · "
                    + self._txt("command", "commande")
                    + f" **{details['command']}** (`{details['command_bits']}`)"
                    + (
                        f" = **{self._txt(details['name_en'], details['name_fr'])}**"
                        if "name_en" in details
                        else ""
                    )
                    + " · "
                    + self._txt("check", "vérification")
                    + f" `{details['check_bits']}` ✓ · "
                    + self._txt("pair", "paire")
                    + f" `{details['pair']}`"
                )
            if rflink_id := details.get("rflink_id"):
                line = (
                    "- " + self._txt("RFLink id", "ID RFLink") + f" : **`{rflink_id}`**"
                )
                if owner := id_index(self.options).get(rflink_id):
                    name = device_config_name(
                        self.options[owner[0]][owner[1]], owner[1]
                    )
                    line += self._txt(
                        f" (already configured: {name})", f" (déjà configuré : {name})"
                    )
                lines.append(line)
            if "inverted_hex" in details:
                lines.append(
                    "- "
                    + self._txt("inverted polarity", "polarité inversée")
                    + f" : `0x{details['inverted_hex']}`"
                )
            blocks.append("\n".join(lines))

        text = "\n\n".join(blocks) or self._txt(
            "**No hypothesis decodes this sequence.** It may be noise, a partial "
            "reception, or another coding (Manchester...). Try again with the "
            "remote close to the gateway, or without a fixed number of bits.",
            "**Aucune hypothèse ne décode cette séquence.** Il peut s'agir de "
            "bruit, d'une réception partielle ou d'un autre codage (Manchester...)"
            ". Réessayez avec la télécommande près de la passerelle, ou sans "
            "nombre de bits imposé.",
        )

        return self.async_show_form(
            step_id="monitor_decode",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        "bits", description={"suggested_value": expected}
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=4, max=128, step=1, mode=NumberSelectorMode.BOX
                        )
                    ),
                    vol.Required("action", default="decode"): vol.In(
                        {
                            "decode": self._txt("Decode again", "Décoder à nouveau"),
                            **self._decode_actions(),
                            "detail": self._txt(
                                "Back to the signal details", "Retour au détail"
                            ),
                            "monitor": self._txt(
                                "Back to the monitor", "Retour au moniteur"
                            ),
                        }
                    ),
                }
            ),
            description_placeholders={"summary": summary, "results": text},
        )

    def _decode_actions(self) -> dict[str, str]:
        """Actions offered for a decoded code."""
        actions: dict[str, str] = {}
        if self._decode_best:
            actions["compare"] = self._txt(
                "Compare with other captures (find the ID, command, checksum...)",
                "Comparer avec d'autres captures (trouver ID, commande, contrôle...)",
            )
        if self._decode_best and self._esphome_action():
            actions["esp_decoded"] = self._txt(
                f"Emit the best result (0x{self._decode_best.hex}) with ESPHome",
                f"Émettre le meilleur résultat (0x{self._decode_best.hex}) via ESPHome",
            )
        if not self._decoded_id:
            return actions
        _, device, button = self._decoded_id.rsplit("_", 2)
        if self._decoded_id not in id_index(self.options):
            actions["add_device"] = self._txt(
                f"Create the device {self._decoded_id}",
                f"Créer l'appareil {self._decoded_id}",
            )
        actions["command"] = self._txt(
            f"Create the command 10;EV1527;{device};{button};ON; (to check)",
            f"Créer la commande 10;EV1527;{device};{button};ON; (à vérifier)",
        )
        return actions

    def _compare_candidates(self) -> dict[str, tuple[str, float]]:
        """Pulse lines of the history decoding like the selected one."""
        best = self._decode_best
        hub = self._hub()
        out: dict[str, tuple[str, float]] = {}
        if best is None or hub is None:
            return out
        selected_seq = str((self._selected or {}).get("seq"))
        for entry in list(hub.history)[-80:]:
            seq = str(entry.get("seq"))
            if seq == selected_seq:
                out[seq] = (best.bits, float(entry.get("ts") or 0))
                continue
            pulses = pulse_values(entry.get("fields") or {})
            if not pulses:
                continue
            results = decode(
                pulses, expected_bits=len(best.bits), methods=(best.method,)
            )
            if results:
                out[seq] = (results[0].bits, float(entry.get("ts") or 0))
        return out

    async def async_step_monitor_compare(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Choose the captures of the same device to compare."""
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input.get("action") == "back":
                return await self.async_step_monitor_decode()
            selection = [s for s in user_input.get("captures", []) if s]
            self._compare_selection = selection
            self._compare_refs = {
                "temperature": user_input.get("temperature"),
                "humidity": user_input.get("humidity"),
            }
            if (
                len(
                    {
                        self._compare_bits[s][0]
                        for s in selection
                        if s in self._compare_bits
                    }
                )
                < 2
            ):
                errors["captures"] = "compare_too_few"
            else:
                return await self.async_step_monitor_analysis()

        self._compare_bits = await self.hass.async_add_executor_job(
            self._compare_candidates
        )
        best_bits = self._decode_best.bits if self._decode_best else ""

        def similar(bits: str) -> bool:
            same = sum(a == b for a, b in zip(bits, best_bits, strict=False))
            return same >= 0.6 * len(best_bits)

        options = []
        for seq, (bits, ts) in sorted(
            self._compare_bits.items(), key=lambda item: -item[1][1]
        ):
            hex_value = f"{int(bits, 2):0{(len(bits) + 3) // 4}X}"
            when = self._fmt_ts(ts) if ts else "?"
            options.append(SelectOptionDict(value=seq, label=f"{when} · 0x{hex_value}"))
        default = self._compare_selection or [
            seq for seq, (bits, _) in self._compare_bits.items() if similar(bits)
        ]
        distinct = len({bits for bits, _ in self._compare_bits.values()})
        return self.async_show_form(
            step_id="monitor_compare",
            data_schema=vol.Schema(
                {
                    vol.Optional("captures", default=default): SelectSelector(
                        SelectSelectorConfig(
                            options=options,
                            multiple=True,
                            mode=SelectSelectorMode.LIST,
                        )
                    ),
                    vol.Optional(
                        "temperature",
                        description={
                            "suggested_value": self._compare_refs.get("temperature")
                        },
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=-40, max=60, step=0.1, mode=NumberSelectorMode.BOX
                        )
                    ),
                    vol.Optional(
                        "humidity",
                        description={
                            "suggested_value": self._compare_refs.get("humidity")
                        },
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=0, max=100, step=1, mode=NumberSelectorMode.BOX
                        )
                    ),
                    vol.Required("action", default="analyse"): vol.In(
                        {
                            "analyse": self._txt("Analyse", "Analyser"),
                            "back": self._txt(
                                "Back to the decoding", "Retour au décodage"
                            ),
                        }
                    ),
                }
            ),
            description_placeholders={
                "count": str(len(options)),
                "distinct": str(distinct),
                "bits": str(len(best_bits)),
            },
            errors=errors,
        )

    async def async_step_monitor_analysis(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Structure found by comparing the selected captures."""
        if user_input is not None:
            action = user_input.get("action")
            if action == "compare":
                return await self.async_step_monitor_compare()
            if action == "decode":
                return await self.async_step_monitor_decode()
            return await self.async_step_monitor()

        captures = [
            self._compare_bits[s]
            for s in self._compare_selection
            if s in self._compare_bits
        ]
        captures.sort(key=lambda item: item[1])
        frames = [bits for bits, _ in captures]
        refs = self._compare_refs
        result = await self.hass.async_add_executor_job(
            analyse, frames, refs.get("temperature"), refs.get("humidity")
        )
        text = self._analysis_text(result, captures)
        return self.async_show_form(
            step_id="monitor_analysis",
            data_schema=vol.Schema(
                {
                    vol.Required("action", default="compare"): vol.In(
                        {
                            "compare": self._txt(
                                "Change the captures or values",
                                "Changer les captures ou les valeurs",
                            ),
                            "decode": self._txt(
                                "Back to the decoding", "Retour au décodage"
                            ),
                            "monitor": self._txt(
                                "Back to the monitor", "Retour au moniteur"
                            ),
                        }
                    ),
                }
            ),
            description_placeholders={"results": text},
        )

    def _checksum_label(self, chk: Any) -> str:
        t = self._txt
        family, _, poly = chk.name.partition(":")
        end = family.endswith("_end")
        family = family.removesuffix("_end")
        width = chk.width
        if family == "sum":
            label = t(
                f"sum of the {width}-bit words", f"somme des mots de {width} bits"
            )
        elif family == "xor":
            label = t(f"XOR of the {width}-bit words", f"XOR des mots de {width} bits")
        elif family == "parity":
            label = t("parity", "parité")
        else:
            label = f"CRC-{width} poly {poly}" + (
                t(" (reflected)", " (réfléchi)") if family.endswith("r") else ""
            )
        if end:
            label += t(", aligned on the end", ", alignés sur la fin")
        if chk.constant:
            label += (
                f" + 0x{chk.constant:X}" if chk.offset else f", XOR 0x{chk.constant:X}"
            )
        return label

    def _analysis_text(
        self, result: Analysis, captures: list[tuple[str, float]]
    ) -> str:
        """Markdown description of a structure analysis."""
        t = self._txt

        def hex_of(bits: str) -> str:
            return f"0x{int(bits, 2):0{(len(bits) + 3) // 4}X}" if bits else ""

        def grouped(text: str) -> str:
            return " ".join(text[i : i + 4] for i in range(0, len(text), 4))

        lines = [
            t(
                f"**{result.frames} captures of {result.length} bits, "
                f"{result.distinct} different codes.**",
                f"**{result.frames} captures de {result.length} bits, "
                f"{result.distinct} codes différents.**",
            ),
            "",
            t(
                "Bit map (`=` never changes, `*` changes):",
                "Carte des bits (`=` ne change jamais, `*` change) :",
            ),
            f"`{grouped(result.mask)}`",
        ]
        warnings = {
            "identical": t(
                "All the captures are identical: press other buttons, or wait "
                "for the sensor value to change, then compare again.",
                "Toutes les captures sont identiques : appuyez sur d'autres "
                "boutons, ou attendez que la valeur du capteur change, puis "
                "comparez à nouveau.",
            ),
            "different_devices": t(
                "Very few bits in common at the start: these captures probably "
                "come from different devices.",
                "Très peu de bits communs au début : ces captures viennent "
                "probablement d'appareils différents.",
            ),
            "few_frames": t(
                "Only two different codes: add captures for more reliable results.",
                "Seulement deux codes différents : ajoutez des captures pour des "
                "résultats plus fiables.",
            ),
            "mixed_lengths": t(
                "Captures of other lengths were ignored.",
                "Les captures d'une autre longueur ont été ignorées.",
            ),
        }
        notes = [warnings[w] for w in result.warnings if w in warnings]
        if notes:
            lines += ["", *[f"⚠️ {n}" for n in notes]]
        if "identical" in result.warnings:
            return "\n".join(lines)

        first = captures[0][0] if captures else ""
        lines += ["", t("**Probable structure**", "**Structure probable**")]
        if result.id_bits:
            ident = first[: result.id_bits]
            lines.append(
                "- "
                + t("identifier (never changes)", "identifiant (ne change jamais)")
                + f" : bits 0–{result.id_bits - 1} = `{grouped(ident)}`"
                + (f" ({hex_of(ident)})" if result.id_bits >= 4 else "")
            )
        for fld in result.fields[1:] if result.id_bits else result.fields:
            kind = (
                t("constant", "constant")
                if fld.constant
                else t(
                    f"changing ({len(set(fld.values))} values)",
                    f"variable ({len(set(fld.values))} valeurs)",
                )
            )
            lines.append(f"- bits {fld.label} : {kind}")

        for rel in result.relations:
            a = f"{rel.first[0]}–{rel.first[1] - 1}"
            b = f"{rel.second[0]}–{rel.second[1] - 1}"
            lines.append(
                "- "
                + (
                    t(
                        f"bits {a} are always the **inverse** of bits {b} "
                        "(check field)",
                        f"les bits {a} sont toujours l'**inverse** des bits {b} "
                        "(champ de vérification)",
                    )
                    if rel.inverted
                    else t(
                        f"bits {a} always **equal** bits {b} (repeated field)",
                        f"les bits {a} sont toujours **égaux** aux bits {b} "
                        "(champ répété)",
                    )
                )
            )
        for chk in result.checksums[:3]:
            name = self._checksum_label(chk)
            lines.append(
                "- "
                + t(
                    f"**checksum** on the last {chk.width} bit(s): {name}, "
                    f"computed from bit {chk.data_start}",
                    f"**somme de contrôle** sur les {chk.width} dernier(s) bit(s) : "
                    f"{name}, calculée à partir du bit {chk.data_start}",
                )
                + f" ({t('chance of coincidence', 'risque de coïncidence')} "
                f"< {max(chk.random_match, 1e-6):.0e})"
            )
        if not result.checksums and result.distinct >= 3:
            lines.append(
                "- "
                + t(
                    "no usual checksum found (sum, XOR, CRC-4/8, parity)",
                    "aucune somme de contrôle usuelle trouvée (somme, XOR, "
                    "CRC-4/8, parité)",
                )
            )
        for cand in result.values:
            kind = (
                t("temperature", "température")
                if cand.kind == "temperature"
                else t("humidity", "humidité")
            )
            unit = " °C" if cand.kind == "temperature" else " %"
            values = ", ".join(f"{v:g}" for v in cand.values)
            lines.append(
                f"- **{kind}** ? bits {cand.start}–{cand.end - 1} "
                f"({cand.encoding}) : {values}{unit}"
            )
        refs = self._compare_refs
        if refs.get("temperature") is None and refs.get("humidity") is None:
            lines.append(
                "- "
                + t(
                    "For a sensor, enter the temperature/humidity it displays "
                    "to look for them in the bits.",
                    "Pour une sonde, indiquez la température/humidité affichée "
                    "pour les chercher dans les bits.",
                )
            )
        elif not result.values:
            lines.append(
                "- "
                + t(
                    "the values entered were not found in the bits",
                    "les valeurs indiquées n'ont pas été trouvées dans les bits",
                )
            )

        # Codes seen, with what changes.
        changing = [f for f in result.fields if not f.constant]
        lines += ["", t("**Codes compared**", "**Codes comparés**")]
        seen: dict[str, int] = {}
        for bits, _ in captures:
            seen[bits] = seen.get(bits, 0) + 1
        for bits, count in list(seen.items())[:20]:
            parts = " ".join(bits[f.start : f.end] for f in changing)
            lines.append(
                f"- `{hex_of(bits)}` · {t('changing bits', 'bits variables')} "
                f"`{parts}`" + (f" ×{count}" if count > 1 else "")
            )
        return "\n".join(lines)

    async def async_step_decode_add(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Create a device with the RFLink id found by the decoder."""
        device_id = self._decoded_id or ""
        errors: dict[str, str] = {}
        if user_input is not None:
            name = (user_input.get("name") or "").strip()
            if self._configured(device_id):
                errors["base"] = "already_configured"
            elif not name:
                errors["name"] = "missing_name"
            else:
                self._temp_device_id = device_id
                self._temp_name = name
                return await self._async_route_type(user_input["device_type"])

        return self.async_show_form(
            step_id="decode_add",
            data_schema=vol.Schema(
                {
                    vol.Required("name"): str,
                    vol.Required("device_type", default="Switch"): vol.In(
                        ["Switch", "Binary Sensor", "Light", "Cover", "Event"]
                    ),
                }
            ),
            description_placeholders={"device_id": device_id},
            errors=errors,
        )

    async def async_step_esp_button(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Create a button emitting the selected frame with ESPHome."""
        errors: dict[str, str] = {}
        choices = self._command_devices()
        result_text = ""
        values = {"name": self._esp_name, "device": "new", "device_name": ""}
        via_choices = self._via_choices(self._esp_command, self._esp_code)
        via = TRANSPORT_ESPHOME

        if user_input is not None:
            values = {
                "name": (user_input.get("name") or "").strip(),
                "device": user_input.get("device", "new"),
                "device_name": (user_input.get("device_name") or "").strip(),
            }
            via = user_input.get(CONF_TX_VIA, via)
            signal = self._signal_config(self._esp_command, self._esp_code, via)
            if via != TRANSPORT_ESPHOME and not self._esp_command:
                errors[CONF_TX_VIA] = "rflink_not_possible"
            elif user_input.get("test"):
                result_text = await self._async_remote_test(signal)
                if result_text.startswith("✅"):
                    result_text = self._txt(
                        "✅ Sent. Did the device react? Submit again without "
                        "*Test* to create the button.",
                        "✅ Envoyé. L'appareil a-t-il réagi ? Validez à nouveau "
                        "sans cocher *Tester* pour créer le bouton.",
                    )
            else:
                if not values["name"]:
                    errors["name"] = "missing_name"
                if values["device"] == "new" and not values["device_name"]:
                    errors["device_name"] = "missing_name"
                if not errors:
                    button_id = uuid.uuid4().hex[:10]
                    config: dict[str, Any] = {"name": values["name"]} | signal
                    self._attach_button(
                        button_id, config, values["device"], values["device_name"]
                    )
                    return self._save()

        count = self._esp_code.count(",") + 1 if self._esp_code else 0
        preview = (
            self._esp_code
            if len(self._esp_code) <= 400
            else (self._esp_code[:399] + "…")
        )
        return self.async_show_form(
            step_id="esp_button",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "name", description={"suggested_value": values["name"]}
                    ): str,
                    **self._via_field(via_choices, via),
                    vol.Required("device", default=values["device"]): vol.In(choices),
                    vol.Optional(
                        "device_name",
                        description={"suggested_value": values["device_name"]},
                    ): str,
                    vol.Optional("test", default=False): bool,
                }
            ),
            description_placeholders={
                "action": self._esphome_action() or "-",
                "source": self._esp_source,
                "count": str(count),
                "code": f"```\n{preview}\n```",
                "result": result_text,
            },
            errors=errors,
        )

    def _attach_button(
        self, button_id: str, config: dict[str, Any], target: str, device_name: str
    ) -> str:
        """Store a button on its device; return the target for the next ones.

        ``target``: ``new`` (virtual remote named ``device_name``),
        ``remote|<device id>|<name>`` (existing virtual remote) or
        ``dev|<device id>`` (configured device, any protocol).
        """
        if target == "new":
            device_id = f"remote_{button_id}"
            config["device_id"] = device_id
            config["device_name"] = device_name
            target = f"remote|{device_id}|{device_name}"
        elif target.startswith("remote|"):
            _, device_id, remote_name = target.split("|", 2)
            config["device_id"] = device_id
            config["device_name"] = remote_name
            # Same repetitions as the other buttons of the remote.
            for sibling in self._remote_buttons(device_id):
                if sibling is config:
                    continue
                for key in (CONF_TX_REPEATS, CONF_TX_ESP_REPEATS):
                    if key in sibling:
                        config[key] = sibling[key]
                    else:
                        config.pop(key, None)
                break
        else:
            config["device_id"] = target.split("|", 1)[1]
            # A configured device has its own repetitions.
            config.pop(CONF_TX_REPEATS, None)
            config.pop(CONF_TX_ESP_REPEATS, None)
        self.options[OPT_BUTTONS][button_id] = config
        return target

    def _attach_choices(self) -> dict[str, str]:
        """Create a device, or add a button to an existing one."""
        choices = {"none": self._txt("No: create a device", "Non : créer un appareil")}
        for target, label in self._command_devices().items():
            if target != "new":
                choices[target] = self._txt(f"Button of {label}", f"Bouton de {label}")
        return choices

    def _device_buttons(self, target: str) -> list[dict[str, Any]]:
        """Buttons already attached to the device of a target."""
        if target == "new" or "|" not in target:
            return []
        device_id = target.split("|")[1]
        return [
            cfg
            for button_id, cfg in self.options[OPT_BUTTONS].items()
            if isinstance(cfg, dict)
            and (cfg.get("device_id") or f"remote_{button_id}") == device_id
        ]

    def _command_devices(self) -> dict[str, str]:
        """Devices a command button can be attached to."""
        choices = {"new": self._txt("New device", "Nouvel appareil")}
        for key in DEVICE_OPTION_KEYS:
            for dev_id, config in self.options[key].items():
                choices[f"dev|{dev_id}"] = (
                    f"{device_config_name(config, dev_id)}"
                    f" ({LABEL_BY_KEY[key]}, {dev_id})"
                )
        for button_id, cfg in self.options[OPT_BUTTONS].items():
            if isinstance(cfg, dict) and cfg.get("device_name"):
                device_id = cfg.get("device_id") or f"remote_{button_id}"
                choices[f"remote|{device_id}|{cfg['device_name']}"] = self._txt(
                    f"{cfg['device_name']} (virtual remote)",
                    f"{cfg['device_name']} (télécommande virtuelle)",
                )
        return choices

    # ------------------------------------------------- remote learning mode

    async def async_step_remote(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Choose the device that receives the learned buttons."""
        errors: dict[str, str] = {}
        if user_input is not None:
            target = user_input.get("device", "new")
            device_name = (user_input.get("device_name") or "").strip()
            if target == "new" and not device_name:
                errors["device_name"] = "missing_name"
            else:
                self._remote_target = target
                self._remote_device_name = device_name
                self._remote_added = []
                return await self.async_step_remote_listen()

        return self.async_show_form(
            step_id="remote",
            data_schema=vol.Schema(
                {
                    vol.Required("device", default="new"): vol.In(
                        self._command_devices()
                    ),
                    vol.Optional("device_name"): str,
                }
            ),
            errors=errors,
        )

    def _history_mark(self) -> int:
        hub = self._hub()
        if hub is None or not hub.history:
            return 0
        return int(hub.history[-1].get("seq") or 0)

    def _remote_candidate(self) -> dict[str, Any] | str:
        """Signal received since the mark, or an error key.

        A command decoded by RFLink is preferred (re-emitted by the gateway);
        otherwise raw pulses are decoded and re-emitted by ESPHome.
        """
        hub = self._hub()
        entries = [
            e
            for e in (list(hub.history) if hub else [])
            if int(e.get("seq") or 0) > self._remote_mark and e.get("dir") != "out"
        ]
        commands: dict[str, int] = {}
        labels: dict[str, tuple[str, str]] = {}
        for entry in entries:
            fields = entry.get("fields") or {}
            if entry.get("kind") != "device":
                continue
            if command := command_from_packet(entry.get("protocol"), fields):
                commands[command] = commands.get(command, 0) + 1
                labels[command] = (entry.get("device_id") or "", fields.get("CMD", ""))
        if commands:
            command = max(commands, key=lambda c: commands[c])
            device_id, cmd = labels[command]
            return {
                "transport": "rflink",
                "command": command,
                "code": None,
                "label": f"{device_id} {cmd}".strip(),
                "name": cmd.capitalize() if cmd else device_id,
                "repeats": commands[command],
            }
        best = None
        for entry in entries:
            pulses = pulse_values(entry.get("fields") or {})
            if not pulses:
                continue
            for result in decode(pulses)[:1]:
                if best is None or result.confidence > best.confidence:
                    best = result
        if best is None or best.confidence < 0.5:
            return "nothing_received"
        command = result_command(best)
        if not self._esphome_action() and not command:
            return "esp_needed"
        name = (
            self._txt(best.details.get("name_en", ""), best.details.get("name_fr", ""))
            or best.details.get("rflink_id")
            or f"0x{best.hex}"
        )
        ident = best.details.get("id20") or best.details.get("ev1527_id") or ""
        has_esp = bool(self._esphome_action())
        return {
            "transport": TRANSPORT_ESPHOME if has_esp else TX_RFLINK,
            "code": esphome_code(encode_result(best)) if has_esp else None,
            "command": command,
            "label": f"{len(best.bits)} bits 0x{best.hex}"
            + (f" (ID {ident})" if ident else ""),
            "name": name,
            "repeats": best.repeats,
        }

    async def async_step_remote_listen(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Press a button of the real remote, then submit."""
        errors: dict[str, str] = {}
        hub = self._hub()
        if user_input is not None:
            if user_input.get("action") == "finish":
                return await self._async_remote_finish()
            found = self._remote_candidate()
            if isinstance(found, str):
                errors["base"] = found
            else:
                self._remote_capture = found
                return await self.async_step_remote_button()
        else:
            self._remote_mark = self._history_mark()
            # Signals RFLink does not decode are only seen with raw pulses:
            # enable them for the learning session (switched off at the end,
            # and automatically after a while anyway).
            if hub is not None and self._esphome_action() and hub.debug_mode is None:
                try:
                    await hub.async_set_debug_mode("unknown")
                except RFLinkCommandError:
                    pass
                else:
                    self._monitor_debug = True

        existing = [
            cfg.get("name", "?") for cfg in self._device_buttons(self._remote_target)
        ]
        device = (
            self._remote_device_name
            if self._remote_target == "new"
            else self._command_devices().get(self._remote_target, "")
        )
        return self.async_show_form(
            step_id="remote_listen",
            data_schema=vol.Schema(
                {
                    vol.Required("action", default="listen"): vol.In(
                        {
                            "listen": self._txt(
                                "I pressed the button: look for it",
                                "J'ai appuyé sur le bouton : le chercher",
                            ),
                            "finish": self._txt("Finish", "Terminer"),
                        }
                    ),
                }
            ),
            description_placeholders={
                "device": device or "-",
                "buttons": ", ".join(existing) or "-",
                "pulses": (
                    self._txt(
                        "on (signals RFLink does not decode are captured too)",
                        "activées (les signaux non décodés par RFLink sont aussi "
                        "captés)",
                    )
                    if hub is not None and hub.debug_mode
                    else self._txt(
                        "off (only signals decoded by RFLink; configure the ESPHome "
                        "transmitter to learn the others)",
                        "désactivées (seulement les signaux décodés par RFLink ; "
                        "configurez l'émetteur ESPHome pour apprendre les autres)",
                    )
                ),
            },
            errors=errors,
        )

    async def async_step_remote_button(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Name the captured button, test it, store it."""
        capture = self._remote_capture or {}
        errors: dict[str, str] = {}
        result_text = ""
        name = capture.get("name", "")
        via_choices = self._via_choices(capture.get("command"), capture.get("code"))
        via = capture.get("via") or capture.get("transport", TX_RFLINK)
        if user_input is not None:
            name = (user_input.get("name") or "").strip()
            action = user_input.get("action", "save_next")
            via = user_input.get(CONF_TX_VIA, via)
            capture["via"] = via
            signal = self._signal_config(
                capture.get("command"), capture.get("code"), via
            )
            if action == "retry":
                return await self.async_step_remote_listen()
            if error := self._via_error(
                via, capture.get("command"), capture.get("code")
            ):
                errors[CONF_TX_VIA] = error
            elif action == "test":
                result_text = await self._async_remote_test(signal)
            elif not name:
                errors["name"] = "missing_name"
            else:
                button_id = uuid.uuid4().hex[:10]
                config: dict[str, Any] = {"name": name} | signal
                self._remote_target = self._attach_button(
                    button_id, config, self._remote_target, self._remote_device_name
                )
                self._remote_added.append(name)
                # Saved now: closing the window keeps the buttons learned so far.
                self.hass.config_entries.async_update_entry(
                    self.config_entry, options=copy.deepcopy(self.options)
                )
                if action == "save_finish":
                    return await self._async_remote_finish()
                return await self.async_step_remote_listen()

        same = [
            cfg.get("name", "?")
            for cfg in self._device_buttons(self._remote_target)
            if cfg.get("command") == capture.get("command")
            and cfg.get("code") == capture.get("code")
        ]
        via_text = (
            self._txt(
                f"RFLink command `{capture.get('command')}`",
                f"commande RFLink `{capture.get('command')}`",
            )
            if capture.get("command")
            else self._txt("raw ESPHome code", "code brut ESPHome")
        )
        if len(via_choices) > 1:
            via_text += self._txt(
                " — can be sent by the RFLink gateway or the ESP: choose below",
                " — émission possible par la passerelle RFLink ou par l'ESP : "
                "choisissez ci-dessous",
            )
        warning = (
            self._txt(
                f"⚠️ This device already has this signal: {', '.join(same)}.",
                f"⚠️ Cet appareil a déjà ce signal : {', '.join(same)}.",
            )
            if same
            else ""
        )
        return self.async_show_form(
            step_id="remote_button",
            data_schema=vol.Schema(
                {
                    vol.Required("name", description={"suggested_value": name}): str,
                    **self._via_field(via_choices, via),
                    vol.Required("action", default="save_next"): vol.In(
                        {
                            "save_next": self._txt(
                                "Save and learn the next button",
                                "Enregistrer et apprendre le bouton suivant",
                            ),
                            "save_finish": self._txt(
                                "Save and finish", "Enregistrer et terminer"
                            ),
                            "test": self._txt(
                                "Test (send now, without saving)",
                                "Tester (émettre maintenant, sans enregistrer)",
                            ),
                            "retry": self._txt(
                                "Not this one: listen again",
                                "Pas celui-ci : écouter à nouveau",
                            ),
                        }
                    ),
                }
            ),
            description_placeholders={
                "signal": capture.get("label", "?"),
                "via": via_text,
                "repeats": str(capture.get("repeats", 1)),
                "warning": warning,
                "result": result_text,
            },
            errors=errors,
        )

    async def _async_remote_test(self, capture: dict[str, Any]) -> str:
        try:
            if capture.get("transport") == TRANSPORT_ESPHOME:
                await async_send_esphome(
                    self.hass, self.options[OPT_SETTINGS], capture["code"]
                )
            else:
                hub = self._hub()
                if hub is None:
                    raise HomeAssistantError("RFLink not connected")
                await async_send_command(
                    self.hass,
                    hub,
                    self.options,
                    capture["command"],
                    capture.get(CONF_TX_VIA) or TX_RFLINK,
                )
        except (HomeAssistantError, RFLinkCommandError) as err:
            return f"❌ {err}"
        return self._txt(
            "✅ Sent. Did the device react?", "✅ Envoyé. L'appareil a-t-il réagi ?"
        )

    async def _async_remote_finish(self) -> config_entries.ConfigFlowResult:
        hub = self._hub()
        if self._monitor_debug and hub is not None and hub.debug_mode is not None:
            try:
                await hub.async_disable_debug()
            except RFLinkCommandError:
                pass
        return self._save()

    async def async_step_monitor_command(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Store the signal as a command sent by a button entity."""
        errors: dict[str, str] = {}
        choices = self._command_devices()

        if user_input is not None:
            command = (user_input.get("command") or "").strip()
            name = (user_input.get("name") or "").strip()
            target = user_input.get("device", "new")
            device_name = (user_input.get("device_name") or "").strip()
            if not valid_command(command):
                errors["command"] = "invalid_command"
            if not name:
                errors["name"] = "missing_name"
            if target == "new" and not device_name:
                errors["device_name"] = "missing_name"
            if not errors:
                button_id = uuid.uuid4().hex[:10]
                config: dict[str, Any] = {"name": name, "command": command}
                self._attach_button(button_id, config, target, device_name)
                return self._save()

        prefill = self._command_prefill or ""
        default_name = " ".join(prefill.strip(";").split(";")[1:]) if prefill else ""
        return self.async_show_form(
            step_id="monitor_command",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "command", description={"suggested_value": prefill}
                    ): str,
                    vol.Required(
                        "name", description={"suggested_value": default_name}
                    ): str,
                    vol.Required("device", default="new"): vol.In(choices),
                    vol.Optional("device_name"): str,
                }
            ),
            description_placeholders={
                "note": (
                    ""
                    if prefill
                    else self._txt(
                        "**This signal cannot be turned into a command automatically**"
                        " (sensor values or raw pulses: the standard RFLink firmware "
                        "cannot re-emit raw pulses). Type a `10;...;` command if you "
                        "know it.",
                        "**Ce signal ne peut pas être converti automatiquement en "
                        "commande** (valeurs de capteur ou impulsions brutes : le "
                        "firmware RFLink standard ne sait pas réémettre des impulsions"
                        " brutes). Saisissez une commande `10;...;` si vous la "
                        "connaissez.",
                    )
                ),
            },
            errors=errors,
        )

    @callback
    def async_remove(self) -> None:
        """Flow closed: switch the gateway debug mode off if we enabled it."""
        hub = self._hub()
        if self._monitor_debug and hub is not None and hub.debug_mode is not None:
            self.hass.async_create_background_task(
                hub.async_disable_debug(), "rflink_ui monitor debug off"
            )

    # ------------------------------------------------------- backup/restore

    def _backup_dir(self) -> str:
        return self.hass.config.path(BACKUP_DIR)

    async def async_step_backup(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        return self.async_show_menu(
            step_id="backup",
            menu_options=["backup_export", "backup_import", "backup_undo"],
        )

    async def async_step_backup_export(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Write the configuration to a JSON file and show it for copy."""
        if user_input is not None:
            return self.async_abort(reason="backup_done")

        now = dt_util.now()
        document = build_backup(
            self.options,
            self.config_entry.title,
            self.config_entry.data.get(CONF_PORT, ""),
            now.isoformat(timespec="seconds"),
        )
        text = dumps(document)
        name = f"rf433link_{slugify(self.config_entry.title)}_{now:%Y%m%d-%H%M%S}.json"
        try:
            written = await self.hass.async_add_executor_job(
                write_backup_file, self._backup_dir(), name, text
            )
        except OSError as err:
            written = self._txt(f"not written ({err})", f"non écrit ({err})")

        counts = ", ".join(
            f"{n} {LABEL_BY_KEY.get(k, k)}"
            for k, n in summary(document["options"]).items()
        )
        return self.async_show_form(
            step_id="backup_export",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        "backup", description={"suggested_value": text}
                    ): TextSelector(TextSelectorConfig(multiline=True)),
                }
            ),
            description_placeholders={
                "path": written,
                "counts": counts or "-",
            },
        )

    def _backup_files(self) -> list[str]:
        folder = self._backup_dir()
        if not os.path.isdir(folder):
            return []
        files = [f for f in os.listdir(folder) if f.endswith(".json")]
        return sorted(
            files, key=lambda f: os.path.getmtime(os.path.join(folder, f)), reverse=True
        )

    async def async_step_backup_import(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Choose a backup (file or pasted text) and how to restore it."""
        errors: dict[str, str] = {}
        files = await self.hass.async_add_executor_job(self._backup_files)
        if user_input is not None:
            text = (user_input.get("text") or "").strip()
            source = user_input.get("file", "")
            try:
                if not text and source:
                    path = os.path.join(self._backup_dir(), os.path.basename(source))
                    text = await self.hass.async_add_executor_job(
                        read_backup_file, path
                    )
                if not text:
                    errors["base"] = "backup_missing"
                else:
                    self._backup = parse_backup(text)
                    self._backup_mode = user_input.get("mode", "merge")
                    self._backup_settings = bool(user_input.get("settings", True))
                    return await self.async_step_backup_confirm()
            except (BackupError, OSError) as err:
                errors["base"] = "backup_invalid"
                self._backup_error = str(err)

        file_options = {
            "": self._txt("(none, paste below)", "(aucun, coller ci-dessous)")
        }
        file_options |= {f: f for f in files}
        return self.async_show_form(
            step_id="backup_import",
            data_schema=vol.Schema(
                {
                    vol.Optional("file", default=files[0] if files else ""): vol.In(
                        file_options
                    ),
                    vol.Optional("text"): TextSelector(
                        TextSelectorConfig(multiline=True)
                    ),
                    vol.Required("mode", default="merge"): vol.In(
                        {
                            "merge": self._txt(
                                "Add the missing devices (keep the current ones)",
                                "Ajouter les appareils manquants (garder les actuels)",
                            ),
                            "overwrite": self._txt(
                                "Add and update with the backup values",
                                "Ajouter et mettre à jour avec la sauvegarde",
                            ),
                            "replace": self._txt(
                                "Replace all devices by the backup",
                                "Remplacer tous les appareils par la sauvegarde",
                            ),
                        }
                    ),
                    vol.Optional("settings", default=True): bool,
                }
            ),
            description_placeholders={
                "folder": self._backup_dir(),
                "error": self._backup_error,
            },
            errors=errors,
        )

    async def async_step_backup_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Preview what the restore changes, then apply it."""
        imported = self._backup["options"]
        merged, report = merge_options(
            self.options,
            imported,
            replace=self._backup_mode == "replace",
            overwrite=self._backup_mode == "overwrite",
            include_settings=self._backup_settings,
        )
        if user_input is not None:
            if not user_input.get("confirm"):
                return self.async_abort(reason="backup_cancelled")
            self.options = merged
            return self._save()

        removed = [
            item
            for key in (*DEVICE_OPTION_KEYS, OPT_BUTTONS)
            for item in self.options.get(key, {})
            if item not in merged.get(key, {})
        ]

        def listing(ids: list[str]) -> str:
            if not ids:
                return "-"
            text = ", ".join(f"`{i}`" for i in ids[:30])
            return text + (f" (+{len(ids) - 30})" if len(ids) > 30 else "")

        gateway = self._backup.get("gateway", {})
        return self.async_show_form(
            step_id="backup_confirm",
            data_schema=vol.Schema({vol.Required("confirm", default=False): bool}),
            description_placeholders={
                "source": f"{gateway.get('title', '?')}",
                "added": listing(report["added"]),
                "updated": listing(report["updated"]),
                "skipped": listing(report["skipped"]),
                "removed": listing(removed),
            },
        )

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Gateway wide settings."""
        errors: dict[str, str] = {}
        if user_input is not None:
            action = (user_input.get(CONF_ESPHOME_ACTION) or "").strip()
            if action and (
                "." not in action
                or not self.hass.services.has_service(*action.split(".", 1))
            ):
                errors[CONF_ESPHOME_ACTION] = "esphome_action_unknown"
            else:
                settings = {
                    CONF_REPEATS: int(user_input[CONF_REPEATS]),
                    CONF_ALERT_AFTER: int(
                        user_input.get(CONF_ALERT_AFTER, DEFAULT_ALERT_AFTER)
                    ),
                }
                if action:
                    settings[CONF_ESPHOME_ACTION] = action
                settings[CONF_ESP_REPEATS] = int(
                    user_input.get(CONF_ESP_REPEATS, DEFAULT_ESP_REPEATS)
                )
                settings[CONF_ESP_GAP] = int(
                    user_input.get(CONF_ESP_GAP, DEFAULT_ESP_GAP)
                )
                self.options[OPT_SETTINGS] = settings
                return self._save()

        current = self.options[OPT_SETTINGS].get(CONF_REPEATS, DEFAULT_REPEATS)
        # Offer the ESPHome actions that look like raw transmitters.
        candidates = sorted(
            f"esphome.{name}"
            for name in self.hass.services.async_services().get("esphome", {})
            if "send" in name or "transmit" in name or "raw" in name
        )
        return self.async_show_form(
            step_id="settings",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_REPEATS, default=current): vol.All(
                        vol.Coerce(int), vol.Range(min=1, max=10)
                    ),
                    vol.Required(
                        CONF_ALERT_AFTER,
                        default=self.options[OPT_SETTINGS].get(
                            CONF_ALERT_AFTER, DEFAULT_ALERT_AFTER
                        ),
                    ): vol.All(vol.Coerce(int), vol.Range(min=0, max=1440)),
                    vol.Optional(
                        CONF_ESPHOME_ACTION,
                        description={"suggested_value": self._esphome_action()},
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=candidates,
                            custom_value=True,
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Required(
                        CONF_ESP_REPEATS,
                        default=self.options[OPT_SETTINGS].get(
                            CONF_ESP_REPEATS, DEFAULT_ESP_REPEATS
                        ),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=1, max=20, step=1, mode=NumberSelectorMode.BOX
                        )
                    ),
                    vol.Required(
                        CONF_ESP_GAP,
                        default=self.options[OPT_SETTINGS].get(
                            CONF_ESP_GAP, DEFAULT_ESP_GAP
                        ),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=1000,
                            max=100000,
                            step=10,
                            unit_of_measurement="µs",
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                }
            ),
            description_placeholders={
                "candidates": ", ".join(candidates) or "-",
            },
            errors=errors,
        )

    def _esphome_action(self) -> str | None:
        return self.options[OPT_SETTINGS].get(CONF_ESPHOME_ACTION)

    # ------------------------------------------------------- learning mode

    async def async_step_add_learned(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Add a recently seen device."""
        errors: dict[str, str] = {}
        hub = self._hub()
        recent = hub.recent_devices if hub else {}

        if user_input is not None:
            selection = user_input.get("device_id")
            if selection == "clear":
                if hub:
                    hub.recent_devices.clear()
            elif selection != "refresh" and selection in recent:
                name = (user_input.get("name") or "").strip()
                self._temp_device_id = selection
                self._temp_name = name
                info = recent[selection]
                attach = user_input.get("attach", "none")
                if attach != "none":
                    # A button sending this command, on an existing device
                    # (any protocol: mixed virtual remote).
                    command = command_from_packet(
                        info.get("protocol"), info.get("data") or {}
                    )
                    via = user_input.get(CONF_TX_VIA, TX_RFLINK)
                    if not command:
                        errors["attach"] = "not_a_command"
                    elif not name:
                        errors["name"] = "missing_name"
                    elif error := self._via_error(via, command, None):
                        errors[CONF_TX_VIA] = error
                    else:
                        self._attach_button(
                            uuid.uuid4().hex[:10],
                            {"name": name} | self._signal_config(command, None, via),
                            attach,
                            "",
                        )
                        return self._save()
                elif devices_for_learned(
                    self.options, selection, info.get("type"), info.get("protocol")
                ):
                    # Same protocol as a configured device: may be a new id of
                    # it (battery change, replaced remote...).
                    return await self.async_step_learned_target()
                elif not name:
                    errors["name"] = "missing_name"
                else:
                    return await self._async_add_learned_new()

        devices = {
            "refresh": self._txt("Refresh list", "Actualiser la liste"),
            "clear": self._txt("Clear signals", "Effacer les signaux"),
        }
        for dev_id, info in reversed(recent.items()):
            if self._configured(dev_id):
                continue
            devices[dev_id] = f"{dev_id} — {self._describe(info)} [{info.get('type')}]"

        if len(devices) == 2 and not errors:
            errors["base"] = "no_devices_found"

        return self.async_show_form(
            step_id="add_learned",
            data_schema=vol.Schema(
                {
                    vol.Required("device_id", default="refresh"): vol.In(devices),
                    vol.Optional("name"): str,
                    vol.Optional("attach", default="none"): vol.In(
                        self._attach_choices()
                    ),
                    vol.Optional(CONF_TX_VIA, default=TX_RFLINK): vol.In(
                        self._tx_choices_static()
                    ),
                }
            ),
            errors=errors,
        )

    async def _async_add_learned_new(self) -> config_entries.ConfigFlowResult:
        """Create a new device from the learned id in ``_temp_device_id``."""
        selection = self._temp_device_id
        info = self._recent().get(selection, {})
        device_type = info.get("type")
        if device_type == TYPE_COVER:
            self.options[OPT_COVERS][selection] = {
                "name": self._temp_name,
                "inverted": False,
            }
            return self._save()
        if device_type == TYPE_SWITCH:
            return await self.async_step_select_type()
        if device_type == TYPE_SENSOR and TRIGGER_FIELDS & set(info.get("data", {})):
            return await self.async_step_select_sensor_type()
        self.options[OPT_SENSORS][selection] = self._temp_name
        return self._save()

    async def async_step_learned_target(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """New device, or additional id of a device with the same protocol."""
        seen_id = self._temp_device_id or ""
        info = self._recent().get(seen_id, {})
        matches = devices_for_learned(
            self.options, seen_id, info.get("type"), info.get("protocol")
        )
        errors: dict[str, str] = {}

        if user_input is not None:
            target = user_input["target"]
            if target == "new":
                self._temp_name = (user_input.get("name") or "").strip()
                if self._temp_name:
                    return await self._async_add_learned_new()
                errors["name"] = "missing_name"
            else:
                for key, device_id, alias in matches:
                    if target == f"{key}|{device_id}":
                        config = self.options[key][device_id]
                        self.options[key][device_id] = with_aliases(
                            config, [*device_aliases(config), alias]
                        )
                        return self._save()

        options = [
            SelectOptionDict(
                value="new", label=self._txt("Add as a new device", "Nouvel appareil")
            )
        ]
        for key, device_id, alias in matches:
            name = device_config_name(self.options[key][device_id], device_id)
            label = self._txt(
                f"Additional id of {name} ({LABEL_BY_KEY[key]}, {device_id})",
                f"ID supplémentaire de {name} ({LABEL_BY_KEY[key]}, {device_id})",
            )
            options.append(
                SelectOptionDict(
                    value=f"{key}|{device_id}",
                    label=f"{label} — {self._preview_of(device_id)}",
                )
            )

        return self.async_show_form(
            step_id="learned_target",
            data_schema=vol.Schema(
                {
                    vol.Required("target", default="new"): SelectSelector(
                        SelectSelectorConfig(
                            options=options, mode=SelectSelectorMode.LIST
                        )
                    ),
                    vol.Optional(
                        "name", description={"suggested_value": self._temp_name}
                    ): str,
                }
            ),
            description_placeholders={
                "device_id": seen_id,
                "values": self._describe(info) or "-",
            },
            errors=errors,
        )

    async def async_step_select_type(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Choose the entity type for a discovered command (button) device."""
        command = self._device_command(self._temp_device_id or "")
        errors: dict[str, str] = {}
        if user_input is not None:
            via = user_input.get(CONF_TX_VIA, TX_RFLINK)
            if TYPE_LABELS[user_input["device_type"]] not in TX_KEYS:
                via = TX_RFLINK
            if error := self._via_error(via, command, None):
                errors[CONF_TX_VIA] = error
            else:
                self._temp_tx_via = via
                return await self._async_route_type(user_input["device_type"])

        schema: dict[Any, Any] = {
            vol.Required("device_type", default="Switch"): vol.In(
                ["Switch", "Binary Sensor", "Light", "Cover", "Event"]
            )
        }
        schema.update(self._via_field(self._via_choices(command, None)))
        return self.async_show_form(
            step_id="select_type", data_schema=vol.Schema(schema), errors=errors
        )

    async def async_step_select_sensor_type(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Choose the entity type for a discovered trigger-like sensor (PIR, bell)."""
        if user_input is not None:
            return await self._async_route_type(user_input["device_type"])

        return self.async_show_form(
            step_id="select_sensor_type",
            data_schema=vol.Schema(
                {
                    vol.Required("device_type", default="Binary Sensor"): vol.In(
                        ["Binary Sensor", "Event", "Sensor"]
                    )
                }
            ),
        )

    async def _async_route_type(self, label: str) -> config_entries.ConfigFlowResult:
        key = TYPE_LABELS[label]
        if key == OPT_BINARY_SENSORS:
            return await self.async_step_binary_sensor_options()
        if key == OPT_LIGHTS:
            return await self.async_step_light_options()
        if key == OPT_COVERS:
            return await self.async_step_cover_options()
        if key == OPT_EVENTS:
            return await self.async_step_event_options()
        self.options[key][self._temp_device_id] = self._with_tx_via(self._temp_name)
        return self._save()

    # --------------------------------------------------------- manual entry

    async def async_step_add_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Add a device manually."""
        errors: dict[str, str] = {}
        if user_input is not None:
            dev_id = user_input["device_id"].strip()
            key = TYPE_LABELS[user_input["device_type"]]
            attach = user_input.get("attach", "none")
            via = user_input.get(CONF_TX_VIA, TX_RFLINK)
            if attach == "none" and key not in TX_KEYS:
                via = TX_RFLINK  # sensors, events: nothing to transmit
            self._temp_tx_via = TX_RFLINK
            if attach != "none":
                # Button on an existing device: "Protocol_ID_Switch" + command,
                # or a complete "10;...;" gateway command.
                command = user_input.get("command") or "ON"
                if dev_id.startswith("10;"):
                    frame = dev_id if dev_id.endswith(";") else dev_id + ";"
                elif _valid_id(OPT_SWITCHES, dev_id):
                    protocol, ident, switch = dev_id.split("_")
                    frame = f"10;{protocol};{ident};{switch};{command};"
                else:
                    frame = ""
                if not valid_command(frame):
                    errors["device_id"] = "invalid_command"
                elif error := self._via_error(via, frame, None):
                    errors[CONF_TX_VIA] = error
                else:
                    self._attach_button(
                        uuid.uuid4().hex[:10],
                        {"name": user_input["name"].strip()}
                        | self._signal_config(frame, None, via),
                        attach,
                        "",
                    )
                    return self._save()
            elif self._configured(dev_id):
                errors["device_id"] = "already_configured"
            elif not _valid_id(key, dev_id):
                errors["device_id"] = "invalid_device_id"
            elif error := self._via_error(via, self._device_command(dev_id), None):
                errors[CONF_TX_VIA] = error
            else:
                self._temp_tx_via = via
                self._temp_device_id = dev_id
                self._temp_name = user_input["name"].strip()
                return await self._async_route_type(user_input["device_type"])

        return self.async_show_form(
            step_id="add_manual",
            data_schema=vol.Schema(
                {
                    vol.Required("device_type", default="Switch"): vol.In(
                        list(TYPE_LABELS)
                    ),
                    vol.Required("device_id"): str,
                    vol.Required("name"): str,
                    vol.Optional("attach", default="none"): vol.In(
                        self._attach_choices()
                    ),
                    vol.Optional("command", default="ON"): vol.In(
                        ["ON", "OFF", "ALLON", "ALLOFF", "UP", "DOWN", "STOP", "PAIR"]
                    ),
                    vol.Optional(CONF_TX_VIA, default=TX_RFLINK): vol.In(
                        self._tx_choices_static()
                    ),
                }
            ),
            errors=errors,
        )

    # ------------------------------------------------------ type specifics

    async def async_step_binary_sensor_options(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        if user_input is not None:
            device_class = user_input.get("device_class")
            self.options[OPT_BINARY_SENSORS][self._temp_device_id] = {
                "name": self._temp_name,
                "device_class": device_class if device_class != "none" else None,
                "off_delay": user_input.get("off_delay") or None,
            }
            return self._save()

        device_classes = ["none"] + [c.value for c in BinarySensorDeviceClass]
        return self.async_show_form(
            step_id="binary_sensor_options",
            data_schema=vol.Schema(
                {
                    vol.Optional("device_class", default="none"): vol.In(
                        device_classes
                    ),
                    vol.Optional("off_delay"): vol.All(
                        vol.Coerce(int), vol.Range(min=1)
                    ),
                }
            ),
        )

    async def async_step_light_options(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        if user_input is not None:
            self.options[OPT_LIGHTS][self._temp_device_id] = self._with_tx_via(
                {"name": self._temp_name, "type": user_input.get("type")}
            )
            return self._save()

        return self.async_show_form(
            step_id="light_options",
            data_schema=vol.Schema(
                {
                    vol.Required("type", default="dimmable"): vol.In(
                        ["dimmable", "hybrid", "switchable", "toggle"]
                    )
                }
            ),
        )

    async def async_step_cover_options(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        if user_input is not None:
            self.options[OPT_COVERS][self._temp_device_id] = self._with_tx_via(
                {
                    "name": self._temp_name,
                    "inverted": bool(user_input.get("inverted", False)),
                }
            )
            return self._save()

        return self.async_show_form(
            step_id="cover_options",
            data_schema=vol.Schema({vol.Optional("inverted", default=False): bool}),
        )

    async def async_step_event_options(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Event: one button, or every button of the remote."""
        dev_id = self._temp_device_id or ""
        has_button = dev_id.count("_") >= 2
        if user_input is not None or not has_button:
            if user_input and user_input.get("whole_remote"):
                dev_id = dev_id.rsplit("_", 1)[0]
                if self._configured(dev_id):
                    return self.async_abort(reason="already_configured")
            self.options[OPT_EVENTS][dev_id] = {"name": self._temp_name}
            return self._save()

        return self.async_show_form(
            step_id="event_options",
            data_schema=vol.Schema({vol.Optional("whole_remote", default=False): bool}),
            description_placeholders={
                "button": dev_id.rsplit("_", 1)[1],
                "remote": dev_id.rsplit("_", 1)[0],
            },
        )

    # ------------------------------------------------------ modify / remove

    def _device_choices(self) -> dict[str, str]:
        choices: dict[str, str] = {}
        for key in DEVICE_OPTION_KEYS:
            for dev_id, config in self.options[key].items():
                choices[f"[{LABEL_BY_KEY[key]}] {dev_id}"] = (
                    f"{device_config_name(config, dev_id)} ({LABEL_BY_KEY[key]}, {dev_id})"
                )
        return choices

    @staticmethod
    def _split_choice(selection: str) -> tuple[str, str]:
        label, dev_id = selection[1:].split("] ", 1)
        return TYPE_LABELS[label], dev_id

    def _unique_ids(self, key: str, dev_id: str) -> list[tuple[str, str]]:
        """(platform, unique id) of the entities of a device."""
        if key == OPT_SENSORS:
            return [
                ("sensor", f"{SENSOR_UNIQUE_ID_PREFIX}{f.key}_{dev_id}")
                for f in SENSOR_FIELDS
            ]
        platform = {
            OPT_SWITCHES: "switch",
            OPT_BINARY_SENSORS: "binary_sensor",
            OPT_LIGHTS: "light",
            OPT_COVERS: "cover",
            OPT_EVENTS: "event",
        }[key]
        return [(platform, f"{UNIQUE_ID_PREFIXES[key]}{dev_id}")]

    def _button_target(self, button_id: str, cfg: dict[str, Any]) -> str:
        device_id = cfg.get("device_id") or f"remote_{button_id}"
        if cfg.get("device_name"):
            return f"remote|{device_id}|{cfg['device_name']}"
        return f"dev|{device_id}"

    def _button_choices(self) -> dict[str, str]:
        """Command buttons, labelled "device › button (how it is sent)"."""
        devices = self._command_devices()
        choices: dict[str, str] = {}
        for button_id, cfg in self.options[OPT_BUTTONS].items():
            if not isinstance(cfg, dict):
                continue
            device = devices.get(self._button_target(button_id, cfg), "?")
            device = device.split(" (")[0]
            how = (
                "ESPHome"
                if cfg.get("transport") == TRANSPORT_ESPHOME
                else f"RFLink {cfg.get('command', '')}"
            )
            kind = cfg.get(CONF_ENTITY)
            label = (
                ("light", "lumière")
                if kind == "light"
                else ("switch", "interrupteur") if kind == "switch" else None
            )
            if cfg.get(CONF_OFF_OF):
                label = ("off button", "bouton d'extinction")
            en, fr = label or ("button", "bouton")
            choices[f"[cmd] {button_id}"] = self._txt(
                f"{device} › {cfg.get('name', button_id)} ({en}, {how})",
                f"{device} › {cfg.get('name', button_id)} ({fr}, {how})",
            )
        return choices

    def _set_off_button(self, button_id: str, off_id: str | None) -> None:
        """Link (or unlink) the button turning off the light / switch."""
        buttons = self.options[OPT_BUTTONS]
        for other_id, cfg in list(buttons.items()):
            if isinstance(cfg, dict) and cfg.get(CONF_OFF_OF) == button_id:
                buttons[other_id] = {k: v for k, v in cfg.items() if k != CONF_OFF_OF}
        if off_id and isinstance(buttons.get(off_id), dict):
            buttons[off_id] = dict(buttons[off_id]) | {CONF_OFF_OF: button_id}

    def _release_off_button(self, button_id: str) -> None:
        """A removed off button: its light / switch becomes a toggle."""
        buttons = self.options[OPT_BUTTONS]
        for other_id, cfg in list(buttons.items()):
            if isinstance(cfg, dict) and cfg.get(CONF_OFF_BUTTON) == button_id:
                buttons[other_id] = {
                    k: v for k, v in cfg.items() if k != CONF_OFF_BUTTON
                }

    def _entity_choices(self) -> dict[str, str]:
        return {
            "button": self._txt("Button", "Bouton"),
            "light": self._txt("Light (on / off)", "Lumière (allumer / éteindre)"),
            "switch": self._txt("Switch (on / off)", "Interrupteur (marche / arrêt)"),
        }

    def _off_choices(self, button_id: str, cfg: dict[str, Any]) -> dict[str, str]:
        """Other buttons of the same device that can turn it off."""
        device_id = cfg.get("device_id") or f"remote_{button_id}"
        choices = {
            "same": self._txt(
                "Same button (toggle: each press switches on / off)",
                "Le même bouton (bascule : chaque appui allume / éteint)",
            )
        }
        for other_id, other in self.options[OPT_BUTTONS].items():
            if (
                other_id != button_id
                and isinstance(other, dict)
                and (other.get("device_id") or f"remote_{other_id}") == device_id
                and not other.get(CONF_ENTITY)
                and other.get(CONF_OFF_OF) in (None, button_id)
            ):
                choices[other_id] = other.get("name") or other_id
        return choices

    def _tx_repeats_schema(self, source: Any) -> dict[Any, Any]:
        """Optional per device repetitions (empty = general setting)."""
        source = source if isinstance(source, dict) else {}
        box = NumberSelector(
            NumberSelectorConfig(min=1, max=20, step=1, mode=NumberSelectorMode.BOX)
        )
        return {
            vol.Optional(
                CONF_TX_REPEATS,
                description={"suggested_value": source.get(CONF_TX_REPEATS)},
            ): box,
            vol.Optional(
                CONF_TX_ESP_REPEATS,
                description={"suggested_value": source.get(CONF_TX_ESP_REPEATS)},
            ): box,
        }

    @staticmethod
    def _set_tx_repeats(target: dict[str, Any], user_input: dict[str, Any]) -> None:
        for key in (CONF_TX_REPEATS, CONF_TX_ESP_REPEATS):
            value = user_input.get(key)
            if value:
                target[key] = max(1, int(value))
            else:
                target.pop(key, None)

    def _remote_choices(self) -> dict[str, str]:
        """Virtual remotes (devices created for command buttons)."""
        remotes: dict[str, str] = {}
        for button_id, cfg in self.options[OPT_BUTTONS].items():
            if isinstance(cfg, dict) and cfg.get("device_name"):
                device_id = cfg.get("device_id") or f"remote_{button_id}"
                remotes[f"[remote] {device_id}"] = self._txt(
                    f"{cfg['device_name']} (virtual remote)",
                    f"{cfg['device_name']} (télécommande virtuelle)",
                )
        return remotes

    def _remote_buttons(self, device_id: str) -> list[dict[str, Any]]:
        return [
            cfg
            for button_id, cfg in self.options[OPT_BUTTONS].items()
            if isinstance(cfg, dict)
            and cfg.get("device_name")
            and (cfg.get("device_id") or f"remote_{button_id}") == device_id
        ]

    async def async_step_edit_remote(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Rename a virtual remote and set its repetitions."""
        device_id = self._temp_device_id or ""
        buttons = self._remote_buttons(device_id)
        if not buttons:
            return await self.async_step_init()
        errors: dict[str, str] = {}
        if user_input is not None:
            name = (user_input.get("name") or "").strip()
            if not name:
                errors["name"] = "missing_name"
            else:
                for cfg in buttons:
                    cfg["device_name"] = name
                    self._set_tx_repeats(cfg, user_input)
                dev_reg = dr.async_get(self.hass)
                if dev := find_device(self.hass, self.config_entry.entry_id, device_id):
                    dev_reg.async_update_device(dev.id, name=name)
                return self._save()

        schema: dict[Any, Any] = {
            vol.Required("name", default=buttons[0]["device_name"]): str
        }
        schema.update(self._tx_repeats_schema(buttons[0]))
        return self.async_show_form(
            step_id="edit_remote",
            data_schema=vol.Schema(schema),
            description_placeholders={
                "buttons": ", ".join(cfg.get("name", "?") for cfg in buttons)
            },
            errors=errors,
        )

    async def async_step_edit_button(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Edit the name, the command (or ESPHome code) and the device of a button."""
        button_id = self._edit_button
        cfg = dict(self.options[OPT_BUTTONS].get(button_id) or {})
        if not cfg:
            return await self.async_step_init()
        esphome = cfg.get("transport") == TRANSPORT_ESPHOME
        errors: dict[str, str] = {}
        result_text = ""
        via = (
            TRANSPORT_ESPHOME
            if esphome or cfg.get(CONF_TX_VIA) == TRANSPORT_ESPHOME
            else TX_RFLINK
        )
        values = {
            "name": cfg.get("name", ""),
            "signal": cfg.get("code" if esphome else "command", ""),
            "device": self._button_target(button_id, cfg),
            "device_name": "",
            CONF_ENTITY: cfg.get(CONF_ENTITY) or "button",
            CONF_OFF_BUTTON: cfg.get(CONF_OFF_BUTTON) or "same",
        }
        if user_input is not None:
            values = {
                "name": (user_input.get("name") or "").strip(),
                "signal": (user_input.get("signal") or "").strip(),
                "device": user_input.get("device", values["device"]),
                "device_name": (user_input.get("device_name") or "").strip(),
                CONF_ENTITY: user_input.get(CONF_ENTITY, values[CONF_ENTITY]),
                CONF_OFF_BUTTON: user_input.get(
                    CONF_OFF_BUTTON, values[CONF_OFF_BUTTON]
                ),
            }
            if not values["name"]:
                errors["name"] = "missing_name"
            if esphome:
                if problem := check_esphome_code(values["signal"]):
                    errors["signal"] = "invalid_code"
                    result_text = f"❌ {problem}"
            elif not valid_command(values["signal"]):
                errors["signal"] = "invalid_command"
            if values["device"] == "new" and not values["device_name"]:
                errors["device_name"] = "missing_name"
            via = user_input.get(CONF_TX_VIA, via)
            command = cfg.get("command") if esphome else values["signal"]
            code = values["signal"] if esphome else None
            signal = self._signal_config(command, code, via)
            if not errors and (error := self._via_error(via, command, code)):
                errors[CONF_TX_VIA] = error
            if not errors and user_input.get("test"):
                result_text = await self._async_remote_test(signal)
            elif not errors:
                new: dict[str, Any] = {"name": values["name"]} | signal
                for key in (CONF_TX_REPEATS, CONF_TX_ESP_REPEATS, CONF_OFF_OF):
                    if key in cfg:
                        new[key] = cfg[key]
                off_id = None
                if values[CONF_ENTITY] in ("light", "switch") and not cfg.get(
                    CONF_OFF_OF
                ):
                    new[CONF_ENTITY] = values[CONF_ENTITY]
                    if values[CONF_OFF_BUTTON] != "same":
                        off_id = values[CONF_OFF_BUTTON]
                        new[CONF_OFF_BUTTON] = off_id
                self._attach_button(
                    button_id, new, values["device"], values["device_name"]
                )
                self._set_off_button(button_id, off_id)
                return self._save()

        off_choices = self._off_choices(button_id, cfg)
        return self.async_show_form(
            step_id="edit_button",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "name", description={"suggested_value": values["name"]}
                    ): str,
                    vol.Required(
                        "signal", description={"suggested_value": values["signal"]}
                    ): TextSelector(TextSelectorConfig(multiline=esphome)),
                    **self._via_field(
                        self._via_choices(
                            cfg.get("command") if esphome else values["signal"],
                            values["signal"] if esphome else None,
                        ),
                        via,
                    ),
                    vol.Required("device", default=values["device"]): vol.In(
                        self._command_devices()
                    ),
                    vol.Optional("device_name"): str,
                    **(
                        {}
                        if cfg.get(CONF_OFF_OF)
                        else {
                            vol.Required(
                                CONF_ENTITY, default=values[CONF_ENTITY]
                            ): vol.In(self._entity_choices()),
                            vol.Required(
                                CONF_OFF_BUTTON,
                                default=(
                                    values[CONF_OFF_BUTTON]
                                    if values[CONF_OFF_BUTTON] in off_choices
                                    else "same"
                                ),
                            ): vol.In(off_choices),
                        }
                    ),
                    vol.Optional("test", default=False): bool,
                }
            ),
            description_placeholders={
                "how": (
                    self._txt(
                        "ESPHome raw code (marks > 0, spaces < 0, in µs)",
                        "code brut ESPHome (impulsions > 0, silences < 0, en µs)",
                    )
                    if esphome
                    else self._txt(
                        "RFLink command `10;Protocol;ID;Switch;Command;`",
                        "commande RFLink `10;Protocole;ID;Bouton;Commande;`",
                    )
                ),
                "result": result_text,
            },
            errors=errors,
        )

    async def async_step_edit(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Choose the device (or command button) to edit."""
        choices = (
            self._device_choices() | self._remote_choices() | self._button_choices()
        )
        if not choices:
            return self.async_abort(reason="no_configured_devices")
        if user_input is not None:
            selection = user_input["device_id"]
            if selection.startswith("[remote] "):
                self._temp_device_id = selection[9:]
                return await self.async_step_edit_remote()
            if selection.startswith("[cmd] "):
                self._edit_button = selection[6:]
                return await self.async_step_edit_button()
            self._edit_key, self._temp_device_id = self._split_choice(selection)
            return await self.async_step_edit_device()
        return self.async_show_form(
            step_id="edit",
            data_schema=vol.Schema({vol.Required("device_id"): vol.In(choices)}),
        )

    async def async_step_edit_device(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Edit name, additional ids and settings of a device, in place."""
        key = self._edit_key
        device_id = self._temp_device_id or ""
        config = self.options[key][device_id]
        name = device_config_name(config, device_id)
        aliases = device_aliases(config)
        errors: dict[str, str] = {}

        if user_input is not None:
            new_name = (user_input.get("name") or "").strip()
            new_aliases = [
                a.strip() for a in user_input.get(CONF_ALIASES, []) if a.strip()
            ]
            index = id_index(self.options)
            if not new_name:
                errors["name"] = "missing_name"
            for alias in new_aliases:
                if alias == device_id or not _valid_id(key, alias):
                    errors[CONF_ALIASES] = "invalid_alias"
                elif alias in index and index[alias][1] != device_id:
                    errors[CONF_ALIASES] = "alias_conflict"
            via = user_input.get(CONF_TX_VIA, TX_RFLINK)
            if (
                not errors
                and key in TX_KEYS
                and (
                    error := self._via_error(via, self._device_command(device_id), None)
                )
            ):
                errors[CONF_TX_VIA] = error
            if not errors:
                new_config = self._edited_config(key, config, user_input)
                new_config["name"] = new_name
                self._set_tx_repeats(new_config, user_input)
                if key in TX_KEYS and via == TRANSPORT_ESPHOME:
                    new_config[CONF_TX_VIA] = TRANSPORT_ESPHOME
                else:
                    new_config.pop(CONF_TX_VIA, None)
                self.options[key][device_id] = with_aliases(new_config, new_aliases)
                if new_name != name:
                    dev_reg = dr.async_get(self.hass)
                    if dev := find_device(
                        self.hass, self.config_entry.entry_id, device_id
                    ):
                        dev_reg.async_update_device(dev.id, name=new_name)
                return self._save()

        recent = self._recent()
        alias_options: list[SelectOptionDict] = []
        for alias in aliases:
            alias_options.append(
                SelectOptionDict(
                    value=alias, label=f"{alias} — {self._preview_of(alias)}"
                )
            )
        for alias, info in alias_candidates(recent, self.options, key, device_id):
            if alias not in aliases:
                alias_options.append(
                    SelectOptionDict(
                        value=alias, label=f"{alias} — {self._describe(info)}"
                    )
                )

        schema: dict[Any, Any] = {
            vol.Required("name", default=name): str,
            vol.Optional(CONF_ALIASES, default=aliases): SelectSelector(
                SelectSelectorConfig(
                    options=alias_options,
                    multiple=True,
                    custom_value=True,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
        }
        schema.update(self._settings_schema(key, device_id, config))
        if key in TX_KEYS:
            schema.update(
                self._via_field(
                    self._via_choices(self._device_command(device_id), None),
                    (config if isinstance(config, dict) else {}).get(CONF_TX_VIA),
                )
            )
        schema.update(self._tx_repeats_schema(config))

        return self.async_show_form(
            step_id="edit_device",
            data_schema=vol.Schema(schema),
            description_placeholders={
                "device_id": device_id,
                "values": self._preview_of(device_id),
                "candidates": str(len(alias_options) - len(aliases)),
            },
            errors=errors,
        )

    def _settings_schema(self, key: str, device_id: str, config: Any) -> dict:
        """Type specific fields of the edit form."""
        cfg = config if isinstance(config, dict) else {}
        if key == OPT_COVERS:
            return {vol.Optional("inverted", default=bool(cfg.get("inverted"))): bool}
        if key == OPT_LIGHTS:
            return {
                vol.Required("type", default=cfg.get("type", "dimmable")): vol.In(
                    ["dimmable", "hybrid", "switchable", "toggle"]
                )
            }
        if key == OPT_BINARY_SENSORS:
            if isinstance(config, dict):
                current = cfg.get("device_class") or "none"
            else:
                detected = _detect_device_class(
                    device_id, device_config_name(config, device_id)
                )
                current = detected.value if detected else "none"
            return {
                vol.Optional("device_class", default=current): vol.In(
                    ["none"] + [c.value for c in BinarySensorDeviceClass]
                ),
                vol.Optional(
                    "off_delay", description={"suggested_value": cfg.get("off_delay")}
                ): vol.All(vol.Coerce(int), vol.Range(min=1)),
            }
        return {}

    @staticmethod
    def _edited_config(key: str, config: Any, user_input: dict[str, Any]) -> dict:
        new = dict(config) if isinstance(config, dict) else {}
        if key == OPT_COVERS:
            new["inverted"] = bool(user_input.get("inverted", False))
        elif key == OPT_LIGHTS:
            new["type"] = user_input.get("type", "dimmable")
        elif key == OPT_BINARY_SENSORS:
            device_class = user_input.get("device_class")
            new["device_class"] = device_class if device_class != "none" else None
            new["off_delay"] = user_input.get("off_delay") or None
        return new

    def _change_device_id(self, key: str, old_id: str, new_id: str) -> str | None:
        """Give a device a new primary id, keeping entities and history.

        Returns an error key, or None once done (options still to be saved).
        """
        owner = id_index(self.options).get(new_id)
        if new_id != old_id and owner is not None and owner != (key, old_id):
            return "already_configured"
        if not _valid_id(key, new_id):
            return "invalid_device_id"
        dev_reg = dr.async_get(self.hass)
        ent_reg = er.async_get(self.hass)
        if dev := find_device(self.hass, self.config_entry.entry_id, old_id):
            dev_reg.async_update_device(dev.id, new_identifiers={(DOMAIN, new_id)})
        for (platform, old_uid), (_, new_uid) in zip(
            self._unique_ids(key, old_id), self._unique_ids(key, new_id)
        ):
            if entity_id := ent_reg.async_get_entity_id(platform, DOMAIN, old_uid):
                ent_reg.async_update_entity(entity_id, new_unique_id=new_uid)
        config = self.options[key].pop(old_id)
        if new_id in device_aliases(config):
            # Promote an additional id to primary id.
            config = with_aliases(
                config, [a for a in device_aliases(config) if a != new_id]
            )
        self.options[key][new_id] = config
        if new_id != old_id:
            # Buttons attached to the device follow it.
            for cfg in self.options[OPT_BUTTONS].values():
                if isinstance(cfg, dict) and cfg.get("device_id") == old_id:
                    cfg["device_id"] = new_id
            runtime = getattr(self.config_entry, "runtime_data", None)
            if runtime is not None:
                runtime.pending_renames[new_id] = old_id
        return None

    async def async_step_modify(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Change the RFLink id of a device, keeping its entities and history."""
        choices = self._device_choices()
        if not choices:
            return self.async_abort(reason="no_configured_devices")

        errors: dict[str, str] = {}
        if user_input is not None:
            key, old_id = self._split_choice(user_input["device_id"])
            new_id = user_input["new_device_id"].strip()
            if error := self._change_device_id(key, old_id, new_id):
                errors["new_device_id"] = error
            else:
                return self._save()

        return self.async_show_form(
            step_id="modify",
            data_schema=vol.Schema(
                {
                    vol.Required("device_id"): vol.In(choices),
                    vol.Required("new_device_id"): str,
                }
            ),
            errors=errors,
        )

    async def async_step_remove(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Remove a device or a command button."""
        choices = self._device_choices() | self._button_choices()
        remotes: dict[str, str] = {}
        for button_id, cfg in self.options[OPT_BUTTONS].items():
            if isinstance(cfg, dict) and cfg.get("device_name"):
                device_id = cfg.get("device_id") or f"remote_{button_id}"
                remotes[f"[remote] {device_id}"] = self._txt(
                    f"{cfg['device_name']} (whole virtual remote, all its buttons)",
                    f"{cfg['device_name']} (télécommande virtuelle entière, tous "
                    "ses boutons)",
                )
        choices |= remotes
        if not choices:
            return self.async_abort(reason="no_configured_devices")

        if user_input is not None:
            selection = user_input["device_id"]
            if selection.startswith("[cmd] "):
                self._delete_target = ("button", selection[6:])
            elif selection.startswith("[remote] "):
                self._delete_target = ("remote", selection[9:])
            else:
                key, dev_id = self._split_choice(selection)
                self._delete_target = ("device", key, dev_id)
            self._delete_return = "init"
            return await self.async_step_delete_confirm()

        return self.async_show_form(
            step_id="remove",
            data_schema=vol.Schema({vol.Required("device_id"): vol.In(choices)}),
        )
