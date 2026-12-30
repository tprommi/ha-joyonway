<div align="center">
<img src="https://raw.githubusercontent.com/alexbde/ha-joyonway/main/custom_components/joyonway/brand/icon.png" width="128" alt="Joyonway Spa Logo" />

# Joyonway Spa for Home Assistant

**Local Home Assistant integration for Joyonway spa controllers via an RS485-to-IP bridge.**

[![HA](https://img.shields.io/badge/Home%20Assistant-2026.1.0%2B-41BDF5.svg?style=for-the-badge&logo=home-assistant&logoColor=white)](https://www.home-assistant.io)
[![Marketplace](https://img.shields.io/badge/Marketplace-Default-41BDF5.svg?style=for-the-badge&logo=home-assistant&logoColor=white)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=alexbde&repository=ha-joyonway&category=integration)
[![License](https://img.shields.io/badge/License-MIT-blue.svg?style=for-the-badge&logo=open-source-initiative&logoColor=white)](https://github.com/alexbde/ha-joyonway/blob/main/LICENSE)
<br/>
[![Release](https://img.shields.io/github/v/release/alexbde/ha-joyonway?style=for-the-badge&color=green&logo=github)](https://github.com/alexbde/ha-joyonway/releases)
[![Tests](https://img.shields.io/github/actions/workflow/status/alexbde/ha-joyonway/tests.yml?style=for-the-badge&label=checks&logo=github)](https://github.com/alexbde/ha-joyonway/actions/workflows/tests.yml)
</div>

## Overview

![Joyonway Spa for Home Assistant Overview](docs/images/overview.png)

This integration brings **local monitoring and control** of **Joyonway** spa controllers into Home Assistant. Communication is purely local via RS485, bridged to your home network through any standard RS485-to-IP Ethernet or WiFi bridge (operating in TCP server mode). No cloud connection, no internet required.

The integration is built with a **modular adapter pattern**, allowing community members to extend support for different controller models (like the P20B29, P23B32, P25B37, P25B85, and others) by defining their specific byte maps and command frame formats.

> **Discussion thread:** [JoyOnWay Spa Control â€” Home Assistant Community](https://community.home-assistant.io/t/joyonway-spa-control/582344)

## Compatibility & Supported Hardware

This integration is designed around a modular model adapter interface to support multiple Joyonway controller models. Since these systems are highly model-specific, integration complexity varies depending on how similar a model's protocol is to the verified reference configuration.

### Support & Integration Effort Rating

Based on community reverse-engineering efforts and sibling codebases, we have mapped the estimated integration difficulty for popular Joyonway models:

| Controller Model | Touchpad Panel | UART Config | Support Status | Integration Difficulty & Assessment |
|---|---|---|---|---|
| **Joyonway P20B29** | PB555 (Segment) | 38400 8N1 | âœ… Supported | **Supported:** P20 family adapter. All read and write commands (independent single-speed pumps, blower, light with colors, ozone toggle, heater, setpoint, datetime schedules) are fully implemented. Manual mode switches (Manual Ozone / Manual Heating) are disabled due to an unresolved byte 13 encoding anomaly â€” Ozone and Heater switches are always available instead. *Note: Verified via unit tests. Any community live testing is highly appreciated!* |
| **Joyonway P23B32** | PB554 (Colour) | 38400 8N1 | âœ… Supported | **Supported:** P23 family adapter. All read and write commands (independent single-speed pumps, blower, light, heater, setpoint, ozone, datetime schedules) are fully implemented. *Note: Verified via unit tests. Any community live testing is highly appreciated!* |
| **Joyonway P25B37** | PB554 (Colour) | 38400 8N1 | âœ… Supported | **Supported:** Shares the P25 family broadcast layout, but utilizes discrete light controls and a variant command context byte. 80 % implemented and tested. |
| **Joyonway P25B85** | PB554 (Colour) | 38400 8N1 | âœ… Supported | **Verified Reference Case:** 100% of read and write commands (pumps, blower, light, heater, setpoint, ozone, datetime schedules) are fully implemented and tested. |
| **Joyonway P69B133** | PB562/PB563/PB565 | 38400 8N1 | â³ High Effort | **High Effort:** Advanced high-performance controller supporting up to four pumps. Uses a completely distinct framing structure, packet layout, timing boundaries, and command builder. |

### Verified Reference Configuration

For a detailed, step-by-step guide on how to wire the RS485 bridge and configure the adapter software for the reference model, see the [Joyonway P25B85 Setup Guide](docs/p25b85_setup.md).

## Features

- **Current temperature** monitoring (Â°C)
- **Setpoint temperature** monitoring (Â°C)
- **Thermostat control** (10Â°C to 40Â°C) with fast debounced slider writes, supporting HVAC modes (`HEAT`/`OFF`) to enable/disable the heater directly
- **Jets/pumps control** â€” supports speed percentage control (0% / 50% / 100%) for dual-speed pumps (e.g. P25B85) or standard ON/OFF controls for models with independent single-speed pumps (e.g. P20B29, P23B32)
- **Manual ozone** switch (CONFIG category) to toggle between Auto and Manual ozone mode, unlocking the **Ozone** ON/OFF switch
- **Manual heating** switch (CONFIG category) to toggle between Auto and Manual heating mode, unlocking the **Heating** ON/OFF switch
- **Light** on/off control
- **Blower (air bubbler, optional hardware)** on/off
- **Heat schedule** â€” 2 time slots with begin/end times and enable/disable
- **Filter schedule** â€” 2 time slots with begin/end times and enable/disable
- **Auto-sync clock** switch (CONFIG category) to automatically align the spa's internal clock when drift exceeds 30 seconds
- **Status sensor** â€” off / standby / circulation / heating / ozone (with dynamic icons)
- **Jets sensor** â€” off / low / high
- **Persistent TCP connection** â€” real-time state updates (~1â€“2 s), automatic reconnect with exponential backoff
- **Optimistic UI** â€” writable entities show immediate feedback; snap back if the spa reports a different state
- **Math-correct CRC-32 generation** â€” all commands are built dynamically using a reverse-engineered CRC-32 algorithm (standard polynomial `0x04C11DB7` with 32-bit word-swap, detailed in [protocol.md](docs/protocol.md)), preventing potential invalid CRC hazards
- **Bus-safe pacing & serialization** â€” write commands are paced relative to the RS485 sync frame to avoid bus collisions, managed via a serialized and coalesced intent queue
- Fully local, no cloud, no internet
- English, French, German, and Polish UI translations

## Installation

### Via Home Assistant Marketplace (recommended)

Starting with Home Assistant 2026.11, the built-in **Marketplace** replaces HACS (no separate store installation or GitHub account required):

1. Open **Settings â†’ Marketplace** in Home Assistant (and accept the community code notice on first use)
2. Search for **Joyonway Spa** and select it
3. Click **Install** and confirm the installation
4. Restart Home Assistant if prompted
5. Go to **Settings â†’ Devices & Services â†’ Add integration** and search for **Joyonway Spa**

[![Open your Home Assistant instance and open a repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=alexbde&repository=ha-joyonway&category=integration)

> **â„¹ï¸ Legacy HACS (Home Assistant 2026.1 â€“ 2026.10):** On versions prior to 2026.11, open **HACS**, search for **Joyonway Spa**, click **â‹® â†’ Download**, restart Home Assistant, and add the integration under **Settings â†’ Devices & Services**. Existing HACS installations migrate to the Marketplace automatically when upgrading to 2026.11+.

### Manual

1. Copy `custom_components/joyonway/` into your HA `config/custom_components/` folder
2. Restart Home Assistant
3. Add the integration via the UI

## Configuration

Once installed, go to **Settings â†’ Devices & Services â†’ Add integration** and search for **Joyonway Spa**.

| Field | Value |
|-------|-------|
| IP address | The IP of your RS485 bridge on the local network |
| TCP port | Bridge listening port (typically `8899`) |

The integration performs a TCP connection test before saving.

> **âš ï¸ Connection note:** The Elfin EW11 supports up to 4 simultaneous TCP connections. Home Assistant uses one; you can still use debug/capture tools in parallel.

## Entities

The integration exposes entities grouped under the standard Home Assistant device cards:

### Controls

| Entity | Platform | Description |
|---|---|---|
| **Thermostat** | Climate | User setpoint and requested mode (`HEAT`/`OFF`) |
| **Jets** | Fan | Jets / pump speed control |
| **Heating** | Switch | Heating manual ON/OFF (available when **Manual heating** is ON) |
| **Ozone** | Switch | Ozone ON/OFF (available when **Manual ozone** is ON) |
| **Light** | Light | Light ON/OFF control with preset effects and color picker (if supported by model) |
| **Blower** | Switch | Air blower / air bubbler ON/OFF (optional hardware) |

### PV heating

PV heating uses a separate target temperature and only takes over when the user thermostat is **Off**, PV heating is enabled, an external process has turned on **PV surplus release**, the bridge is connected, and manual heating is allowed by the controller. The external process decides whether surplus is sufficient; this integration does not measure PV power.

| Entity | Platform | Purpose |
|---|---|---|
| **PV heating** | Switch | Master enable for the feature |
| **PV surplus release** | Switch | Permission controlled by an external automation or process |
| **PV heating target temperature** | Number | Independent PV target, within the controller's supported range |
| **PV heating on delay** | Number | Delay before accepting PV surplus release, default 60 seconds |
| **PV heating off delay** | Number | Delay before revoking PV surplus release, default 60 seconds |
| **PV heating active** | Binary sensor | PV control currently owns the heater; it does not mean the heating element is firing |

The PV surplus release switch shows the requested state immediately. The integration applies it after the configured on or off delay; reversing the switch during that time cancels the pending change. Both delays accept 0â€“600 seconds and default to 60 seconds. External surplus automations should switch the release as soon as their threshold changes, without an additional `for:` delay. A pending change is discarded when the integration unloads or Home Assistant restarts.

On takeover, the integration remembers the user's target, then sends the PV target and enables the heater through the normal intent queue. The user thermostat continues to show **Off** and retains its own target. Turning the user thermostat **On** takes priority and restores its target. Changing the target on the spa display during PV control also hands control to the user thermostat and keeps the new target. An external heater-on transition that does not confirm a PV command activates the user thermostat. Switching the heater off on the spa display lets PV take over again if surplus release is still active. Revoking release or disabling PV heating turns the heater off and restores the user target.

The release switch always starts **Off** after a Home Assistant restart. The saved user thermostat state remains authoritative at startup: if it was **Off** and the first valid spa broadcast reports the heater enabled, the integration sends a heater-off command. It does not infer a user request from an already-on heater at startup. Display actions are detected from subsequent state changes while the integration is running. The integration also remembers PV ownership until a heater-off broadcast confirms shutdown.

If PV heating is explicitly switched off after such a restart, the integration also sends a heater-off command when the user thermostat is off and the spa still reports its heater as enabled. It does not override a user thermostat that is on.

### Sensors

| Entity | Description |
|---|---|
| **Current temperature** | Current water temp in Â°C |
| **Setpoint temperature** | Current target temperature in Â°C |
| **Heating element active** (Binary Sensor) | Controller feedback that the heating element relay is active |
| **Status** | Current operational status (`off`, `standby`, `circulation`, `heating`, `ozone`) with dynamic icons |
| **Jets** | Current jets speed state (`off`, `low`, `high`) |
| **Calculated power** | Estimated active power in watts, calculated from the active spa components |

### Configuration

These entities allow managing the schedules and operating modes of the spa:

| Entity | Platform | Description |
|---|---|---|
| **Manual ozone** | Switch | Toggle Ozone Mode between Auto and Manual |
| **Manual heating** | Switch | Toggle Heating Mode between Auto and Manual |
| **Auto-sync clock** | Switch | Enable/disable automatic clock sync |
| **Heat slot 1/2** | Switch | Enable/disable heating schedule slots |
| **Filter slot 1/2** | Switch | Enable/disable filtration schedule slots |
| **Heat slot 1/2 begin/end** | Time | Heating schedule start and end times (HH:MM) |
| **Filter slot 1/2 begin/end** | Time | Filtration schedule start and end times (HH:MM) |
| **Pump low / circulation power** | Number | Estimated watts while jets are low or circulation is active (default: 370 W) |
| **Pump high power** | Number | Estimated watts while jets are high (default: 2100 W) |
| **Heating power** | Number | Estimated watts while heating is active (default: 2780 W) |
| **Ozone power** | Number | Estimated watts while ozone is active (default: 20 W) |
| **Light power** | Number | Estimated watts while the light is active (default: 5 W) |

The calculated power is an estimate based on these configurable component values, not a measured electrical reading. The defaults match the former Home Assistant template calculation.

### Diagnostics

These sensors monitor connection health and expose raw registers for advanced troubleshooting:

| Entity | Platform | Description |
|---|---|---|
| **RS485 bridge** | Binary Sensor | Strict TCP connectivity to the IP bridge (enabled by default) |
| **Date & time** | Sensor | Controller internal date/time as a timestamp sensor (disabled by default) |
| **Heater byte (raw)** | Sensor | Raw byte 14 value shown as hex (e.g. `0x40`, disabled by default) |
| **Jets byte (raw)** | Sensor | Raw byte 12 value shown as hex (e.g. `0x00`, disabled by default) |
| **Ozone mode byte (raw)** | Sensor | Raw byte 13 value shown as hex (e.g. `0x80`, disabled by default) |
| **Activity byte (raw)** | Sensor | Raw byte 28 value shown as hex (e.g. `0x08`, disabled by default) |
| **Light/cycle byte (raw)** | Sensor | Raw byte 17 value shown as hex (e.g. `0x80`, disabled by default) |
| **Frame length** | Sensor | Logical post-unescape frame length in bytes (disabled by default) |
| **Unmapped bytes hash** | Sensor | MD5 fingerprint hash of all unmapped broadcast registers (disabled by default) |

## Contributions & Development

This integration is built as a collaborative community-oriented project! We welcome all contributions, whether it is reverse-engineering new controller models, submitting bug fixes, or improving translations.

For guidelines on setting up your development environment, running unit/simulation tests, reverse-engineering raw telemetry, or understanding the internal architecture, please see the [Contribution & Developer Guide](CONTRIBUTING.md).

## Related Projects

- **[ha-joyonway-p23b32](https://github.com/KnapTheBuilder/ha-joyonway-p23b32)** â€” HA integration for the P23B32 controller (by christopheknap)
- **[joyonway-frame-analyzer](https://github.com/KnapTheBuilder/joyonway-frame-analyzer)** â€” Browser-based frame analysis tool for all Joyonway models

## Credits

| Contributor                                                  | Contribution                                                                                     |
|--------------------------------------------------------------|--------------------------------------------------------------------------------------------------|
| **[c0mpleX](https://community.home-assistant.io/u/c0mplex)** | Frame samples and community discussion                                                           |
| **[christopheknap](https://github.com/KnapTheBuilder)**      | P23B32 HACS integration, command frame captures, frame analyzer tool                             |
| **[felixwe710](https://github.com/felixwe710)**              | Controller board v1.6 broadcast frame (`0x06`) enabling lenient board version matching          |
| **[Gaet78](https://community.home-assistant.io/u/gaet78)**   | P69B133 integration                                                                              |
| **[gordontervit](https://github.com/gordontervit)**          | P25B85 board v1.5 broadcast frame (`0x05`), `0x00` heater byte offset and color light findings  |
| **[KDy](https://community.home-assistant.io/u/kdy)**         | Baud rate discovery (oscilloscope), initial P25B85 byte map, pseudo-escape mechanism, CRC safety warning, RS485 bus sync/collision avoidance discovery, HA startup bootstrap timeout report and fix |
| **[sergiu.balota](https://community.home-assistant.io/u/sergiu.balota)** | P20B29 broadcast signature variant (`0x06`) and heater state check fix |
| **[svmdevelopment](https://github.com/svmdevelopment)**      | P23B32 escaped broadcast captures leading to universal full-frame unescaping                    |
| **[tprommi](https://github.com/tprommi)**                    | P25B37 light/jets command captures, background reader/reconnect tasks, `hvac_mode` support in `climate.set_temperature`, naw]´ë‹h‘éì¶»§q«^u…Ñ„ˆèì(€€€€€€€€€€‰µ½‘•°ˆè€‰5½“¡±”‘Ô½¹ÑËÑ±•ÕÈˆ(€€€€€€€ô(€€€€€ô°(€€€€€€‰µ½‘•±}½¹™¥Éµ}µ…¹Õ…°ˆèì(€€€€€€€€‰Ñ¥Ñ±”ˆè€‰½¹™¥Éµ•È±”µ½“¡±”‘ÔÍÁ„ˆ°(€€€€€€€€‰‘•ÍÉ¥ÁÑ¥½¸ˆè€‹Šjƒ¾â<Y½ÑÉ”µ½“¡±”‘”½¹ÑËÑ±•ÕÈ¸„Á…ÌÁÔƒ©ÑÉ”¥‘•¹Ñ¥™§¤…ÕÑ½µ…Ñ¥ÅÕ•µ•¹Ğ¸Y•Õ¥±±•è±”Ï¥±•Ñ¥½¹¹•Èµ…¹Õ•±±•µ•¹Ğ¹q¹q¸©½¹Í•¥°€èÁ½ÕÈÑÉ½ÕÙ•ÈÙ½ÑÉ”µ½“¡±”°…¥‘•èƒ€€¨©5•¹Ô¨¨€ø€¨©M•Ğ¨¨€ø€¨©‰½ÕĞ¨¨ÍÕÈ°Ÿ¥É…¸‘”Ù½ÑÉ”Á…Û¤Ñ…Ñ¥±”°•Ğ™…¥Ñ•Ì“¥™¥±•ÈÙ•ÉÌ±”¡…ÕĞ½Ô±”‰…Ì‘”±„Á…”¸½¹ÍÕ±Ñ•èm¹½ÑÉ”I5t¡íÉ•…‘µ•}ÕÉ±ô¤Á½ÕÈÁ±ÕÌ‘”“¥Ñ…¥±Ì¸©q¹q¸©M¤Ù½ÑÉ”µ½“¡±”¸•ÍĞÁ…ÌË¥Á•ÉÑ½É§¤°Ù•Õ¥±±•èm½ÕÙÉ¥ÈÕ¸Ñ¥­•Ğ¥Ñ!Õ‰t¡í¥ÍÍÕ•Í}ÕÉ±ô¤Á½ÕÈ‘•µ…¹‘•È‘”°…¥‘”¸¨ˆ°(€€€€€€€€‰‘…Ñ„ˆèì(€€€€€€€€€€‰µ½‘•°ˆè€‰5½“¡±”‘Ô½¹ÑËÑ±•ÕÈˆ(€€€€€€€ô(€€€€€ô°(€€€€€€‰É•½¹™¥ÕÉ”ˆèì(€€€€€€€€‰Ñ¥Ñ±”ˆè€‰I•½¹™¥ÕÉ•È±”½¹ÑËÑ±•ÕÈ‘ÔÍÁ„ˆ°(€€€€€€€€‰‘•ÍÉ¥ÁÑ¥½¸ˆè€‰5•ÑÑÉ”ƒ€©½ÕÈ±”µ½“¡±”½¹™¥ÕË¤‘”Ù½ÑÉ”½¹ÑËÑ±•ÕÈ)½å½¹İ…ä¹q¹q¸©½¹Í•¥°€èÁ½ÕÈÑÉ½ÕÙ•ÈÙ½ÑÉ”µ½“¡±”°…¥‘•èƒ€€¨©5•¹Ô¨¨€ø€¨©M•Ğ¨¨€ø€¨©‰½ÕĞ¨¨ÍÕÈ°Ÿ¥É…¸‘”Ù½ÑÉ”Á…Û¤Ñ…Ñ¥±”°•Ğ™…¥Ñ•Ì“¥™¥±•ÈÙ•ÉÌ±”¡…ÕĞ½Ô±”‰…Ì‘”±„Á…”¸½¹ÍÕ±Ñ•èm¹½ÑÉ”I5t¡íÉ•…‘µ•}ÕÉ±ô¤Á½ÕÈÁ±ÕÌ‘”“¥Ñ…¥±Ì¸©q¹q¸©M¤Ù½ÑÉ”µ½“¡±”¸•ÍĞÁ…ÌË¥Á•ÉÑ½É§¤°Ù•Õ¥±±•èm½ÕÙÉ¥ÈÕ¸Ñ¥­•Ğ¥Ñ!Õ‰t¡í¥ÍÍÕ•Í}ÕÉ±ô¤Á½ÕÈ‘•µ…¹‘•È‘”°…¥‘”¸¨ˆ°(€€€€€€€€‰‘…Ñ„ˆèì(€€€€€€€€€€‰µ½‘•°ˆè€‰5½“¡±”‘Ô½¹ÑËÑ±•ÕÈˆ(€€€€€€€ô(€€€€€ô(€€€ô°(€€€€‰•ÉÉ½Èˆèì(€€€€€€‰…¹¹½Ñ}½¹¹•Ğˆè€‰%µÁ½ÍÍ¥‰±”‘”Í”½¹¹•Ñ•È…ÔÁ½¹ĞILĞàÔ¸[¥É¥™¥•è°%@°±”Á½ÉĞ•ĞÅÕ”±”Á½¹Ğ•ÍĞ…±±Õ·¤¸ÍÍÕÉ•èµÙ½ÕÌÅÔ…ÕÕ¸…ÕÑÉ”±¥•¹Ğ€¡…ÁÀÓ¥³¥Á¡½¹”°…ÕÑÉ”¥¹Ó¥É…Ñ¥½¸¤¸•ÍĞ½¹¹•Ó¤¸ˆ(€€€ô°(€€€€‰…‰½ÉĞˆèì(€€€€€€‰…±É•…‘å}½¹™¥ÕÉ•ˆè€‰”Á½¹Ğ•ÍĞ“¥«€½¹™¥ÕË¤¸ˆ°(€€€€€€‰É•½¹™¥ÕÉ•}ÍÕ•ÍÍ™Õ°ˆè€‰5½“¡±”µ¥Ìƒ€©½ÕÈ…Ù•ŒÍÕ¡Ì¸ˆ°(€€€€€€‰Õ¹ÍÕÁÁ½ÉÑ•‘}‰½…É‘}Ù•ÉÍ¥½¸ˆè€‹Šjƒ¾â<Y•ÉÍ¥½¸‘”…ÉÑ”½¹ÑËÑ±•ÕÈ¹½¸ÁÉ¥Í”•¸¡…É”€è€¨©íÙ•ÉÍ¥½¹ô¨¨¹q¹q¹Y½ÑÉ”½¹ÑËÑ±•ÕÈ€¨©íµ½‘•±ô¨¨„ƒ¥Ó¤É•½¹¹Ô•ĞÙ½ÑÉ”‰‰±…”°Ù½ÑÉ”Á½¹Ğ•ĞÙ½ÑÉ”“¥‰¥Ğ•¸‰…Õ‘Ì™½¹Ñ¥½¹¹•¹Ğ½ÉÉ•Ñ•µ•¹ĞƒŠPµ…¥Ì•ÑÑ”Ù•ÉÍ¥½¸‘”…ÉÑ”¸„©…µ…¥Ìƒ¥Ó¤Û¥É¥™§¥”°Í„ÍÑÉÕÑÕÉ”‘”‘½¹»¥•Ì•ÍĞ‘½¹Œ¥¹½¹¹Õ”•ĞÍ„±•ÑÕÉ”Á½ÕÉÉ…¥Ğ¹”Á…Ìƒ©ÑÉ”™¥…‰±”¹q¹q¹Y•Õ¥±±•èm½ÕÙÉ¥ÈÕ¸Ñ¥­•Ğ¥Ñ!Õ‰t¡í¥ÍÍÕ•Í}ÕÉ±ô¤•¸¥¹‘¥ÅÕ…¹ĞÙ½ÌÙ•ÉÍ¥½¹Ì‘”…ÉÑ”•Ğ‘”Á…¹¹•…Ô€£¥É…¸Ñ…Ñ¥±”€è€¨©5•¹Ô¨¨€ø€¨©M•Ğ¨¨€ø€¨©‰½ÕĞ¨¨¤…™¥¸ÅÕ”±„ÁÉ¥Í”•¸¡…É”ÁÕ¥ÍÍ”ƒ©ÑÉ”…©½ÕÓ¥”¸1„ÑÉ…µ”‰ÉÕÑ”„ƒ¥Ó¤ƒ¥É¥Ñ”‘…¹Ì±”©½ÕÉ¹…°‘”!½µ”ÍÍ¥ÍÑ…¹Ğ¸ˆ(€€€ô(€ô°(((€€‰•¹Ñ¥Ñäˆèì(€€€€‰Í•¹Í½Èˆèì(€€€€€€‰ÕÉÉ•¹Ñ}Ñ•µÁ•É…ÑÕÉ”ˆèì€‰¹…µ”ˆè€‰Q•µÃ¥É…ÑÕÉ”…ÑÕ•±±”ˆô°(€€€€€€‰Í•ÑÁ½¥¹Ğˆèì€‰¹…µ”ˆè€‰Q•µÃ¥É…ÑÕÉ”‘”½¹Í¥¹”ˆô°(€€€€€€‰ÍÑ…ÑÕÌˆèì(€€€€€€€€‰¹…µ”ˆè€‰MÑ…ÑÕĞˆ°(€€€€€€€€‰ÍÑ…Ñ”ˆèì(€€€€€€€€€€‰½™˜ˆè€‰ÉË©Ğˆ°(€€€€€€€€€€‰ÍÑ…¹‘‰äˆè€‰Y•¥±±”ˆ°(€€€€€€€€€€‰¥ÉÕ±…Ñ¥½¸ˆè€‰¥ÉÕ±…Ñ¥½¸ˆ°(€€€€€€€€€€‰¡•…Ñ¥¹œˆè€‰¡…Õ™™…”ˆ°(€€€€€€€€€€‰½é½¹”ˆè€‰=é½¹”ˆ°(€€€€€€€€€€‰Õ¹­¹½İ¸ˆè€‰%¹½¹¹Ôˆ(€€€€€€€ô(€€€€€ô°(€€€€€€‰©•ÑÌˆèì(€€€€€€€€‰¹…µ”ˆè€‰)•ÑÌˆ°(€€€€€€€€‰ÍÑ…Ñ”ˆèì(€€€€€€€€€€‰½™˜ˆè€‰ÉË©Ğˆ°(€€€€€€€€€€‰±½Üˆè€‰…¥‰±”ˆ°(€€€€€€€€€€‰¡¥ ˆè€‹%±•Û¤ˆ(€€€€€€€ô(€€€€€ô°(€€€€€€‰©•ÑÍ}±•™Ğˆèì(€€€€€€€€‰¹…µ”ˆè€‰)•ÑÌ…Õ¡”ˆ°(€€€€€€€€‰ÍÑ…Ñ”ˆèì(€€€€€€€€€€‰½™˜ˆè€‰ÉË©Ğˆ°(€€€€€€€€€€‰±½Üˆè€‰…¥‰±”ˆ°(€€€€€€€€€€‰¡¥ ˆè€‹%±•Û¤ˆ(€€€€€€€ô(€€€€€ô°(€€€€€€‰©•ÑÍ}É¥¡Ğˆèì(€€€€€€€€‰¹…µ”ˆè€‰)•ÑÌ‘É½¥Ğˆ°(€€€€€€€€‰ÍÑ…Ñ”ˆèì(€€€€€€€€€€‰½™˜ˆè€‰ÉË©Ğˆ°(€€€€€€€€€€‰±½Üˆè€‰…¥‰±”ˆ°(€€€€€€€€€€‰¡¥ ˆè€‹%±•Û¤ˆ(€€€€€€€ô(€€€€€ô°(€€€€€€‰ÍÁ…}‘…Ñ•Ñ¥µ”ˆèì€‰¹…µ”ˆè€‰…Ñ”€˜¡•ÕÉ”ˆô°(€€€€€€‰¡•…Ñ•É}‰åÑ•}É…Üˆèì€‰¹…µ”ˆè€‰=Ñ•Ğ¡…Õ™™…”€¡‰ÉÕĞ¤ˆô°(€€€€€€‰©•ÑÍ}‰åÑ•}É…Üˆèì€‰¹…µ”ˆè€‰=Ñ•Ğ©•ÑÌ€¡‰ÉÕĞ¤ˆô°(€€€€€€‰½é½¹•}µ½‘•}‰åÑ•}É…Üˆèì€‰¹…µ”ˆè€‰=Ñ•Ğµ½‘”½é½¹”€¡‰ÉÕĞ¤ˆô°(€€€€€€‰…Ñ¥Ù¥Ñå}‰åÑ•}É…Üˆèì€‰¹…µ”ˆè€‰=Ñ•Ğ…Ñ¥Ù¥Ó¤€¡‰ÉÕĞ¤ˆô°(€€€€€€‰±¥¡Ñ}å±•}‰åÑ•}É…Üˆèì€‰¹…µ”ˆè€‰=Ñ•Ğ±Õµ§¡É”½å±”€¡‰ÉÕĞ¤ˆô°(€€€€€€‰™É…µ•}±•¹Ñ ˆèì€‰¹…µ”ˆè€‰1½¹Õ•ÕÈ‘”ÑÉ…µ”ˆô°(€€€€€€‰Õ¹µ…ÁÁ•‘}‰åÑ•Í}¡…Í ˆèì€‰¹…µ”ˆè€‰!…¡…”‘•Ì½Ñ•ÑÌ¹½¸µ…ÁÃ¥Ìˆô°(€€€€€€‰…±Õ±…Ñ•‘}Á½İ•Èˆèì€‰¹…µ”ˆè€‰AÕ¥ÍÍ…¹”…±Õ³¥”ˆô(€€€ô°(€€€€‰‰¥¹…Éå}Í•¹Í½Èˆèì(€€€€€€‰ÁÙ}¡•…Ñ¥¹}…Ñ¥Ù”ˆèì€‰¹…µ”ˆè€‰¡…Õ™™…”Á¡½Ñ½Ù½±Ñ‡½ÅÕ”…Ñ¥˜ˆô°(€€€€€€‰‰É¥‘•}½¹¹•Ñ¥Ù¥Ñäˆèì€‰¹…µ”ˆè€‰A½¹ĞILĞàÔˆô°(€€€€€€‰¡•…Ñ•É}…Ñ¥Ù”ˆèì€‰¹…µ”ˆè€‰¡…Õ™™…”…Ñ¥˜ˆô(€€€ô°(€€€€‰™…¸ˆèì(€€€€€€‰©•ÑÌˆèì€‰¹…µ”ˆè€‰)•ÑÌˆô°(€€€€€€‰©•ÑÍ}±•™Ğˆèì€‰¹…µ”ˆè€‰)•ÑÌ…Õ¡”ˆô°(€€€€€€‰©•ÑÍ}É¥¡Ğˆèì€‰¹…µ”ˆè€‰)•ÑÌ‘É½¥Ğˆô(€€€ô°(€€€€‰Íİ¥Ñ ˆèì(€€€€€€‰ÁÙ}¡•…Ñ¥¹}•¹…‰±•ˆèì€‰¹…µ”ˆè€‰¡…Õ™™…”Á¡½Ñ½Ù½±Ñ‡½ÅÕ”ˆô°(€€€€€€‰ÁÙ}¡•…Ñ¥¹}É•±•…Í”ˆèì€‰¹…µ”ˆè€‰ÕÑ½É¥Í…Ñ¥½¸ÍÕÉÁ±ÕÌÁ¡½Ñ½Ù½±Ñ‡½ÅÕ”ˆô°(€€€€€€‰¡•…Ñ•Èˆèì€‰¹…µ”ˆè€‰¡…Õ™™…”ˆô°(€€€€€€‰½é½¹”ˆèì€‰¹…µ”ˆè€‰=é½¹”ˆô°(€€€€€€‰‰±½İ•Èˆèì€‰¹…µ”ˆè€‰M½Õ™™±•ÕÈ…¥Èˆô°(€€€€€€‰…ÕÑ½}Íå¹}±½¬ˆèì€‰¹…µ”ˆè€‰Må¹¡É½¹¥Í…Ñ¥½¸…ÕÑ½µ…Ñ¥ÅÕ”‘”°¡½É±½”ˆô°(€€€€€€‰µ…¹Õ…±}½é½¹”ˆèì€‰¹…µ”ˆè€‰=é½¹”µ…¹Õ•°ˆô°(€€€€€€‰µ…¹Õ…±}¡•…Ñ¥¹œˆèì€‰¹…µ”ˆè€‰¡…Õ™™…”µ…¹Õ•°ˆô°(€€€€€€‰¡•…Ñ}Í±½ĞÅ}•¹…‰±•ˆèì€‰¹…µ”ˆè€‰¡…Õ™™…”Ë¥¹•…Ô€Äˆô°(€€€€€€‰¡•…Ñ}Í±½ĞÉ}•¹…‰±•ˆèì€‰¹…µ”ˆè€‰¡…Õ™™…”Ë¥¹•…Ô€Èˆô°(€€€€€€‰™¥±Ñ•É}Í±½ĞÅ}•¹…‰±•ˆèì€‰¹…µ”ˆè€‰¥±ÑÉ…Ñ¥½¸Ë¥¹•…Ô€Äˆô°(€€€€€€‰™¥±Ñ•É}Í±½ĞÉ}•¹…‰±•ˆèì€‰¹…µ”ˆè€‰¥±ÑÉ…Ñ¥½¸Ë¥¹•…Ô€Èˆô(€€€ô°(€€€€‰¹Õµ‰•Èˆèì(€€€€€€‰ÁÙ}¡•…Ñ¥¹}Í•ÑÁ½¥¹Ğˆèì€‰¹…µ”ˆè€‰Q•µÃ¥É…ÑÕÉ”¥‰±”‘Ô¡…Õ™™…”Á¡½Ñ½Ù½±Ñ‡½ÅÕ”ˆô°(€€€€€€‰ÁÙ}¡•…Ñ¥¹}½¹}‘•±…äˆèì€‰¹…µ”ˆè€‰¥±…¤“Še…Ñ¥Ù…Ñ¥½¸‘Ô¡…Õ™™…”AXˆô°(€€€€€€‰ÁÙ}¡•…Ñ¥¹}½™™}‘•±…äˆèì€‰¹…µ”ˆè€‰¥±…¤‘”“¥Í…Ñ¥Ù…Ñ¥½¸‘Ô¡…Õ™™…”AXˆô°(€€€€€€‰Á½İ•É}ÁÕµÁ}±½Üˆèì€‰¹…µ”ˆè€‰AÕ¥ÍÍ…¹”Á½µÁ”‰…ÍÍ”€¼¥ÉÕ±…Ñ¥½¸ˆô°(€€€€€€‰Á½İ•É}ÁÕµÁ}¡¥ ˆèì€‰¹…µ”ˆè€‰AÕ¥ÍÍ…¹”Á½µÁ”¡…ÕÑ”ˆô°(€€€€€€‰Á½İ•É}¡•…Ñ¥¹œˆèì€‰¹…µ”ˆè€‰AÕ¥ÍÍ…¹”¡…Õ™™…”ˆô°(€€€€€€‰Á½İ•É}½é½¹”ˆèì€‰¹…µ”ˆè€‰AÕ¥ÍÍ…¹”½é½¹”ˆô°(€€€€€€‰Á½İ•É}±¥¡Ğˆèì€‰¹…µ”ˆè€‰AÕ¥ÍÍ…¹”ƒ¥±…¥É…”ˆô(€€€ô°(€€€€‰Ñ¥µ”ˆèì(€€€€€€‰¡•…Ñ}Í±½ĞÅ}ÍÑ…ÉĞˆèì€‰¹…µ”ˆè€‰¡…Õ™™…”Ë¥¹•…Ô€Ä“¥‰ÕĞˆô°(€€€€€€‰¡•…Ñ}Í±½ĞÅ}•¹ˆèì€‰¹…µ”ˆè€‰¡…Õ™™…”Ë¥¹•…Ô€Ä™¥¸ˆô°(€€€€€€‰¡•…Ñ}Í±½ĞÉ}ÍÑ…ÉĞˆèì€‰¹…µ”ˆè€‰¡…Õ™™…”Ë¥¹•…Ô€È“¥‰ÕĞˆô°(€€€€€€‰¡•…Ñ}Í±½ĞÉ}•¹ˆèì€‰¹…µ”ˆè€‰¡…Õ™™…”Ë¥¹•…Ô€È™¥¸ˆô°(€€€€€€‰™¥±Ñ•É}Í±½ĞÅ}ÍÑ…ÉĞˆèì€‰¹…µ”ˆè€‰¥±ÑÉ…Ñ¥½¸Ë¥¹•…Ô€Ä“¥‰ÕĞˆô°(€€€€€€‰™¥±Ñ•É}Í±½ĞÅ}•¹ˆèì€‰¹…µ”ˆè€‰¥±ÑÉ…Ñ¥½¸Ë¥¹•…Ô€Ä™¥¸ˆô°(€€€€€€‰™¥±Ñ•É}Í±½ĞÉ}ÍÑ…ÉĞˆèì€‰¹…µ”ˆè€‰¥±ÑÉ…Ñ¥½¸Ë¥¹•…Ô€È“¥‰ÕĞˆô°(€€€€€€‰™¥±Ñ•É}Í±½ĞÉ}•¹ˆèì€‰¹…µ”ˆè€‰¥±ÑÉ…Ñ¥½¸Ë¥¹•…Ô€È™¥¸ˆô(€€€ô°(€€€€‰±¥µ…Ñ”ˆèì(€€€€€€‰Ñ¡•Éµ½ÍÑ…Ğˆèì€‰¹…µ”ˆè€‰Q¡•Éµ½ÍÑ…Ğˆô(€€€ô°(€€€€‰±¥¡Ğˆèì(€€€€€€‰±¥¡Ğˆèì(€€€€€€€€‰¹…µ”ˆè€‰1Õµ§¡É”ˆ°(€€€€€€€€‰ÍÑ…Ñ•}…ÑÑÉ¥‰ÕÑ•Ìˆèì(€€€€€€€€€€‰•™™•Ğˆèì(€€€€€€€€€€€€‰¹…µ”ˆè€‰™™•Ğˆ°(€€€€€€€€€€€€‰ÍÑ…Ñ”ˆèì(€€€€€€€€€€€€€€‰…ÕÑ¼ˆè€‰ÕÑ½µ…Ñ¥ÅÕ”ˆ°(€€€€€€€€€€€€€€‰É•ˆè€‰I½Õ”ˆ°(€€€€€€€€€€€€€€‰É••¸ˆè€‰Y•ÉĞˆ°(€€€€€€€€€€€€€€‰å•±±½Üˆè€‰)…Õ¹”ˆ°(€€€€€€€€€€€€€€‰‰±Õ”ˆè€‰	±•Ôˆ°(€€€€€€€€€€€€€€‰ÁÕÉÁ±”ˆè€‰Y¥½±•Ğˆ°(€€€€€€€€€€€€€€‰å…¸ˆè€‰å…¸ˆ°(€€€€€€€€€€€€€€‰İ¡¥Ñ”ˆè€‰	±…¹Œˆ(€€€€€€€€€€€ô(€€€€€€€€€ô(€€€€€€€ô(€€€€€ô(€€€ô(€ô°(€€‰•á•ÁÑ¥½¹Ìˆèì(€€€€‰µ…¹Õ…±}¡•…Ñ¥¹}‘¥Í…‰±•ˆèì(€€€€€€‰µ•ÍÍ…”ˆè€‰%µÁ½ÍÍ¥‰±”‘”µ½‘¥™¥•È±”µ½‘”Y±½ÉÍÅÕ”±”¡…Õ™™…”µ…¹Õ•°•ÍĞ“¥Í…Ñ¥Û¤¸Y•Õ¥±±•è…‰½É…Ñ¥Ù•È°¥¹Ñ•ÉÉÕÁÑ•ÕÈ€¡…Õ™™…”µ…¹Õ•°œ‘…¹Ì±„Í•Ñ¥½¸‘”½¹™¥ÕÉ…Ñ¥½¸‘”°…ÁÁ…É•¥°¸ˆ(€€€ô(€ô)ô(