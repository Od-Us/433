"""Constants for the RFLink UI integration."""

DOMAIN = "rflink_ui"
# Folder (in the HA configuration directory) of the configuration backups.
BACKUP_DIR = "rf433link"
# Displayed name (the technical domain stays rflink_ui).
DEFAULT_TITLE = "RF433Link"

# Options keys holding the configured devices, and the platform of each.
OPT_SWITCHES = "switches"
OPT_SENSORS = "sensors"
OPT_BINARY_SENSORS = "binary_sensors"
OPT_LIGHTS = "lights"
OPT_COVERS = "covers"
OPT_EVENTS = "events"
OPT_SETTINGS = "settings"
# Commands re-emitted by button entities: {button_id: {name, command,
# device_id, device_name}}
OPT_BUTTONS = "buttons"
BUTTON_UNIQUE_ID_PREFIX = "rflink_button_"

DEVICE_OPTION_KEYS = (
    OPT_SWITCHES,
    OPT_SENSORS,
    OPT_BINARY_SENSORS,
    OPT_LIGHTS,
    OPT_COVERS,
    OPT_EVENTS,
)

CONF_REPEATS = "repeats"
# Minutes of disconnection before a repair issue is raised (0: never).
CONF_ALERT_AFTER = "alert_after"
DEFAULT_ALERT_AFTER = 5
ISSUE_DISCONNECTED = "gateway_disconnected"
# Home Assistant action of an ESPHome node transmitting raw codes
# (remote_transmitter.transmit_raw), e.g. esphome.rf433_esp8266_send_raw.
CONF_ESPHOME_ACTION = "esphome_action"
# Frame repetitions sent to the ESPHome transmitter, and the pause between
# them: remotes repeat each frame several times, receivers often need it.
CONF_ESP_REPEATS = "esp_repeats"
CONF_ESP_GAP = "esp_gap"
DEFAULT_ESP_REPEATS = 6
# Per device / virtual remote overrides of the two repetition settings
# (stored in the device config, or in each button of a virtual remote).
CONF_TX_REPEATS = "tx_repeats"
CONF_TX_ESP_REPEATS = "tx_esp_repeats"
# Transmitter of a device / button: RFLink gateway (default) or ESPHome.
CONF_TX_VIA = "tx_via"
TX_RFLINK = "rflink"
# Device types sending commands (the others only receive).
TX_KEYS = (OPT_SWITCHES, OPT_LIGHTS, OPT_COVERS)
DEFAULT_ESP_GAP = 7000  # µs
ESPHOME_CODE_FIELD = "code"
TRANSPORT_ESPHOME = "esphome"
DEFAULT_REPEATS = 1

# Unique id prefix of each entity kind (kept identical to previous releases so
# existing entities keep their history and customisations).
UNIQUE_ID_PREFIXES = {
    OPT_SWITCHES: "rflink_switch_",
    OPT_BINARY_SENSORS: "rflink_binary_sensor_",
    OPT_LIGHTS: "rflink_light_",
    OPT_COVERS: "rflink_cover_",
    OPT_EVENTS: "rflink_event_",
}
SENSOR_UNIQUE_ID_PREFIX = "rflink_sensor_"

EVENT_RECEIVED = f"{DOMAIN}_received"


def signal_update(entry_id: str, device_id: str) -> str:
    """Dispatcher signal for packets of one device on one gateway."""
    return f"{DOMAIN}_{entry_id}_update_{device_id}"


def signal_remote(entry_id: str, remote_id: str) -> str:
    """Dispatcher signal for all command packets of one remote (any button)."""
    return f"{DOMAIN}_{entry_id}_remote_{remote_id}"


def signal_command_rx(entry_id: str) -> str:
    """Gateway command equivalent to a received packet (``10;...;``)."""
    return f"{DOMAIN}_{entry_id}_command_rx"


# A stored button shown as a light or a switch: ``entity`` = light / switch,
# ``off_button`` = id of the button turning it off (none: same signal, toggle);
# that button carries ``off_of`` = id of the light / switch and is not shown.
CONF_ENTITY = "entity"
# Relay mode: received commands (``10;...;``) that press the button.
CONF_RELAY_FROM = "relay_from"
CONF_OFF_BUTTON = "off_button"
CONF_OFF_OF = "off_of"
REMOTE_ENTITY_UNIQUE_ID_PREFIX = "rflink_remote_entity_"
BUTTONS_EVENT_UNIQUE_ID_PREFIX = "rflink_buttons_event_"


def signal_connection(entry_id: str) -> str:
    """Dispatcher signal for gateway connection changes."""
    return f"{DOMAIN}_{entry_id}_connection"


def device_config_name(config: object, default: str) -> str:
    """Return the name stored for a device (str or dict config)."""
    if isinstance(config, dict):
        return str(config.get("name") or default)
    return str(config or default)
