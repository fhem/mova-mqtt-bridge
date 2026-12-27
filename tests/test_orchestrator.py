"""Unit tests for the bridge orchestrator, backoff, and graceful shutdown."""

from __future__ import annotations

import signal
import threading
from pathlib import Path
from typing import Any

from bridge.__main__ import BridgeOrchestrator, ExponentialBackoff, main
from bridge.config import load_config
from bridge.miot_mapper import MiotCommand
from bridge.mova_client import MovaDevice, MovaNetworkError
from bridge.mqtt_client import MqttConnectionError


class StubMovaClient:
    def __init__(self, devices: list[MovaDevice], props_result: list[dict[str, Any]]) -> None:
        self.region = "eu"
        self.devices = devices
        self.props_result = props_result
        self.executed: list[tuple[str, MiotCommand]] = []
        self.fail_next_get_devices = 0
        self.closed = False

    def get_devices(self) -> list[MovaDevice]:
        if self.fail_next_get_devices > 0:
            self.fail_next_get_devices -= 1
            raise MovaNetworkError("temporary cloud outage")
        return list(self.devices)

    def get_properties(self, device: MovaDevice, properties: Any) -> list[dict[str, Any]]:
        del device, properties
        return list(self.props_result)

    def execute_command(self, device: MovaDevice, command: MiotCommand) -> dict[str, Any]:
        self.executed.append((device.did, command))
        return {"code": 0}

    def close(self) -> None:
        self.closed = True


class StubMqttClient:
    def __init__(self) -> None:
        self.is_connected = False
        self.fail_next_connect = 0
        self.published_states: list[tuple[str, dict[str, Any]]] = []
        self.disconnected_gracefully = False

    def connect(self) -> None:
        if self.fail_next_connect > 0:
            self.fail_next_connect -= 1
            raise MqttConnectionError("broker unreachable")
        self.is_connected = True

    def publish_state(self, device_id: str, state: dict[str, Any]) -> None:
        self.published_states.append((device_id, dict(state)))

    def disconnect_gracefully(self) -> None:
        self.is_connected = False
        self.disconnected_gracefully = True


def test_exponential_backoff_bounds_and_reset() -> None:
    backoff = ExponentialBackoff(initial=5.0, maximum=300.0)
    delays = [backoff.next_delay() for _ in range(8)]
    assert delays == [5.0, 10.0, 20.0, 40.0, 80.0, 160.0, 300.0, 300.0]
    backoff.reset()
    assert backoff.next_delay() == 5.0


def test_orchestrator_poll_command_and_graceful_shutdown(tmp_path: Path) -> None:
    cfg = load_config(
        {
            "MOVA_USERNAME": "u@example.com",
            "MOVA_PASSWORD": "secret",
            "DATA_DIR": str(tmp_path),
            "POLL_INTERVAL": "1",
        }
    )
    device = MovaDevice(did="dev42", model="mova.vacuum.p50", region="eu")
    mova = StubMovaClient(
        devices=[device],
        props_result=[
            {"siid": 2, "piid": 1, "value": 6, "code": 0},
            {"siid": 3, "piid": 1, "value": 98, "code": 0},
            {"siid": 4, "piid": 4, "value": 2, "code": 0},
        ],
    )
    mqtt = StubMqttClient()
    stop_event = threading.Event()

    orchestrator = BridgeOrchestrator(
        cfg,
        mova,  # type: ignore[arg-type]
        mqtt,  # type: ignore[arg-type]
        stop_event=stop_event,
        mqtt_backoff=ExponentialBackoff(initial=0.01, maximum=0.05),
        cloud_backoff=ExponentialBackoff(initial=0.01, maximum=0.05),
    )

    mqtt.fail_next_connect = 1
    mova.fail_next_get_devices = 1

    def trigger_stop() -> None:
        while not mqtt.published_states:
            threading.Event().wait(0.005)
        orchestrator.handle_command("dev42", "dock")
        orchestrator.handle_command("dev42", "invalid_cmd")
        orchestrator.handle_command("unknown_dev", "start")
        orchestrator.request_shutdown(signal.SIGTERM)

    stopper = threading.Thread(target=trigger_stop, daemon=True)
    stopper.start()
    exit_code = orchestrator.run()
    stopper.join(timeout=2.0)

    assert exit_code == 0
    assert mqtt.disconnected_gracefully is True
    assert mova.closed is True
    assert len(mova.executed) == 1
    assert mova.executed[0][0] == "dev42"
    assert mova.executed[0][1].siid == 3
    assert mova.executed[0][1].aiid == 1
    assert mqtt.published_states[0] == (
        "dev42",
        {"state": "docked", "battery": 98, "fan_level": "strong"},
    )


def test_main_returns_nonzero_on_config_error() -> None:
    assert main({}) == 1
