"""Options flow: "Manage my devices" — one list, one page per device.

Every device (configured device or virtual remote) has a page with its
summary and its actions: edit, buttons, change the primary id, delete.
Every deletion goes through a confirmation screen listing what disappears
(entities, buttons, side effects) and a backup is written just before, so
"Undo the last deletion" can bring it back.
"""

from __future__ import annotations

import os
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.const import CONF_PORT
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from .backup import (
    build_backup,
    dumps,
    parse_backup,
    read_backup_file,
    write_backup_file,
)
from .const import (
    BUTTON_UNIQUE_ID_PREFIX,
    CONF_ENTITY,
    CONF_OFF_BUTTON,
    CONF_OFF_OF,
    CONF_RELAY_FROM,
    CONF_TX_ESP_REPEATS,
    CONF_TX_REPEATS,
    CONF_TX_VIA,
    DEVICE_OPTION_KEYS,
    DOMAIN,
    OPT_BUTTONS,
    REMOTE_ENTITY_UNIQUE_ID_PREFIX,
    TRANSPORT_ESPHOME,
    TX_KEYS,
    device_config_name,
)
from .devices import command_from_packet, device_aliases, valid_command
from .entity import find_device

UNDO_MARK = "avant-suppression"
MAX_LISTED = 25


class ManageFlowMixin:
    """Steps of "Manage my devices", mixed into the options flow."""

    # Set by the options flow.
    options: dict[str, Any]
    _manage_target: tuple[str, ...] | None = None
    _delete_target: tuple[str, ...] | None = None
    _delete_return: str = "manage_device"

    # ------------------------------------------------------------ helpers

    def _button_owner(self, button_id: str, cfg: dict[str, Any]) -> str:
        return str(cfg.get("device_id") or f"remote_{button_id}")

    def _buttons_of(self, device_id: str) -> dict[str, dict[str, Any]]:
        return {
            button_id: cfg
            for button_id, cfg in self.options.get(OPT_BUTTONS, {}).items()
            if isinstance(cfg, dict) and self._button_owner(button_id, cfg) == device_id
        }

    def _remotes(self) -> dict[str, str]:
        """Virtual remotes: device id -> name."""
        remotes: dict[str, str] = {}
        for button_id, cfg in self.options.get(OPT_BUTTONS, {}).items():
            if isinstance(cfg, dict) and cfg.get("device_name"):
                remotes.setdefault(
                    self._button_owner(button_id, cfg), cfg["device_name"]
                )
        return remotes

    def _type_label(self, key: str) -> str:
        labels = {
            "switches": ("switch", "interrupteur"),
            "lights": ("light", "lumière"),
            "covers": ("cover", "volet"),
            "binary_sensors": ("binary sensor", "détecteur"),
            "sensors": ("sensor", "sonde"),
            "events": ("event", "événement"),
        }
        en, fr = labels.get(key, (key, key))
        return self._txt(en, fr)

    def _target_name(self, target: tuple[str, ...]) -> str:
        if target[0] == "device":
            config = self.options.get(target[1], {}).get(target[2])
            return device_config_name(config, target[2])
        if target[0] == "remote":
            return self._remotes().get(target[1], target[1])
        cfg = self.options.get(OPT_BUTTONS, {}).get(target[1]) or {}
        return str(cfg.get("name") or target[1])

    def _exists(self, target: tuple[str, ...] | None) -> bool:
        if not target:
            return False
        if target[0] == "device":
            return target[2] in self.options.get(target[1], {})
        if target[0] == "remote":
            return bool(self._buttons_of(target[1]))
        return target[1] in self.options.get(OPT_BUTTONS, {})

    def _button_kind(self, cfg: dict[str, Any]) -> str:
        if cfg.get(CONF_OFF_OF):
            return self._txt("off button", "bouton d'extinction")
        kind = cfg.get(CONF_ENTITY)
        if kind == "light":
            return self._txt("light", "lumière")
        if kind == "switch":
            return self._txt("switch", "interrupteur")
        return self._txt("button", "bouton")

    def _button_how(self, cfg: dict[str, Any]) -> str:
        if cfg.get("transport") == TRANSPORT_ESPHOME:
            return self._txt(
                "recorded signal, sent by the ESP", "signal enregistré, émis par l'ESP"
            )
        via = "ESP" if cfg.get(CONF_TX_VIA) == TRANSPORT_ESPHOME else "RFLink"
        return f"`{cfg.get('command', '')}` → {via}"

    def _entity_lines(self, entries: list[er.RegistryEntry]) -> list[str]:
        lines = []
        for entry in entries:
            name = entry.name or entry.original_name
            lines.append(f"- `{entry.entity_id}`" + (f" ({name})" if name else ""))
        return lines

    def _device_entities(self, device_id: str) -> list[er.RegistryEntry]:
        dev = find_device(self.hass, self.config_entry.entry_id, device_id)
        if dev is None:
            return []
        return er.async_entries_for_device(
            er.async_get(self.hass), dev.id, include_disabled_entities=True
        )

    def _button_entities(self, button_id: str) -> list[er.RegistryEntry]:
        ent_reg = er.async_get(self.hass)
        found = []
        for platform, unique_id in (
            ("button", f"{BUTTON_UNIQUE_ID_PREFIX}{button_id}"),
            ("light", f"{REMOTE_ENTITY_UNIQUE_ID_PREFIX}{button_id}"),
            ("switch", f"{REMOTE_ENTITY_UNIQUE_ID_PREFIX}{button_id}"),
        ):
            entity_id = ent_reg.async_get_entity_id(platform, DOMAIN, unique_id)
            if entity_id and (entry := ent_reg.async_get(entity_id)):
                found.append(entry)
        return found

    @staticmethod
    def _cut(lines: list[str]) -> list[str]:
        if len(lines) <= MAX_LISTED:
            return lines
        return lines[:MAX_LISTED] + [f"- … (+{len(lines) - MAX_LISTED})"]

    # ------------------------------------------------------ deletion plan

    def _deletion_plan(self, target: tuple[str, ...]) -> tuple[str, list[str]]:
        """(title, markdown lines) describing everything a deletion removes."""
        buttons = self.options.get(OPT_BUTTONS, {})
        lines: list[str] = []
        effects: list[str] = []
        name = self._target_name(target)

        if target[0] == "button":
            button_id = target[1]
            cfg = buttons.get(button_id) or {}
            owner = self._button_owner(button_id, cfg)
            owner_name = cfg.get("device_name") or self._owner_name(owner)
            title = self._txt(
                f"Button **{name}** of **{owner_name}**",
                f"Bouton **{name}** de **{owner_name}**",
            )
            lines.append(self._txt("**Entities removed:**", "**Entités supprimées :**"))
            entities = self._entity_lines(self._button_entities(button_id))
            lines += entities or [
                "- " + self._txt("(none yet)", "(aucune pour l'instant)")
            ]
            if cfg.get(CONF_OFF_OF) and cfg[CONF_OFF_OF] in buttons:
                light = buttons[cfg[CONF_OFF_OF]].get("name", "?")
                effects.append(
                    self._txt(
                        f"**{light}** used this button to turn off: it becomes a toggle "
                        "(each press switches on / off).",
                        f"**{light}** utilisait ce bouton pour s'éteindre : elle devient "
                        "une bascule (chaque appui allume / éteint).",
                    )
                )
            if (off_id := cfg.get(CONF_OFF_BUTTON)) and off_id in buttons:
                effects.append(
                    self._txt(
                        f"Its off button **{buttons[off_id].get('name', '?')}** is kept "
                        "and shown again as a button.",
                        f"Son bouton d'extinction **{buttons[off_id].get('name', '?')}** "
                        "est conservé et redevient un bouton.",
                    )
                )
            siblings = [b for b in self._buttons_of(owner) if b != button_id]
            if cfg.get("device_name") and not siblings:
                effects.append(
                    self._txt(
                        f"It is the last button of **{owner_name}**: the virtual "
                        "remote is removed too (device, event entity, activity sensor).",
                        f"C'est le dernier bouton de **{owner_name}** : la télécommande "
                        "virtuelle est supprimée aussi (appareil, entité événement, "
                        "capteur d'activité).",
                    )
                )
        else:
            device_id = target[2] if target[0] == "device" else target[1]
            own = self._buttons_of(device_id)
            if target[0] == "device":
                key = target[1]
                config = self.options[key][device_id]
                title = self._txt(
                    f"Device **{name}** ({self._type_label(key)}, `{device_id}`)",
                    f"Appareil **{name}** ({self._type_label(key)}, `{device_id}`)",
                )
                if aliases := device_aliases(config):
                    effects.append(
                        self._txt(
                            "Additional ids forgotten: ",
                            "IDs supplémentaires oubliés : ",
                        )
                        + ", ".join(f"`{a}`" for a in aliases)
                    )
            else:
                title = self._txt(
                    f"Virtual remote **{name}**", f"Télécommande virtuelle **{name}**"
                )
            lines.append(self._txt("**Entities removed:**", "**Entités supprimées :**"))
            entities = self._device_entities(device_id)
            listed = {e.entity_id for e in entities}
            for button_id in own:
                entities += [
                    e
                    for e in self._button_entities(button_id)
                    if e.entity_id not in listed
                ]
            lines += self._cut(self._entity_lines(entities)) or [
                "- " + self._txt("(none yet)", "(aucune pour l'instant)")
            ]
            if own:
                lines.append(
                    self._txt(
                        f"**Buttons removed ({len(own)}):**",
                        f"**Boutons supprimés ({len(own)}) :**",
                    )
                )
                lines += self._cut(
                    [
                        f"- {cfg.get('name', b)} ({self._button_kind(cfg)})"
                        for b, cfg in own.items()
                    ]
                )
            # Lights of other devices using one of these buttons to turn off.
            for button_id, cfg in buttons.items():
                if (
                    isinstance(cfg, dict)
                    and button_id not in own
                    and cfg.get(CONF_OFF_BUTTON) in own
                ):
                    effects.append(
                        self._txt(
                            f"**{cfg.get('name', '?')}** loses its off button: it "
                            "becomes a toggle.",
                            f"**{cfg.get('name', '?')}** perd son bouton d'extinction : "
                            "elle devient une bascule.",
                        )
                    )

        if effects:
            lines.append(self._txt("**Also:**", "**Également :**"))
            lines += [f"- {e}" for e in effects]
        lines.append(
            self._txt(
                "⚠️ Automations, scripts and dashboards using these entities will "
                "stop working.",
                "⚠️ Les automatisations, scripts et tableaux de bord qui utilisent "
                "ces entités cesseront de fonctionner.",
            )
        )
        return title, lines

    def _owner_name(self, device_id: str) -> str:
        for key in DEVICE_OPTION_KEYS:
            if device_id in self.options.get(key, {}):
                return device_config_name(self.options[key][device_id], device_id)
        return self._remotes().get(device_id, device_id)

    def _delete(self, target: tuple[str, ...]) -> None:
        buttons = self.options[OPT_BUTTONS]
        if target[0] == "button":
            doomed = [target[1]]
        else:
            device_id = target[2] if target[0] == "device" else target[1]
            doomed = list(self._buttons_of(device_id))
            if target[0] == "device":
                self.options[target[1]].pop(device_id, None)
        for button_id in doomed:
            self._set_off_button(button_id, None)
            self._release_off_button(button_id)
            buttons.pop(button_id, None)

    async def _async_snapshot(self) -> None:
        """Backup of the configuration before a deletion (for "undo")."""
        now = dt_util.now()
        document = build_backup(
            self.options,
            self.config_entry.title,
            self.config_entry.data.get(CONF_PORT, ""),
            now.isoformat(timespec="seconds"),
        )
        name = (
            f"rf433link_{slugify(self.config_entry.title)}_{UNDO_MARK}_"
            f"{now:%Y%m%d-%H%M%S}.json"
        )
        try:
            await self.hass.async_add_executor_job(
                write_backup_file, self._backup_dir(), name, dumps(document)
            )
        except OSError:
            pass  # the deletion goes on; undo will not be available

    # -------------------------------------------------------------- steps

    async def async_step_add(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """One entry to add anything: the user picks where the signal is."""
        self._load_options()
        return self.async_show_menu(
            step_id="add",
            menu_options=["add_learned", "remote", "add_manual", "add_unknown", "init"],
        )

    async def async_step_add_unknown(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """A signal nobody decodes: the radio monitor analyses it."""
        return await self.async_step_monitor()

    async def async_step_manage(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """The list of every device and virtual remote."""
        choices: dict[str, str] = {}
        for key in DEVICE_OPTION_KEYS:
            for device_id, config in sorted(
                self.options.get(key, {}).items(),
                key=lambda item: device_config_name(item[1], item[0]).lower(),
            ):
                count = len(self._buttons_of(device_id))
                extra = (
                    self._txt(f", {count} button(s)", f", {count} bouton(s)")
                    if count
                    else ""
                )
                choices[f"device|{key}|{device_id}"] = (
                    f"{device_config_name(config, device_id)} "
                    f"({self._type_label(key)}{extra})"
                )
        for device_id, name in sorted(
            self._remotes().items(), key=lambda i: i[1].lower()
        ):
            count = len(self._buttons_of(device_id))
            choices[f"remote|{device_id}"] = self._txt(
                f"{name} (virtual remote, {count} button(s))",
                f"{name} (télécommande, {count} bouton(s))",
            )
        if not choices:
            return self.async_abort(reason="no_configured_devices")
        if user_input is not None:
            self._manage_target = tuple(user_input["device"].split("|", 2))
            return await self.async_step_manage_device()
        return self.async_show_form(
            step_id="manage",
            data_schema=vol.Schema({vol.Required("device"): vol.In(choices)}),
            description_placeholders={"count": str(len(choices))},
        )

    def _device_summary(self, target: tuple[str, ...]) -> str:
        lines: list[str] = []
        device_id = target[2] if target[0] == "device" else target[1]
        if target[0] == "device":
            key = target[1]
            config = self.options[key][device_id]
            cfg = config if isinstance(config, dict) else {}
            lines.append(
                self._txt("Type: ", "Type : ")
                + self._type_label(key)
                + f" · ID `{device_id}`"
            )
            if aliases := device_aliases(config):
                lines.append(
                    self._txt("Additional ids: ", "IDs supplémentaires : ")
                    + ", ".join(f"`{a}`" for a in aliases)
                )
            if key in TX_KEYS:
                via = "ESP" if cfg.get(CONF_TX_VIA) == TRANSPORT_ESPHOME else "RFLink"
                lines.append(self._txt("Transmitter: ", "Émetteur : ") + via)
            source = cfg
        else:
            lines.append(
                self._txt("Type: virtual remote", "Type : télécommande virtuelle")
            )
            own = self._buttons_of(device_id)
            source = next(iter(own.values()), {})
        repeats = [
            f"RFLink ×{source[CONF_TX_REPEATS]}" if source.get(CONF_TX_REPEATS) else "",
            (
                f"ESP ×{source[CONF_TX_ESP_REPEATS]}"
                if source.get(CONF_TX_ESP_REPEATS)
                else ""
            ),
        ]
        lines.append(
            self._txt("Repetitions: ", "Répétitions : ")
            + (
                " · ".join(r for r in repeats if r)
                or self._txt("general setting", "réglage général")
            )
        )
        own = self._buttons_of(device_id)
        if own:
            lines.append(
                self._txt(f"**Buttons ({len(own)}):**", f"**Boutons ({len(own)}) :**")
            )
            lines += self._cut(
                [
                    f"- {cfg.get('name', b)} — {self._button_kind(cfg)}, {self._button_how(cfg)}"
                    for b, cfg in own.items()
                ]
            )
        hub = self._hub()
        if hub is not None:
            stats = hub.activity.device_stats(device_id)
            last = stats.get("last_seen")
            lines.append(
                self._txt("Received: ", "Reçu : ")
                + f"{stats['per_hour']}/h · "
                + self._txt("last ", "dernier ")
                + (self._fmt_ts(float(last)) if last else self._txt("never", "jamais"))
            )
        return "\n".join(lines)

    async def async_step_manage_device(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """The page of one device: summary and actions."""
        target = self._manage_target
        if not self._exists(target):
            return await self.async_step_manage()
        device_id = target[2] if target[0] == "device" else target[1]
        options = ["manage_edit"]
        if self._buttons_of(device_id):
            options.append("manage_buttons")
        if target[0] == "remote" or target[1] in TX_KEYS:
            options.append("manage_add_buttons")
        if target[0] == "device":
            options.append("manage_change_id")
        options += ["manage_delete", "manage", "init"]
        return self.async_show_menu(
            step_id="manage_device",
            menu_options=options,
            description_placeholders={
                "name": self._target_name(target),
                "summary": self._device_summary(target),
            },
        )

    async def async_step_manage_edit(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        target = self._manage_target
        if target[0] == "device":
            self._edit_key, self._temp_device_id = target[1], target[2]
            return await self.async_step_edit_device()
        self._temp_device_id = target[1]
        return await self.async_step_edit_remote()

    async def async_step_manage_add_buttons(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Learn buttons of a real remote straight onto this device."""
        target = self._manage_target
        if target[0] == "device":
            self._remote_target = f"dev|{target[2]}"
        else:
            self._remote_target = f"remote|{target[1]}|{self._target_name(target)}"
        self._remote_device_name = ""
        self._remote_added = []
        return await self.async_step_remote_listen()

    async def async_step_manage_buttons(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        target = self._manage_target
        device_id = target[2] if target[0] == "device" else target[1]
        own = self._buttons_of(device_id)
        if not own:
            return await self.async_step_manage_device()
        if user_input is not None:
            self._edit_button = user_input["button"]
            return await self.async_step_manage_button()
        choices = {
            button_id: f"{cfg.get('name', button_id)} ({self._button_kind(cfg)})"
            for button_id, cfg in own.items()
        }
        return self.async_show_form(
            step_id="manage_buttons",
            data_schema=vol.Schema({vol.Required("button"): vol.In(choices)}),
            description_placeholders={"name": self._target_name(target)},
        )

    async def async_step_manage_button(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        cfg = self.options[OPT_BUTTONS].get(self._edit_button)
        if not isinstance(cfg, dict):
            return await self.async_step_manage_device()
        summary = [
            self._txt("Shown as: ", "Affiché comme : ") + self._button_kind(cfg),
            self._txt("Signal: ", "Signal : ") + self._button_how(cfg),
        ]
        if (off_id := cfg.get(CONF_OFF_BUTTON)) and off_id in self.options[OPT_BUTTONS]:
            summary.append(
                self._txt("Turned off by: ", "Éteint par : ")
                + str(self.options[OPT_BUTTONS][off_id].get("name", off_id))
            )
        if relays := cfg.get(CONF_RELAY_FROM):
            summary.append(
                self._txt("Relays: ", "Relais : ") + ", ".join(f"`{c}`" for c in relays)
            )
        return self.async_show_menu(
            step_id="manage_button",
            menu_options=[
                "edit_button",
                "manage_relay",
                "manage_button_delete",
                "manage_device",
            ],
            description_placeholders={
                "name": str(cfg.get("name", self._edit_button)),
                "summary": "\n".join(summary),
            },
        )

    def _received_commands(self) -> dict[str, str]:
        """Commands decoded recently by the gateway, newest first."""
        hub = self._hub()
        seen: dict[str, str] = {}
        for entry in reversed(list(hub.history) if hub else []):
            if entry.get("dir") == "out" or entry.get("kind") != "device":
                continue
            fields = entry.get("fields") or {}
            command = command_from_packet(entry.get("protocol"), fields)
            if command and command not in seen:
                when = entry.get("ts")
                seen[
                    command
                ] = f"{command} — {entry.get('device_id', '')} " f"{fields.get('CMD', '')}".rstrip() + (
                    f" ({self._fmt_ts(float(when))})" if when else ""
                )
            if len(seen) >= 20:
                break
        return seen

    async def async_step_manage_relay(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Received signals that make this button transmit (relay mode)."""
        button_id = self._edit_button
        cfg = self.options[OPT_BUTTONS].get(button_id)
        if not isinstance(cfg, dict):
            return await self.async_step_manage_device()
        own = str(cfg.get("command") or "").strip().upper()
        current = [str(c) for c in cfg.get(CONF_RELAY_FROM) or []]
        errors: dict[str, str] = {}
        if user_input is not None:
            chosen = [
                c.strip() for c in user_input.get(CONF_RELAY_FROM) or [] if c.strip()
            ]
            current = chosen
            if not user_input.get("refresh"):
                if any(not valid_command(c) for c in chosen):
                    errors[CONF_RELAY_FROM] = "invalid_command"
                elif any(c.upper() == own for c in chosen):
                    errors[CONF_RELAY_FROM] = "relay_loop"
                else:
                    buttons = self.options[OPT_BUTTONS]
                    new = {k: v for k, v in cfg.items() if k != CONF_RELAY_FROM}
                    if chosen:
                        new[CONF_RELAY_FROM] = list(dict.fromkeys(chosen))
                    buttons[button_id] = new
                    return self._save()
        received = {
            c: label
            for c, label in self._received_commands().items()
            if c.upper() != own
        }
        options = [
            SelectOptionDict(value=c, label=received.get(c, c)) for c in current
        ] + [
            SelectOptionDict(value=c, label=label)
            for c, label in received.items()
            if c not in current
        ]
        return self.async_show_form(
            step_id="manage_relay",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_RELAY_FROM, default=current): SelectSelector(
                        SelectSelectorConfig(
                            options=options,
                            multiple=True,
                            custom_value=True,
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional("refresh", default=False): bool,
                }
            ),
            description_placeholders={
                "name": str(cfg.get("name", button_id)),
                "own": str(
                    cfg.get("command") or self._txt("raw ESP code", "code brut ESP")
                ),
            },
            errors=errors,
        )

    async def async_step_manage_button_delete(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        self._delete_target = ("button", self._edit_button)
        self._delete_return = "manage_device"
        return await self.async_step_delete_confirm()

    async def async_step_manage_delete(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        self._delete_target = self._manage_target
        self._delete_return = "manage_device"
        return await self.async_step_delete_confirm()

    async def async_step_manage_change_id(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        _, key, old_id = self._manage_target
        errors: dict[str, str] = {}
        if user_input is not None:
            new_id = user_input["new_device_id"].strip()
            if error := self._change_device_id(key, old_id, new_id):
                errors["new_device_id"] = error
            else:
                return self._save()
        return self.async_show_form(
            step_id="manage_change_id",
            data_schema=vol.Schema(
                {vol.Required("new_device_id", default=old_id): str}
            ),
            description_placeholders={
                "name": self._target_name(self._manage_target),
                "device_id": old_id,
            },
            errors=errors,
        )

    async def async_step_delete_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """What a deletion removes; nothing happens unless confirmed."""
        target = self._delete_target
        if not self._exists(target):
            return await self.async_step_init()
        if user_input is not None:
            if not user_input.get("confirm"):
                if self._delete_return == "manage_device" and self._exists(
                    self._manage_target
                ):
                    return await self.async_step_manage_device()
                return await self.async_step_init()
            await self._async_snapshot()
            self._delete(target)
            return self._save()
        title, lines = self._deletion_plan(target)
        return self.async_show_form(
            step_id="delete_confirm",
            data_schema=vol.Schema({vol.Required("confirm", default=False): bool}),
            description_placeholders={"title": title, "details": "\n".join(lines)},
        )

    async def async_step_backup_undo(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Bring back what the last deletion removed (from its backup)."""
        files = [
            f
            for f in await self.hass.async_add_executor_job(self._backup_files)
            if UNDO_MARK in f
        ]
        if not files:
            return self.async_abort(reason="no_undo")
        try:
            text = await self.hass.async_add_executor_job(
                read_backup_file, os.path.join(self._backup_dir(), files[0])
            )
            self._backup = parse_backup(text)
        except Exception:  # noqa: BLE001 - reported to the user
            return self.async_abort(reason="no_undo")
        self._backup_mode = "merge"
        self._backup_settings = False
        return await self.async_step_backup_confirm()
