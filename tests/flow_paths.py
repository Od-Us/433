"""Reach a device, button or remote through "Manage my devices".

The quick lists of the old menu (edit / change id / remove) are gone; tests
written against them name the item the way those lists did:
``[Switch] Kaku_41_1``, ``[cmd] <button id>``, ``[remote] <device id>``.
"""

from custom_components.rflink_ui.config_flow import TYPE_LABELS

ADD_STEPS = ("add_learned", "add_manual", "remote")

_DEVICE_STEP = {"edit": "manage_edit", "modify": "manage_change_id"}
_DEVICE_STEP["remove"] = "manage_delete"
_BUTTON_STEP = {"edit": "edit_button", "remove": "manage_button_delete"}


async def open_step(hass, entry, step):
    """Open a step of the main menu, through "Add" for the add steps."""
    result = await hass.config_entries.options.async_init(entry.entry_id)
    if step in ADD_STEPS:
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "add"}
        )
    return await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": step}
    )


def _page_of_button(options, button_id):
    cfg = options["buttons"][button_id]
    owner = cfg.get("device_id") or f"remote_{button_id}"
    if cfg.get("device_name"):
        return f"remote|{owner}"
    for key in ("switches", "lights", "covers", "binary_sensors", "sensors", "events"):
        if owner in options.get(key, {}):
            return f"device|{key}|{owner}"
    raise AssertionError(f"button {button_id} has no device page")


async def pick(hass, entry, action, selection):
    """``action`` (edit / modify / remove) on an item, via its device page."""
    flows = hass.config_entries.options
    result = await flows.async_init(entry.entry_id)
    result = await flows.async_configure(result["flow_id"], {"next_step_id": "manage"})
    if selection.startswith("[cmd] "):
        button_id = selection[6:]
        page = _page_of_button(entry.options, button_id)
        result = await flows.async_configure(result["flow_id"], {"device": page})
        result = await flows.async_configure(
            result["flow_id"], {"next_step_id": "manage_buttons"}
        )
        result = await flows.async_configure(result["flow_id"], {"button": button_id})
        return await flows.async_configure(
            result["flow_id"], {"next_step_id": _BUTTON_STEP[action]}
        )
    if selection.startswith("[remote] "):
        page = f"remote|{selection[9:]}"
    else:
        label, device_id = selection[1:].split("] ", 1)
        page = f"device|{TYPE_LABELS[label]}|{device_id}"
    result = await flows.async_configure(result["flow_id"], {"device": page})
    assert result["step_id"] == "manage_device", result
    return await flows.async_configure(
        result["flow_id"], {"next_step_id": _DEVICE_STEP[action]}
    )
