"""Export / import of the configuration of a gateway (devices, settings...).

No Home Assistant import: unit tested in ``tests_unit``.

A backup is a JSON document::

    {
      "format": "rf433link-backup",
      "version": 1,
      "exported_at": "2026-11-30T21:40:00+01:00",
      "gateway": {"title": "RF433Link (/dev/ttyACM0)", "port": "/dev/ttyACM0"},
      "options": {"switches": {...}, "sensors": {...}, ..., "settings": {...}}
    }

It can be restored on the same gateway or on another one (port change,
second gateway, new Home Assistant installation).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from .const import DEVICE_OPTION_KEYS, OPT_BUTTONS, OPT_SETTINGS
from .devices import device_aliases

BACKUP_FORMAT = "rf433link-backup"
BACKUP_VERSION = 1

# Option keys saved in a backup, in display order.
BACKUP_KEYS = (*DEVICE_OPTION_KEYS, OPT_BUTTONS, OPT_SETTINGS)


class BackupError(ValueError):
    """The text is not a usable RF433Link backup."""


def build_backup(
    options: Mapping[str, Any], title: str, port: str, exported_at: str
) -> dict[str, Any]:
    """Backup document of the options of one gateway."""
    return {
        "format": BACKUP_FORMAT,
        "version": BACKUP_VERSION,
        "exported_at": exported_at,
        "gateway": {"title": title, "port": port},
        "options": {
            key: json.loads(json.dumps(options.get(key, {}))) for key in BACKUP_KEYS
        },
    }


def dumps(document: Mapping[str, Any]) -> str:
    return json.dumps(document, ensure_ascii=False, indent=2, sort_keys=False)


def parse_backup(text: str) -> dict[str, Any]:
    """Validate a backup text; return its options. Raise BackupError."""
    try:
        document = json.loads(text)
    except (TypeError, ValueError) as err:
        raise BackupError(f"Invalid JSON: {err}") from err
    if not isinstance(document, dict) or document.get("format") != BACKUP_FORMAT:
        raise BackupError("Not an RF433Link backup")
    if int(document.get("version", 0)) > BACKUP_VERSION:
        raise BackupError("Backup made by a newer version of RF433Link")
    options = document.get("options")
    if not isinstance(options, dict):
        raise BackupError("No options in the backup")
    clean: dict[str, Any] = {}
    for key in BACKUP_KEYS:
        value = options.get(key, {})
        if not isinstance(value, dict):
            raise BackupError(f"'{key}' must be an object")
        for item_id, config in value.items():
            if not isinstance(item_id, str) or not item_id:
                raise BackupError(f"Invalid id in '{key}'")
            if key != OPT_SETTINGS and not isinstance(config, (str, dict)):
                raise BackupError(f"Invalid configuration of {item_id} in '{key}'")
        clean[key] = value
    return {"options": clean, "gateway": document.get("gateway") or {}}


def summary(options: Mapping[str, Any]) -> dict[str, int]:
    """Number of items per key (settings excluded)."""
    return {
        key: len(options.get(key, {}))
        for key in (*DEVICE_OPTION_KEYS, OPT_BUTTONS)
        if options.get(key)
    }


def _ids(device_id: str, config: Any) -> list[str]:
    return [device_id, *device_aliases(config)]


def merge_options(
    current: Mapping[str, Any],
    imported: Mapping[str, Any],
    *,
    replace: bool,
    overwrite: bool = False,
    include_settings: bool = True,
) -> tuple[dict[str, Any], dict[str, list[str]]]:
    """Combine the current options with a backup.

    * ``replace``: the devices and buttons of the backup replace the current
      ones;
    * otherwise they are added; a device already present is kept unless
      ``overwrite``; a device whose id or additional ids are used by another
      device is skipped.

    Returns (new options, report) where the report lists ``added``,
    ``updated`` and ``skipped`` ids.
    """
    report: dict[str, list[str]] = {"added": [], "updated": [], "skipped": []}
    result: dict[str, Any] = {key: dict(value) for key, value in current.items()}

    if replace:
        for key in (*DEVICE_OPTION_KEYS, OPT_BUTTONS):
            result[key] = dict(imported.get(key, {}))
            report["added"].extend(result[key])
    else:
        # Every id already in use -> (key, primary id)
        used: dict[str, tuple[str, str]] = {}
        for key in DEVICE_OPTION_KEYS:
            for device_id, config in result.get(key, {}).items():
                for any_id in _ids(device_id, config):
                    used[any_id] = (key, device_id)

        for key in DEVICE_OPTION_KEYS:
            target = result.setdefault(key, {})
            for device_id, config in imported.get(key, {}).items():
                owners = {used[i] for i in _ids(device_id, config) if i in used} - {
                    (key, device_id)
                }
                if owners:
                    report["skipped"].append(device_id)
                    continue
                if device_id in target:
                    if not overwrite or target[device_id] == config:
                        if target[device_id] != config:
                            report["skipped"].append(device_id)
                        continue
                    report["updated"].append(device_id)
                else:
                    report["added"].append(device_id)
                target[device_id] = config
                for any_id in _ids(device_id, config):
                    used[any_id] = (key, device_id)

        buttons = result.setdefault(OPT_BUTTONS, {})
        for button_id, config in imported.get(OPT_BUTTONS, {}).items():
            if button_id in buttons and not overwrite:
                if buttons[button_id] != config:
                    report["skipped"].append(button_id)
                continue
            report["updated" if button_id in buttons else "added"].append(button_id)
            buttons[button_id] = config

    if include_settings and imported.get(OPT_SETTINGS):
        result[OPT_SETTINGS] = dict(imported[OPT_SETTINGS])
    return result, report


def read_backup_file(path: str) -> str:
    with open(path, encoding="utf-8") as file:
        return file.read()


def write_backup_file(folder: str, name: str, text: str) -> str:
    """Write a backup in ``folder`` (created if needed); return its path."""
    import os

    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, name)
    with open(path, "w", encoding="utf-8") as file:
        file.write(text)
    return path
