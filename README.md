# mova-mqtt-bridge

Unprivileged Python-to-MQTT bridge connecting Mova robot vacuums (via the MOVAhome Cloud MIoT API) to a local MQTT broker (such as Eclipse Mosquitto or FHEM `MQTT2_SERVER`) for direct integration with an FHEM `MQTT2_DEVICE`.

## Architecture

```text
[MOVAhome Cloud API (MIoT)]
            ▲
            │ HTTPS (OAuth2 + MIoT REST)
            ▼
   [mova-mqtt-bridge]  ◄── /data/session.json (Token Cache, 0600)
            ▲
            │ MQTT (local, TCP/TLS, paho-mqtt v2)
            ▼
[MQTT Broker / FHEM MQTT2_SERVER]
```

## Configuration (Environment Variables)

| Variable            | Required | Default     | Description                                          |
| :------------------ | :------: | :---------- | :--------------------------------------------------- |
| `MOVA_USERNAME`     |   Yes    | -           | Username / email of the MOVAhome account             |
| `MOVA_PASSWORD`     |   Yes    | -           | Password of the MOVAhome account                     |
| `MOVA_COUNTRY`      |    No    | `de`        | Region/country code for the MOVAhome server          |
| `MQTT_HOST`         |   Yes    | `127.0.0.1` | Hostname or IP of the local MQTT broker              |
| `MQTT_PORT`         |    No    | `1883`      | Port of the local MQTT broker                        |
| `MQTT_USER`         |    No    | `""`        | Username for the local broker                        |
| `MQTT_PASS`         |    No    | `""`        | Password for the local broker                        |
| `MQTT_TLS`          |    No    | `false`     | Enable TLS for the local MQTT broker connection      |
| `MQTT_TOPIC_PREFIX` |    No    | `mova`      | Base prefix for all MQTT topics                      |
| `POLL_INTERVAL`     |    No    | `30`        | Polling interval in seconds                          |
| `DATA_DIR`          |    No    | `/data`     | Writable directory for `session.json` token cache    |
| `LOG_LEVEL`         |    No    | `INFO`      | Log level (`DEBUG`, `INFO`, `WARNING`, `ERROR`)      |

## MQTT Interface

### Published Topics (Bridge → Broker)

- `{prefix}/bridge/availability` (retained, QoS 1): `online` | `offline` (also configured as MQTT LWT)
- `{prefix}/{device_id}/state` (retained, QoS 1): Flat JSON object compatible with FHEM `json2nameValue($EVENT)`:
  ```json
  {
    "battery": 100,
    "cleaned_area": 42,
    "cleaning_time": 38,
    "error_code": 0,
    "fan_level": "standard",
    "state": "docked",
    "water_level": "medium"
  }
  ```

### Subscribed Topics (Broker → Bridge)

- `{prefix}/{device_id}/set`:
  - Plaintext commands: `start`, `pause`, `stop`, `dock`, `locate`
  - JSON commands:
    - `{"command": "set_fan_level", "value": "quiet|standard|strong|turbo"}`
    - `{"command": "set_water_level", "value": "low|medium|high"}`
    - `{"command": "clean_rooms", "rooms": [1, 3]}` (optional: `"repeats": 1..3`, `"fan_level"`, `"water_level"`)

## Building and Running the OCI Container (Podman)

Build the unprivileged OCI image (`UID/GID 10001`):

```bash
podman build --format oci -t localhost/mova-mqtt-bridge:0.0.1 -f Containerfile .
```

Run with a strictly read-only root filesystem, ephemeral `/tmp`, and persistent `/data` volume for token caching:

```bash
podman volume create mova-bridge-data

podman run -d \
  --name mova-mqtt-bridge \
  --restart unless-stopped \
  --read-only \
  --tmpfs /tmp:rw,noexec,nosuid,size=16m \
  --cap-drop ALL \
  --security-opt no-new-privileges:true \
  -v mova-bridge-data:/data:Z \
  -e MOVA_USERNAME="you@example.com" \
  -e MOVA_PASSWORD="your-password" \
  -e MOVA_COUNTRY="de" \
  -e MQTT_HOST="192.168.1.10" \
  -e MQTT_PORT="1883" \
  -e MQTT_USER="fhem" \
  -e MQTT_PASS="mqtt-password" \
  localhost/mova-mqtt-bridge:0.0.1
```

## FHEM `MQTT2_DEVICE` Configuration

Replace `<DEVICE_ID>` with the numeric Mova `did` shown in the bridge startup logs or MQTT broker (for example `123456789`), and adjust `MQTT2_Broker` to match the name of your FHEM `MQTT2_CLIENT` or `MQTT2_SERVER` device.

```text
define MovaVacuum MQTT2_DEVICE mova_<DEVICE_ID>
attr MovaVacuum IODev MQTT2_Broker
attr MovaVacuum alias Mova Vacuum
attr MovaVacuum room Vacuum
attr MovaVacuum readingList mova/bridge/availability:.* availability\
mova/<DEVICE_ID>/state:.* { json2nameValue($EVENT) }
attr MovaVacuum setList start:noArg mova/<DEVICE_ID>/set start\
pause:noArg mova/<DEVICE_ID>/set pause\
stop:noArg mova/<DEVICE_ID>/set stop\
dock:noArg mova/<DEVICE_ID>/set dock\
locate:noArg mova/<DEVICE_ID>/set locate\
fan_level:quiet,standard,strong,turbo mova/<DEVICE_ID>/set {"command":"set_fan_level","value":"$EVTPART1"}\
water_level:low,medium,high mova/<DEVICE_ID>/set {"command":"set_water_level","value":"$EVTPART1"}\
clean_rooms:textField { my $r = $EVENT; $r =~ s/^clean_rooms\s+//; my @ids = grep { /^\d+$/ && $_ > 0 } split(/[\s,]+/, $r); return @ids ? ("mova/<DEVICE_ID>/set", '{"command":"clean_rooms","rooms":[' . join(',', @ids) . ']}') : undef; }
attr MovaVacuum stateFormat { sprintf("%s (%s%%, %s)", ReadingsVal($name,"state","unknown"), ReadingsVal($name,"battery","?"), ReadingsVal($name,"availability","offline")) }
attr MovaVacuum webCmd start:pause:dock:locate:fan_level:water_level
```

### FHEM Usage Examples

```text
set MovaVacuum start
set MovaVacuum pause
set MovaVacuum dock
set MovaVacuum locate
set MovaVacuum fan_level turbo
set MovaVacuum water_level high
set MovaVacuum clean_rooms 1,3
```

## Local Development and Testing

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt pytest ruff

pytest
ruff check src tests
```
