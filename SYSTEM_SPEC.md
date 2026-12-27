# SYSTEM_SPEC: mova-mqtt-bridge

## 1. Project Goal and Scope
Development of a stateless (except for token persistence) Python-to-MQTT bridge (`mova-mqtt-bridge`) that connects Mova robot vacuums to a local MQTT broker (e.g., Mosquitto or FHEM `MQTT2_SERVER`) via the MOVAhome Cloud API (MIoT protocol). The application is deployed as an unprivileged OCI container and is designed for direct integration via an FHEM `MQTT2_DEVICE`.

### Non-Goals
- No custom web interface.
- No map rendering engine (PNG/SVG); raw data or room IDs are published at most as structured metadata.
- No direct access to the local MiIO protocol (UDP 54321).

---

## 2. Architecture and Data Flow
```text
[MOVAhome Cloud API / Cloud-MQTT]
               ▲
               │ HTTPS (Auth/REST) + MQTTS (MIoT)
               ▼
      [mova-mqtt-bridge]  ◄── /data (Token-Cache)
               ▲
               │ MQTT (local, TCP/TLS)
               ▼
   [MQTT-Broker / FHEM MQTT2]
```

### Core Components
1. **Config Loader (`src/bridge/config.py`)**: Validation of all environment variables on startup (fail-fast if required values are missing).
2. **MOVAhome Client (`src/bridge/mova_client.py`)**:
   - Authentication against the MOVAhome Cloud endpoints.
   - Persistent caching and automatic refresh of access/refresh tokens in `${DATA_DIR}/session.json`.
   - Retrieval of the device list (`did`, model, region).
   - Encapsulation of MIoT calls (`get_properties`, `set_properties`, `action`) via `siid`, `piid`, `aiid`.
3. **MIoT Mapper (`src/bridge/miot_mapper.py`)**: Translation between numeric MIoT IDs and human-readable JSON fields for FHEM.
4. **Local MQTT Client (`src/bridge/mqtt_client.py`)**:
   - Connection to the local broker using `paho-mqtt` (v2 API).
   - Last Will and Testament (LWT) on `{prefix}/bridge/availability` (`online` / `offline`).
   - Subscription to command topics and forwarding to the `MovaClient`.
5. **Orchestrator (`src/bridge/__main__.py`)**: Lifecycle management, signal handling (`SIGTERM`, `SIGINT`), reconnect logic with exponential backoff.

---

## 3. Directory Structure
```text
.
├── Containerfile
├── requirements.txt
├── SYSTEM_SPEC.md
├── src/
│   └── bridge/
│       ├── __init__.py
│       ├── __main__.py
│       ├── config.py
│       ├── miot_mapper.py
│       ├── mova_client.py
│       └── mqtt_client.py
└── tests/
    ├── test_config.py
    ├── test_miot_mapper.py
    └── test_mqtt_client.py
```

---

## 4. Configuration (Environment Variables)

| Variable            | Required | Default     | Description                                     |
| :------------------ | :------: | :---------- | :---------------------------------------------- |
| `MOVA_USERNAME`     |   Yes    | -           | Username / email of the MOVAhome account        |
| `MOVA_PASSWORD`     |   Yes    | -           | Password of the MOVAhome account                |
| `MOVA_COUNTRY`      |    No    | `de`        | Region code for the MOVAhome server             |
| `MQTT_HOST`         |   Yes    | `127.0.0.1` | Hostname or IP of the local MQTT broker         |
| `MQTT_PORT`         |    No    | `1883`      | Port of the local MQTT broker                   |
| `MQTT_USER`         |    No    | `""`        | Username for the local broker                   |
| `MQTT_PASS`         |    No    | `""`        | Password for the local broker                   |
| `MQTT_TLS`          |    No    | `false`     | Enables TLS for the local MQTT connection       |
| `MQTT_TOPIC_PREFIX` |    No    | `mova`      | Base prefix for all MQTT topics                 |
| `POLL_INTERVAL`     |    No    | `30`        | Polling interval in seconds (fallback/sync)     |
| `DATA_DIR`          |    No    | `/data`     | Writable directory for token persistence        |
| `LOG_LEVEL`         |    No    | `INFO`      | Log level (`DEBUG`, `INFO`, `WARNING`, `ERROR`) |

---

## 5. MQTT Interface (FHEM `MQTT2_DEVICE` compatible)

### Published Topics (Bridge → Broker)
- `{prefix}/bridge/availability`: `online` | `offline` (retained)
- `{prefix}/{device_id}/state`: Flat JSON object (retained), e.g.:
  ```json
  {
    "state": "docked",
    "battery": 100,
    "fan_level": "standard",
    "water_level": "medium",
    "error_code": 0,
    "cleaned_area": 42,
    "cleaning_time": 38
  }
  ```

### Subscribed Topics (Broker → Bridge)
- `{prefix}/{device_id}/set`: JSON or plaintext commands:
  - `start` / `pause` / `stop` / `dock` / `locate`
  - `{"command": "set_fan_level", "value": "turbo"}`
  - `{"command": "clean_rooms", "rooms": [1, 3]}`

---

## 6. Runtime and Security Requirements
- **Container Compatibility**: Strictly runnable with a `--read-only` root filesystem, `--tmpfs /tmp`, and a non-privileged user (`UID/GID 10001`). Write access exclusively in `${DATA_DIR}`.
- **No Secrets in Logs**: `MOVA_PASSWORD`, `MQTT_PASS`, as well as access/refresh tokens must never be logged in plaintext under any log level (not even `DEBUG`).
- **Resilience**: Network errors to the MOVA cloud or the local broker must not terminate the process uncontrollably; instead, reconnect with exponential backoff (start: 5 s, max: 300 s).
- **Graceful Shutdown**: On `SIGTERM` or `SIGINT`, `offline` is published to the availability topic, the MQTT client is cleanly disconnected, and the process exits with exit code `0`.

---

## 7. Development and Acceptance Criteria
1. **Code Quality**: Strict typing (type hints) in all Python modules; error-free linting via `ruff`.
2. **Tests**: Unit tests with `pytest` for configuration validation, MIoT mapping, and MQTT payload processing (external APIs and broker completely mocked).
3. **OCI Build**: Successful build of the `Containerfile` using `podman build --format oci` without root privileges in the final image.
    ARG VERSION="0.0.1"
    ARG PROGRAM="Mova MQTT Bridge"
    ARG DESCRIPTION_DE=""
    ARG DESCRIPTION_EN=""
    ARG AUTHOR="Marko Oldenburg"
    ARG CONTACT="development@cooltux.net"
    ARG REPOSITORY="https://git.cooltux.net/fhem/mova-mqtt-bridge"
    ARG GITHUB="https://github.com/fhem/mova-mqtt-bridge"
    ARG LICENSE="GNU General Public License v3.0 (GPL-3.0-or-later)"
    ARG LICENSE_SPDX="GPL-3.0-or-later"
1. **FHEM Documentation**: Provision of a tested example configuration (`readingList` and `setList`) for an FHEM `MQTT2_DEVICE`.