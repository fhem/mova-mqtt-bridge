"""Unit tests for MIoT property/state mapping and command parsing."""

from __future__ import annotations

import json

import pytest

from bridge.miot_mapper import (
    AIID_DOCK,
    AIID_LOCATE,
    AIID_PAUSE,
    AIID_START,
    AIID_START_CUSTOM,
    AIID_STOP,
    PIID_CUSTOM_PARAM,
    PIID_FAN_LEVEL,
    PIID_WATER_LEVEL,
    PIID_WORK_MODE,
    SIID_AUDIO,
    SIID_BATTERY,
    SIID_VACUUM,
    SIID_VACUUM_EXT,
    WORK_MODE_SEGMENT_CLEANING,
    MiotMappingError,
    build_poll_properties,
    map_properties_to_state,
    parse_command_payload,
)


def test_build_poll_properties_contains_expected_ids() -> None:
    props = build_poll_properties("123456")
    assert len(props) == 8
    assert all(item["did"] == "123456" for item in props)
    pairs = {(item["siid"], item["piid"]) for item in props}
    assert (2, 1) in pairs
    assert (2, 2) in pairs
    assert (3, 1) in pairs
    assert (4, 2) in pairs
    assert (4, 3) in pairs
    assert (4, 4) in pairs
    assert (4, 5) in pairs


def test_map_properties_to_state_matches_spec_format() -> None:
    raw_props = [
        {"did": "123", "siid": 2, "piid": 1, "value": 6, "code": 0},
        {"did": "123", "siid": 2, "piid": 2, "value": 0, "code": 0},
        {"did": "123", "siid": 3, "piid": 1, "value": 100, "code": 0},
        {"did": "123", "siid": 3, "piid": 2, "value": 1, "code": 0},
        {"did": "123", "siid": 4, "piid": 2, "value": 38, "code": 0},
        {"did": "123", "siid": 4, "piid": 3, "value": 42, "code": 0},
        {"did": "123", "siid": 4, "piid": 4, "value": 1, "code": 0},
        {"did": "123", "siid": 4, "piid": 5, "value": 2, "code": 0},
    ]

    state = map_properties_to_state(raw_props)
    assert state == {
        "state": "docked",
        "battery": 100,
        "fan_level": "standard",
        "water_level": "medium",
        "error_code": 0,
        "cleaned_area": 42,
        "cleaning_time": 38,
    }


def test_map_properties_charging_state_elevates_idle_to_docked() -> None:
    state = map_properties_to_state(
        [
            {"siid": 2, "piid": 1, "value": 2, "code": 0},
            {"siid": 3, "piid": 2, "value": 5, "code": 0},
        ]
    )
    assert state["state"] == "docked"


def test_map_properties_skips_errors_and_preserves_base_state() -> None:
    base = {"state": "sweeping", "battery": 80, "fan_level": "turbo"}
    updated = map_properties_to_state(
        [
            {"siid": 3, "piid": 1, "value": 75, "code": 0},
            {"siid": 4, "piid": 4, "value": 0, "code": -4004},
            {"siid": 2, "piid": 1, "value": 999, "code": 0},
        ],
        base_state=base,
    )
    assert updated["battery"] == 75
    assert updated["fan_level"] == "turbo"
    assert updated["state"] == "unknown_999"


@pytest.mark.parametrize(
    ("payload", "expected_siid", "expected_aiid"),
    [
        ("start", SIID_VACUUM, AIID_START),
        ("  PAUSE \n", SIID_VACUUM, AIID_PAUSE),
        (b"stop", SIID_VACUUM_EXT, AIID_STOP),
        ("dock", SIID_BATTERY, AIID_DOCK),
        ("locate", SIID_AUDIO, AIID_LOCATE),
        ('{"command": "dock"}', SIID_BATTERY, AIID_DOCK),
    ],
)
def test_parse_simple_commands(
    payload: str | bytes,
    expected_siid: int,
    expected_aiid: int,
) -> None:
    cmd = parse_command_payload(payload)
    assert cmd.kind == "action"
    assert cmd.siid == expected_siid
    assert cmd.aiid == expected_aiid
    assert cmd.params == ()


@pytest.mark.parametrize(
    ("level", "expected_code"),
    [
        ("quiet", 0),
        ("standard", 1),
        ("strong", 2),
        ("turbo", 3),
        ("TURBO", 3),
    ],
)
def test_parse_set_fan_level(level: str, expected_code: int) -> None:
    cmd = parse_command_payload(json.dumps({"command": "set_fan_level", "value": level}))
    assert cmd.kind == "set_properties"
    assert cmd.siid == SIID_VACUUM_EXT
    assert cmd.piid == PIID_FAN_LEVEL
    assert cmd.value == expected_code


@pytest.mark.parametrize(
    ("level", "expected_code"),
    [
        ("low", 1),
        ("medium", 2),
        ("high", 3),
    ],
)
def test_parse_set_water_level(level: str, expected_code: int) -> None:
    cmd = parse_command_payload(json.dumps({"command": "set_water_level", "value": level}))
    assert cmd.kind == "set_properties"
    assert cmd.siid == SIID_VACUUM_EXT
    assert cmd.piid == PIID_WATER_LEVEL
    assert cmd.value == expected_code


def test_parse_clean_rooms_default_and_custom_options() -> None:
    cmd = parse_command_payload('{"command": "clean_rooms", "rooms": [1, 3, 1]}')
    assert cmd.kind == "action"
    assert cmd.siid == SIID_VACUUM_EXT
    assert cmd.aiid == AIID_START_CUSTOM
    assert len(cmd.params) == 2
    assert cmd.params[0] == {"piid": PIID_WORK_MODE, "value": WORK_MODE_SEGMENT_CLEANING}
    assert cmd.params[1]["piid"] == PIID_CUSTOM_PARAM
    parsed_selects = json.loads(cmd.params[1]["value"])
    assert parsed_selects == {"selects": [[1, 1, 1, 2, 1], [3, 1, 1, 2, 2]]}

    custom = parse_command_payload(
        json.dumps(
            {
                "command": "clean_rooms",
                "rooms": [4],
                "repeats": 2,
                "fan_level": "turbo",
                "water_level": "high",
            }
        )
    )
    assert json.loads(custom.params[1]["value"]) == {"selects": [[4, 2, 3, 3, 1]]}


@pytest.mark.parametrize(
    "invalid_payload",
    [
        "",
        "   ",
        b"\xff\xfe",
        "fly_to_moon",
        "{not-json",
        '["start"]',
        "{}",
        '{"command": "unknown_cmd"}',
        '{"command": "set_fan_level", "value": "ludicrous"}',
        '{"command": "set_fan_level"}',
        '{"command": "set_water_level", "value": "flood"}',
        '{"command": "clean_rooms", "rooms": []}',
        '{"command": "clean_rooms", "rooms": [0]}',
        '{"command": "clean_rooms", "rooms": [true]}',
        '{"command": "clean_rooms", "rooms": [1], "repeats": 5}',
    ],
)
def test_parse_invalid_commands_raise_error(invalid_payload: str | bytes) -> None:
    with pytest.raises(MiotMappingError):
        parse_command_payload(invalid_payload)
