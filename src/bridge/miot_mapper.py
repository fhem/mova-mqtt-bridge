"""Translation between Mova/Dreame MIoT IDs and FHEM-friendly JSON payloads."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

# Standard MIoT Service IDs (siid) for Mova / Dreame robot vacuums.
SIID_VACUUM = 2
SIID_BATTERY = 3
SIID_VACUUM_EXT = 4
SIID_AUDIO = 7

# MIoT Property IDs (piid).
PIID_STATUS = 1
PIID_ERROR_CODE = 2
PIID_BATTERY_LEVEL = 1
PIID_CHARGING_STATE = 2
PIID_WORK_MODE = 1
PIID_CLEANING_TIME = 2
PIID_CLEANED_AREA = 3
PIID_FAN_LEVEL = 4
PIID_WATER_LEVEL = 5
PIID_CUSTOM_PARAM = 10

# MIoT Action IDs (aiid).
AIID_START = 1
AIID_PAUSE = 2
AIID_DOCK = 1
AIID_START_CUSTOM = 1
AIID_STOP = 2
AIID_LOCATE = 1

# Work mode value used by START_CUSTOM for room/segment cleaning.
WORK_MODE_SEGMENT_CLEANING = 18

POLL_PROPERTIES: tuple[tuple[int, int], ...] = (
    (SIID_VACUUM, PIID_STATUS),
    (SIID_VACUUM, PIID_ERROR_CODE),
    (SIID_BATTERY, PIID_BATTERY_LEVEL),
    (SIID_BATTERY, PIID_CHARGING_STATE),
    (SIID_VACUUM_EXT, PIID_CLEANING_TIME),
    (SIID_VACUUM_EXT, PIID_CLEANED_AREA),
    (SIID_VACUUM_EXT, PIID_FAN_LEVEL),
    (SIID_VACUUM_EXT, PIID_WATER_LEVEL),
)

STATE_MAP: dict[int, str] = {
    1: "sweeping",
    2: "idle",
    3: "paused",
    4: "error",
    5: "returning",
    6: "docked",
    7: "mopping",
    8: "drying",
    9: "washing",
    10: "returning_to_wash",
    11: "mapping",
    12: "sweeping_and_mopping",
    13: "docked",
    14: "upgrading",
    15: "clean_summon",
    16: "station_reset",
    17: "returning_to_install_mop",
    18: "returning_to_remove_mop",
    19: "washing_hot_water",
    20: "emptying",
}

CHARGING_STATES_DOCKED: frozenset[int] = frozenset({1, 5})

FAN_LEVEL_MAP: dict[int, str] = {
    0: "quiet",
    1: "standard",
    2: "strong",
    3: "turbo",
    4: "max",
}
FAN_LEVEL_TO_MIOT: dict[str, int] = {name: code for code, name in FAN_LEVEL_MAP.items()}

WATER_LEVEL_MAP: dict[int, str] = {
    1: "low",
    2: "medium",
    3: "high",
}
WATER_LEVEL_TO_MIOT: dict[str, int] = {name: code for code, name in WATER_LEVEL_MAP.items()}

SIMPLE_ACTIONS: dict[str, tuple[int, int]] = {
    "start": (SIID_VACUUM, AIID_START),
    "pause": (SIID_VACUUM, AIID_PAUSE),
    "stop": (SIID_VACUUM_EXT, AIID_STOP),
    "dock": (SIID_BATTERY, AIID_DOCK),
    "locate": (SIID_AUDIO, AIID_LOCATE),
}


class MiotMappingError(ValueError):
    """Raised when an incoming MQTT command payload cannot be mapped to MIoT."""


@dataclass(frozen=True, slots=True)
class MiotCommand:
    """Normalized MIoT command ready for dispatch by MovaClient."""

    kind: Literal["action", "set_properties"]
    siid: int
    piid: int | None = None
    aiid: int | None = None
    value: Any = None
    params: tuple[dict[str, Any], ...] = ()


def build_poll_properties(did: str) -> list[dict[str, Any]]:
    """Build the standard MIoT `get_properties` request list for *did*."""
    return [
        {"did": did, "siid": siid, "piid": piid}
        for siid, piid in POLL_PROPERTIES
    ]


def _coerce_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return round(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def map_properties_to_state(
    properties: Sequence[Mapping[str, Any]],
    base_state: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Translate MIoT property response entries into a flat FHEM JSON dict."""
    state: dict[str, Any] = dict(base_state) if base_state is not None else {}
    charging_state: int | None = None

    for prop in properties:
        code = prop.get("code", 0)
        if code not in (0, None):
            continue
        if "value" not in prop or prop["value"] is None:
            continue

        siid = _coerce_int(prop.get("siid"))
        piid = _coerce_int(prop.get("piid"))
        if siid is None or piid is None:
            continue

        raw_value = prop["value"]
        key = (siid, piid)

        if key == (SIID_VACUUM, PIID_STATUS):
            code_val = _coerce_int(raw_value)
            if code_val is not None:
                state["state"] = STATE_MAP.get(code_val, f"unknown_{code_val}")
        elif key == (SIID_VACUUM, PIID_ERROR_CODE):
            err_val = _coerce_int(raw_value)
            if err_val is not None:
                state["error_code"] = err_val
        elif key == (SIID_BATTERY, PIID_BATTERY_LEVEL):
            batt_val = _coerce_int(raw_value)
            if batt_val is not None:
                state["battery"] = max(0, min(100, batt_val))
        elif key == (SIID_BATTERY, PIID_CHARGING_STATE):
            charging_state = _coerce_int(raw_value)
        elif key == (SIID_VACUUM_EXT, PIID_CLEANING_TIME):
            time_val = _coerce_int(raw_value)
            if time_val is not None:
                state["cleaning_time"] = max(0, time_val)
        elif key == (SIID_VACUUM_EXT, PIID_CLEANED_AREA):
            area_val = _coerce_int(raw_value)
            if area_val is not None:
                state["cleaned_area"] = max(0, area_val)
        elif key == (SIID_VACUUM_EXT, PIID_FAN_LEVEL):
            fan_val = _coerce_int(raw_value)
            if fan_val is not None:
                state["fan_level"] = FAN_LEVEL_MAP.get(fan_val, f"unknown_{fan_val}")
        elif key == (SIID_VACUUM_EXT, PIID_WATER_LEVEL):
            water_val = _coerce_int(raw_value)
            if water_val is not None:
                state["water_level"] = WATER_LEVEL_MAP.get(water_val, f"unknown_{water_val}")

    if charging_state in CHARGING_STATES_DOCKED and state.get("state") in (None, "idle"):
        state["state"] = "docked"

    return state


def _parse_simple_action(command_name: str) -> MiotCommand:
    siid, aiid = SIMPLE_ACTIONS[command_name]
    return MiotCommand(kind="action", siid=siid, aiid=aiid)


def _parse_clean_rooms(data: Mapping[str, Any]) -> MiotCommand:
    rooms_raw = data.get("rooms")
    if not isinstance(rooms_raw, list) or not rooms_raw:
        raise MiotMappingError("clean_rooms requires a non-empty 'rooms' list of integers")

    rooms: list[int] = []
    for item in rooms_raw:
        if isinstance(item, bool) or not isinstance(item, int) or item < 1:
            raise MiotMappingError(
                f"clean_rooms room IDs must be positive integers, got {item!r}"
            )
        if item not in rooms:
            rooms.append(item)

    repeats_raw = data.get("repeats", 1)
    if (
        isinstance(repeats_raw, bool)
        or not isinstance(repeats_raw, int)
        or not (1 <= repeats_raw <= 3)
    ):
        raise MiotMappingError(
            f"clean_rooms 'repeats' must be an integer 1..3, got {repeats_raw!r}"
        )

    fan_raw = str(data.get("fan_level", "standard")).strip().lower()
    if fan_raw not in FAN_LEVEL_TO_MIOT:
        allowed = ", ".join(sorted(FAN_LEVEL_TO_MIOT))
        raise MiotMappingError(f"Unsupported fan_level {fan_raw!r}; allowed: {allowed}")

    water_raw = str(data.get("water_level", "medium")).strip().lower()
    if water_raw not in WATER_LEVEL_TO_MIOT:
        allowed = ", ".join(sorted(WATER_LEVEL_TO_MIOT))
        raise MiotMappingError(f"Unsupported water_level {water_raw!r}; allowed: {allowed}")

    fan_code = FAN_LEVEL_TO_MIOT[fan_raw]
    water_code = WATER_LEVEL_TO_MIOT[water_raw]
    selects = [
        [room_id, repeats_raw, fan_code, water_code, order]
        for order, room_id in enumerate(rooms, start=1)
    ]
    selects_json = json.dumps({"selects": selects}, separators=(",", ":"))
    return MiotCommand(
        kind="action",
        siid=SIID_VACUUM_EXT,
        aiid=AIID_START_CUSTOM,
        params=(
            {"piid": PIID_WORK_MODE, "value": WORK_MODE_SEGMENT_CLEANING},
            {"piid": PIID_CUSTOM_PARAM, "value": selects_json},
        ),
    )


def parse_command_payload(payload: str | bytes) -> MiotCommand:
    """Parse a plaintext or JSON command from `{prefix}/{device_id}/set` into a MiotCommand."""
    if isinstance(payload, bytes):
        try:
            raw_text = payload.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise MiotMappingError("Command payload is not valid UTF-8") from exc
    else:
        raw_text = payload

    text = raw_text.strip()
    if not text:
        raise MiotMappingError("Empty command payload")

    lowered = text.lower()
    if lowered in SIMPLE_ACTIONS:
        return _parse_simple_action(lowered)

    if not text.startswith("{"):
        raise MiotMappingError(f"Unknown plaintext command: {text!r}")

    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise MiotMappingError(f"Invalid JSON command payload: {exc.msg}") from exc

    if not isinstance(data, dict):
        raise MiotMappingError("JSON command payload must be an object")

    command_raw = data.get("command")
    if not isinstance(command_raw, str) or not command_raw.strip():
        raise MiotMappingError("JSON command payload requires a non-empty string 'command' field")

    command = command_raw.strip().lower()
    if command in SIMPLE_ACTIONS:
        return _parse_simple_action(command)

    if command == "set_fan_level":
        value_raw = data.get("value")
        if not isinstance(value_raw, str) or not value_raw.strip():
            raise MiotMappingError("set_fan_level requires a string 'value'")
        level = value_raw.strip().lower()
        if level not in FAN_LEVEL_TO_MIOT:
            allowed = ", ".join(sorted(FAN_LEVEL_TO_MIOT))
            raise MiotMappingError(f"Unsupported fan_level {level!r}; allowed: {allowed}")
        return MiotCommand(
            kind="set_properties",
            siid=SIID_VACUUM_EXT,
            piid=PIID_FAN_LEVEL,
            value=FAN_LEVEL_TO_MIOT[level],
        )

    if command == "set_water_level":
        value_raw = data.get("value")
        if not isinstance(value_raw, str) or not value_raw.strip():
            raise MiotMappingError("set_water_level requires a string 'value'")
        level = value_raw.strip().lower()
        if level not in WATER_LEVEL_TO_MIOT:
            allowed = ", ".join(sorted(WATER_LEVEL_TO_MIOT))
            raise MiotMappingError(f"Unsupported water_level {level!r}; allowed: {allowed}")
        return MiotCommand(
            kind="set_properties",
            siid=SIID_VACUUM_EXT,
            piid=PIID_WATER_LEVEL,
            value=WATER_LEVEL_TO_MIOT[level],
        )

    if command == "clean_rooms":
        return _parse_clean_rooms(data)

    raise MiotMappingError(f"Unsupported JSON command: {command!r}")
