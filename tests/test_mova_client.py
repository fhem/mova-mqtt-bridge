"""Unit tests for the MOVAhome Cloud API client (all HTTP calls mocked)."""

from __future__ import annotations

import json
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import requests

from bridge.config import SecretRedactingFilter, load_config
from bridge.miot_mapper import parse_command_payload
from bridge.mova_client import (
    MovaApiError,
    MovaAuthError,
    MovaClient,
    MovaDevice,
    MovaNetworkError,
    extract_host_suffix,
    hash_mova_password,
    resolve_region,
)


@dataclass
class FakeResponse:
    status_code: int
    payload: Any

    def json(self) -> Any:
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


class FakeSession:
    def __init__(self, responses: list[FakeResponse | Exception]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []
        self.closed = False

    def post(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        data: Any = None,
        json: Any = None,
        timeout: float | None = None,
    ) -> FakeResponse:
        self.calls.append(
            {
                "url": url,
                "headers": headers or {},
                "data": data,
                "json": json,
                "timeout": timeout,
            }
        )
        nxt = self._responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    def close(self) -> None:
        self.closed = True


def _make_config(tmp_path: Path, **overrides: str):
    env = {
        "MOVA_USERNAME": "alice@example.com",
        "MOVA_PASSWORD": "SecretMovaPassword!",
        "MOVA_COUNTRY": "de",
        "DATA_DIR": str(tmp_path),
    }
    env.update(overrides)
    return load_config(env)


def test_region_and_host_suffix_helpers() -> None:
    assert resolve_region("de") == "eu"
    assert resolve_region("US") == "us"
    assert resolve_region("cn") == "cn"
    assert resolve_region("au") == "sg"
    assert resolve_region("zz") == "eu"
    assert extract_host_suffix("eu-10004.iot.mova-tech.com:1883") == "10004"
    assert extract_host_suffix("") == "10000"


def test_login_persists_session_and_reuses_cache(tmp_path: Path) -> None:
    now = 1_700_000_000.0
    session = FakeSession(
        [
            FakeResponse(
                200,
                {
                    "access_token": "acc_token_123",
                    "refresh_token": "ref_token_456",
                    "expires_in": 7200,
                    "uid": "u-42",
                    "tenant_id": "000002",
                },
            )
        ]
    )
    redactor = SecretRedactingFilter()
    cfg = _make_config(tmp_path)
    client = MovaClient(
        cfg,
        session=session,  # type: ignore[arg-type]
        secret_filter=redactor,
        clock=lambda: now,
    )

    tokens = client.ensure_authenticated()
    assert tokens.access_token == "acc_token_123"
    assert tokens.refresh_token == "ref_token_456"
    assert len(session.calls) == 1
    assert session.calls[0]["url"] == "https://eu.iot.mova-tech.com:13267/dreame-auth/oauth/token"
    assert session.calls[0]["data"]["password"] == hash_mova_password("SecretMovaPassword!")
    assert session.calls[0]["headers"]["Dreame-Psd"] == "new"

    session_file = tmp_path / "session.json"
    assert session_file.exists()
    mode = stat.S_IMODE(session_file.stat().st_mode)
    assert mode == 0o600
    assert "acc_token_123" not in redactor.redact("token=acc_token_123")
    assert "ref_token_456" not in redactor.redact("token=ref_token_456")

    # Second client loads session from disk without hitting auth endpoint.
    session2 = FakeSession([])
    client2 = MovaClient(
        cfg,
        session=session2,  # type: ignore[arg-type]
        clock=lambda: now + 600.0,
    )
    cached = client2.ensure_authenticated()
    assert cached.access_token == "acc_token_123"
    assert session2.calls == []


def test_expired_token_refreshes_and_falls_back_to_password(tmp_path: Path) -> None:
    now = 1_700_000_000.0
    (tmp_path / "session.json").write_text(
        json.dumps(
            {
                "access_token": "old_acc",
                "refresh_token": "old_ref",
                "expires_at": now - 10,
                "uid": "u-1",
                "tenant_id": "000002",
                "region": "eu",
                "username": "alice@example.com",
            }
        ),
        encoding="utf-8",
    )

    # First attempt: refresh rejected -> fallback to password login
    session = FakeSession(
        [
            FakeResponse(401, {"error": "invalid_token"}),
            FakeResponse(
                200,
                {
                    "access_token": "new_acc",
                    "refresh_token": "new_ref",
                    "expires_in": 3600,
                },
            ),
        ]
    )
    client = MovaClient(
        _make_config(tmp_path),
        session=session,  # type: ignore[arg-type]
        clock=lambda: now,
    )
    tokens = client.ensure_authenticated()
    assert tokens.access_token == "new_acc"
    assert session.calls[0]["data"]["grant_type"] == "refresh_token"
    assert session.calls[1]["data"]["grant_type"] == "password"


def test_get_devices_and_miot_calls_with_401_retry(tmp_path: Path) -> None:
    now = 1_700_000_000.0
    (tmp_path / "session.json").write_text(
        json.dumps(
            {
                "access_token": "valid_acc",
                "refresh_token": "valid_ref",
                "expires_at": now + 3600,
                "tenant_id": "000002",
                "region": "eu",
                "username": "alice@example.com",
            }
        ),
        encoding="utf-8",
    )

    session = FakeSession(
        [
            # listV2 returns 401 -> triggers refresh -> retry succeeds
            FakeResponse(401, {"code": 401}),
            FakeResponse(
                200,
                {
                    "access_token": "refreshed_acc",
                    "refresh_token": "refreshed_ref",
                    "expires_in": 3600,
                },
            ),
            FakeResponse(
                200,
                {
                    "code": 0,
                    "data": {
                        "page": {
                            "records": [
                                {
                                    "did": "987654",
                                    "model": "mova.vacuum.p50",
                                    "customName": "Living Room",
                                    "bindDomain": "eu-10002.iot.mova-tech.com:1883",
                                    "latestStatus": 1,
                                }
                            ]
                        }
                    },
                },
            ),
            # get_properties
            FakeResponse(
                200,
                {
                    "code": 0,
                    "data": {
                        "result": [{"did": "987654", "siid": 3, "piid": 1, "value": 95, "code": 0}]
                    },
                },
            ),
            # execute_command -> set_properties
            FakeResponse(200, {"code": 0, "data": {"result": [{"code": 0}]}}),
            # execute_command -> action
            FakeResponse(200, {"code": 0, "data": {"result": {"code": 0}}}),
        ]
    )
    client = MovaClient(
        _make_config(tmp_path),
        session=session,  # type: ignore[arg-type]
        clock=lambda: now,
    )

    devices = client.get_devices()
    assert devices == [
        MovaDevice(
            did="987654",
            model="mova.vacuum.p50",
            region="eu",
            name="Living Room",
            bind_domain="eu-10002.iot.mova-tech.com:1883",
            host_suffix="10002",
            online=True,
        )
    ]

    props = client.get_properties(devices[0], [{"did": "987654", "siid": 3, "piid": 1}])
    assert props == [{"did": "987654", "siid": 3, "piid": 1, "value": 95, "code": 0}]
    assert session.calls[3]["url"].endswith("/dreame-iot-com-10002/device/sendCommand")
    assert session.calls[3]["headers"]["Dreame-Auth"] == "refreshed_acc"

    fan_cmd = parse_command_payload('{"command": "set_fan_level", "value": "turbo"}')
    client.execute_command(devices[0], fan_cmd)
    assert session.calls[4]["json"]["data"]["method"] == "set_properties"
    assert session.calls[4]["json"]["data"]["params"] == [
        {"did": "987654", "siid": 4, "piid": 4, "value": 3}
    ]

    rooms_cmd = parse_command_payload('{"command": "clean_rooms", "rooms": [1, 3]}')
    client.execute_command(devices[0], rooms_cmd)
    assert session.calls[5]["json"]["data"]["method"] == "action"
    assert session.calls[5]["json"]["data"]["params"]["siid"] == 4
    assert session.calls[5]["json"]["data"]["params"]["aiid"] == 1


def test_network_and_api_errors(tmp_path: Path) -> None:
    session = FakeSession([requests.ConnectionError("dns failure")])
    client = MovaClient(_make_config(tmp_path), session=session)  # type: ignore[arg-type]
    with pytest.raises(MovaNetworkError):
        client.ensure_authenticated()

    session_auth_err = FakeSession([FakeResponse(400, {"error_description": "bad credentials"})])
    client_auth = MovaClient(
        _make_config(tmp_path),
        session=session_auth_err,  # type: ignore[arg-type]
    )
    with pytest.raises(MovaAuthError, match="bad credentials"):
        client_auth.ensure_authenticated()

    session_api_err = FakeSession(
        [
            FakeResponse(200, {"access_token": "a", "refresh_token": "r", "expires_in": 3600}),
            FakeResponse(200, {"code": 50001, "msg": "device offline"}),
        ]
    )
    client_api = MovaClient(
        _make_config(tmp_path),
        session=session_api_err,  # type: ignore[arg-type]
    )
    with pytest.raises(MovaApiError, match="device offline"):
        client_api.get_devices()
