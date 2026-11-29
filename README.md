# 🏠 RF433Link for Home Assistant

<img src="custom_components/rflink_ui/brand/icon.png" width="128" alt="RF433Link">

> RF433Link (technical name `rflink_ui`) is a fork of [guanaco0403/Home-Assistant-Rflink-UI](https://github.com/guanaco0403/Home-Assistant-Rflink-UI) with a more reliable gateway link, event entities and on-demand sensors.

[![License](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![HACS Custom](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://hacs.xyz)

## 🔌 Overview

**Home-Assistant-RFLink-UI** is a modern, fully UI-driven custom [Home Assistant](https://www.home-assistant.io) integration for Arduino RFLink gateways. Unlike the legacy YAML-based RFLink integration, this component is configured entirely through the Home Assistant UI and supports dynamic discovery of devices.

This integration uses the `serialx` library for robust, non-blocking asynchronous serial communication and is designed to bring RFLink into the modern era of Home Assistant.


<img width="1117" height="832" alt="image" src="https://github.com/user-attachments/assets/53aaba17-a0ba-4cde-85b3-9cf3529ce602" />

---
## ✨ Features

- 📡 **Connects to any standard Arduino RFLink gateway** via USB/Serial or network sockets (`ser2net`)
- 🔍 **Auto-Discovery Mode**: Discovers recently received signals, displays them as clean device IDs, and lets you choose their entity type (Switch, Cover, Binary Sensor, or Light) and configuration parameters right from the UI!
- ✍️ **Manual Addition**: Add your switches, covers, and sensors manually if you already know their protocol and IDs
- 🔄 **Reliable link**: commands are queued one at a time and each one waits for the gateway acknowledgement (`20;xx;OK;`); a rejected or unacknowledged command is reported as an error instead of silently changing the entity state. PING/PONG watchdog, firmware handshake, automatic reconnection with back-off.
- 🔁 **Signal repetitions**: send each command up to 10 times for receivers with poor reception (Configure → Gateway settings).
- ➕ **No reload when editing devices**: adding, renaming or removing a device updates the entities live, without closing the serial port (which would reboot most Arduino boards).
- 🎛️ **Event entities**: RF remotes, wall buttons and doorbells fire an event on every press, ideal for automations.
- 📻 **Custom Commands**: Send any raw RF command using the `rflink_ui.send_command` service.
- 🟢 **Connection Sensor**: Includes a binary sensor to monitor the gateway's connection status in real-time
- 🧪 **Packet Simulation**: Built-in service (`rflink_ui.simulate_packet`) to inject mock RF packets for easy testing and debugging without physical hardware.

---

## 🏷 Supported Platforms & Entities

- **`cover`** — Creates motorized cover, roller shutter, and blind entities (e.g., Somfy RTS, Brell). Supports Open (`UP`), Close (`DOWN`), and Stop (`STOP`) commands, live movement state tracking (`opening`, `closing`, `stopped`), state restoration, and an optional **invert open/close direction** setting directly in the UI.
- **`sensor`** — Entities are created **on demand**, one per measurement the device actually sends: temperature, humidity, humidity status, pressure, forecast, UV index, illuminance, total rain, rain rate, wind speed / average / gust / direction, wind chill, wind temperature, power and battery (e.g., Oregon Scientific, Cresta, Auriol, Alecto). Unknown fields are kept as attributes. Placeholder entities created by older releases for values a device never sent are cleaned up.
- **`switch`** — Creates control entities for writable RF outlets, relays, and lights (e.g., Kaku, Unitec, Chacon) so you can trigger them or sync their state with physical remotes.
- **`light`** — Creates dimmer and switch-like light entities (e.g., KlikAanKlikUit dimmers, Nexa wall plugs, Livolo switches). Supports brightness dimming level control and offers four configurable light command styles to accommodate different hardware behaviors:
  - **`dimmable`**: Sends direct numeric brightness levels (`0-15`).
  - **`hybrid`**: Sends brightness levels followed by an `ON` command (ideal for devices like the Telldus/Nexa MYCR-250 that need an activation signal to wake up/apply the level).
  - **`switchable`**: Sends only standard `ON` and `OFF` commands (acts like a binary light switch).
  - **`toggle`**: Sends only an `ON` command to cycle/toggle the state.
- **`binary_sensor`** — Covers status monitoring:
  - **Gateway Connection**: A connectivity sensor tracking the serial port connection to the RFLink gateway.
  - **RF Devices**: Any binary state sensor (e.g., PIR motion detectors, door/window opening contacts, smoke detectors, water leak sensors, doorbells). Fully supports configurable `device_class` and `off_delay` for trigger-only sensors.
- **`event`** — Fires an event every time an RF button is pressed (event types `on`, `off`, `all_on`, `all_off`, `up`, `down`, `stop`, `dim`, `pair`, `ring`, `other`). Configure either one button (`Kaku_41_1`) or **every button of a remote** (`Kaku_41`, the pressed button is in the `button` attribute). Doorbells sending `CHIME=` fire `ring`.
- **`radio_frequency`** *(New in Home Assistant 2026.5.0)* — Exposes the main gateway transmitter entity to allow broadcasting custom RF payloads using standard actions.

## ⚠️ Warning
- The entity unique ID is generated using the hardware's protocol and ID (e.g., `rflink_switch_Unitec_1a4a_4`).
- If you remove a device from the integration's Options, the associated entity will be dynamically removed from Home Assistant.
- This integration is built as a complete replacement for the legacy `rflink` component. **Do not run both simultaneously on the same serial port !!!**

---

## 🧪 Requirements

- **Home Assistant 2026.5.4 or newer**
- Python 3.12+
- `serialx>=1.10.0` (automatically installed)

## 📦 Installation

### Option 1: HACS (Recommended for Users)
[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?repository=433&owner=Od-Us&category=integration)

1. Go to **HACS > Integrations > Custom repositories**
2. Add this repo URL: `https://github.com/Od-Us/433`
3. Select category: **Integration**
4. Click **Add**
5. Install the `RF433Link` integration
6. Restart Home Assistant

### Option 2: Manual

1. Download the latest release from GitHub
2. Extract and copy the `rflink_ui` folder into: `/config/custom_components/`
3. Restart Home Assistant

---

## ⚙️ Configuration

### Setup via Home Assistant UI

1. Go to **Settings > Devices & Services > Add Integration**
2. Search for **RF433Link**
3. Select your serial port from the dropdown (e.g., `/dev/ttyUSB0` or `COM3`) — it's recommended to use the `/dev/serial/by-id/...` path if available so device path changes after reboot don't disconnect your gateway.
4. **Network / ser2net setup**: If connecting to a remote RFLink via `ser2net` or network socket, choose **Enter manually** and use the `socket://` scheme:
   * **TCP Socket**: `socket://<IP_OR_HOSTNAME>:<PORT>` (e.g., `socket://192.168.1.50:2001`)
   * **RFC 2217**: `rfc2217://<IP_OR_HOSTNAME>:<PORT>` (e.g., `rfc2217://192.168.1.50:2001`)
5. Submit to connect!

### Adding & Managing Devices (Options Flow)

Once configured, click **Configure** on the integration card to:
- **Add recently detected device**: View signals picked up in the last few minutes and quickly map them to an entity (Switch, Cover, Binary Sensor, or Light).
- **Add device manually**: Manually type in the Protocol and ID (supports custom naming, light dimming styles, and cover direction inversion).
- **Modify device ID**: Rename or remap an existing device's RFLink ID.
- **Remove device**: Delete an existing device from the integration.
- **Signal monitor**: shows the signals exchanged with the gateway, refreshed each time you submit the form.
  - *Decoded*: packets of the protocols recognised by the gateway, with decoded values and the name of the configured device (equivalent to reading the debug logs), plus the commands sent by Home Assistant.
  - *Raw*: every line exchanged with the gateway, unmodified (PING/PONG, acknowledgements, lines that are not RFLink frames). Optionally, the gateway pulse debug mode prints the **pulse sequences** of received signals: `RFUDEBUG` for signals the gateway does not recognise, `RFDEBUG` for all signals. The debug mode is switched off when the window is closed, and after 10 minutes at most.
  - A filter keeps only the lines containing a text.
  - **Select a line** to see its details: decoded fields and the **complete pulse sequence** (every value, with count, min, max and total duration). The complete line is shown in a text field, ready to copy.
  - From the details of a line containing pulses, **try to decode it**: the sequence is split into frames on long silences and decoded as EV1527 / PT2262 (pulse width ~1:3, 24 bits read as 20-bit ID + 4 data bits and as 12 PT2262 tri-state codes), a 30-bit format (pulse width ~1:3: 20-bit ID, 4 check bits equal to the inverse of the 4-bit command, a 01/10 pair, the command; undocumented, checked bit by bit), generic pulse width or pulse distance coding (weather sensors). Identical repeats are counted to give a confidence (a single frame followed by the expected sync silence is also trusted); the expected number of bits can be imposed. For an EV1527 code, the RFLink id is shown (e.g. `EV1527_0A7F71_4`: 20-bit ID padded to 6 hex digits, 4 data bits as the button) and the device or the matching command can be created directly.
  - **ESPHome transmitter** (for signals the RFLink firmware cannot send): set the Home Assistant action of an ESPHome node in *Gateway settings* (an action calling `remote_transmitter.transmit_raw` with a `code` text parameter, e.g. `esphome.rf433_esp8266_send_raw`, see below). Then, from the details of a pulse line, *re-emit the capture* as received, or from a decoding, *emit the best result*: a clean frame rebuilt from the decoded bits with regular durations. Each can be **tested** before creating a **button** entity.
  - From the details, **create a command to re-emit**: a **button** entity that sends the `10;...;` command, attached to a new device (virtual remote) or to a device already configured. The command is pre-filled for recognised command packets and for commands sent by Home Assistant; raw pulses cannot be re-emitted by the standard RFLink firmware. Command buttons are removed from *Remove a device*.
- **Gateway settings**: Number of times each RF command is sent (1–10).
- **Edit a device**: change the name, the **additional IDs** and the type settings (cover direction, light type, binary sensor class and off delay). Changes are applied to the live entities, without removing them: their state never goes through `unavailable`, so automations are not triggered.

### Additional IDs

A device can answer to several RFLink IDs: packets received on any of them update the same entities (a temperature probe whose ID changes when the batteries are replaced, a second remote for the same light...). Commands are always sent with the primary ID.

- In **Edit a device**, compatible IDs received recently are proposed **with their last values** (e.g. `Oregon TempHygro_0B12 — 21.4°C · 48% · bat. OK — first 20:05:12 · last 20:17:40 · 14×`): time of the first and last reception and number of receptions, so you can tell several probes apart. Any other ID can be typed in.
- In the **learning mode**, an unknown ID using the same protocol as a configured device can be added as an additional ID of that device; the last values of both are shown side by side.
- **Change the primary ID** keeps the entities, their history and automations (an additional ID can be promoted to primary).
- Sensors expose the `rflink_id` attribute: the RF ID that sent the last values.

Devices that send trigger-style data (`PIR=`, `SMOKEALERT=`, `CHIME=`) can be added from the learning mode as a binary sensor or an event.

---

## 🛠 Action: `rflink_ui.send_command`

You can manually send any raw RF command through the gateway.

### Example:

```yaml
action: rflink_ui.send_command
target:
  entity_id: radio_frequency.rflink_com3_transmitter  # Replace with your actual transmitter entity ID (e.g. rflink_dev_ttyusb0_transmitter)
data:
  protocol: "Unitec"
  command: "1a4a;4;ON"
```

## 🛠 Action: `rflink_ui.simulate_packet`

You can simulate receiving a raw RFLink packet string in the integration. This is highly useful for testing or auto-discovering devices without physical hardware. With several gateways, `config_entry_id` selects which one receives it (all by default).

### Example:

```yaml
action: rflink_ui.simulate_packet
data:
  packet: "20;01;Kaku;ID=1234abcd;SWITCH=1;CMD=ON;"
```

## 📨 Event: `rflink_ui_received`

Every decoded RF packet, including those of devices that are not configured, is fired on the Home Assistant event bus:

```yaml
trigger:
  - trigger: event
    event_type: rflink_ui_received
    event_data:
      device_id: Kaku_41_1
```

Event data: `config_entry_id`, `device_id`, `protocol`, `type`, `fields` (decoded key/values) and `packet` (raw line).

## 🩺 Gateway diagnostics

The *Connection status* binary sensor exposes the firmware version and counters as attributes: `sent`, `acked`, `no_ack`, `rejected`, `reconnects`.

## 📌 Integration Type & Quality

- Integration Type: hub
- Quality Scale: bronze
- IoT Class: local_push

## 🧑‍💻 Credits

- Original integration by [guanaco0403](https://github.com/guanaco0403/Home-Assistant-Rflink-UI) (MIT).
- This fork (1.3.0+): reliability rework, event entities and dynamic sensors.

## 🪪 License

This project is licensed under the MIT License.

## 📢 Contribute

Pull requests are welcome! If you want to improve signal parsing, add support for more sensor types (like wind/rain), or enhance the config flow — contributions are greatly appreciated.

## 🧪 Testing & Development

This repository includes a dedicated test runner (`scripts/test_runner.py`) that automatically sets up an isolated virtual environment (`.venv_ha_test`), installs the specified Home Assistant version, and configures dependencies.

### Unit tests without Home Assistant

The RFLink parser (`protocol.py`) and the connection hub (`hub.py`) do not depend on Home Assistant and have their own fast test suite:

```bash
python -m pytest tests_unit
```

### Running the Test Runner

* **Run Automated Tests** (default action)
  ```bash
  # Standard command
  python3.14 scripts/test_runner.py

  # On Windows (using the Python Launcher)
  py -3.14 scripts/test_runner.py
  ```

* **Run Live Local Home Assistant** (runs a local HA instance preloaded with the integration)
  ```bash
  # Standard command
  python3.14 scripts/test_runner.py --run

  # On Windows (using the Python Launcher)
  py -3.14 scripts/test_runner.py --run
  ```
  Once the server starts, navigate to `http://localhost:8123` in your browser.

### Advanced Options

| Flag | Description | Default |
| :--- | :--- | :--- |
| `-v`, `--version` | Target Home Assistant version (or `"latest"`) | `2026.5.0` |
| `--port` | Port to run the live Home Assistant instance on | `8123` |
| `--clean` | Force re-creation of the virtual environment | |

*Example (testing a different HA version):*
```bash
py -3.14 scripts/test_runner.py --version 2026.6.0
```

### Code Style & Linting

We use [Ruff](https://beta.ruff.rs/docs/) and [Black](https://github.com/psf/black) to enforce style consistency and linting checks.

* **Lint Checks (Ruff)**
  ```bash
  # Check for issues
  ruff check custom_components/

  # Auto-fix fixable issues
  ruff check custom_components/ --fix
  ```

* **Code Formatting (Black)**
  ```bash
  # Check formatting
  black --check custom_components/

  # Auto-format files
  black custom_components/
  ```

## 📡 ESPHome transmitter

RF433Link calls the configured action with `code` = `330,-1080,330,...` (µs, marks positive, spaces negative). Minimal ESPHome configuration:

```yaml
remote_transmitter:
  pin: GPIO4
  carrier_duty_percent: 100%

api:
  actions:
    - action: send_raw
      variables:
        code: string
      then:
        - remote_transmitter.transmit_raw:
            code: !lambda |-
              std::vector<int32_t> pulses;
              std::string item;
              for (char c : code) {
                if (c == ',') { if (!item.empty()) { pulses.push_back(atoi(item.c_str())); item.clear(); } }
                else if (c != ' ') item += c;
              }
              if (!item.empty()) pulses.push_back(atoi(item.c_str()));
              return pulses;
            repeat:
              times: 10
              wait_time: 10ms
```

The wait between repeats is the silence between frames: frames sent by RF433Link end on their last mark.

