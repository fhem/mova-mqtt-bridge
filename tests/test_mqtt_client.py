"""Unit tests for the local MQTT client (paho-mqtt v2 API)."""

from __future__ import annotations

import json
import ssl
from dataclasses import dataclass, field
from typing import Any

import pytest

from bridge.config import load_config
from bridge.mqtt_client import LocalMqttClient, MqttConnectionError, MqttPublishError


@dataclass
class FakePublishInfo:
    rc: int = 0
    waited: bool = False

    def wait_for_publish(self, timeout: float | None = None) -> None:
        del timeout
        self.waited = True


@dataclass
class FakeMessage:
    topic: str
    payload: bytes


@dataclass
class FakeReasonCode:
    value: int
    is_failure: bool


@dataclass
class FakePahoClient:
    client_id: str
    auto_connect_rc: Any = 0
    connect_exception: Exception | None = None
    publish_rc: int = 0
    will_args: tuple[Any, ...] | None = None
    auth_args: tuple[Any, ...] | None = None
    tls_kwargs: dict[str, Any] | None = None
    reconnect_delays: tuple[int, int] | None = None
    subscriptions: list[tuple[str, int]] = field(default_factory=list)
    published: list[dict[str, Any]] = field(default_factory=list)
    publish_infos: list[FakePublishInfo] = field(default_factory=list)
    connected_to: tuple[str, int, int] | None = None
    loop_started: bool = False
    loop_stopped: bool = False
    disconnected: bool = False
    on_connect: Any = None
    on_disconnect: Any = None
    on_message: Any = None

    def will_set(self, topic: str, payload: str, qos: int = 0, retain: bool = False) -> None:
        self.will_args = (topic, payload, qos, retain)

    def username_pw_set(self, username: str, password: str | None = None) -> None:
        self.auth_args = (username, password)

    def tls_set(self, **kwargs: Any) -> None:
        self.tls_kwargs = kwargs

    def reconnect_delay_set(self, min_delay: int = 1, max_delay: int = 120) -> None:
        self.reconnect_delays = (min_delay, max_delay)

    def connect(self, host: str, port: int, keepalive: int = 60) -> int:
        if self.connect_exception is not None:
            raise self.connect_exception
        self.connected_to = (host, port, keepalive)
        return 0

    def loop_start(self) -> None:
        self.loop_started = True
        if self.on_connect is not None and self.auto_connect_rc is not None:
            self.on_connect(self, None, None, self.auto_connect_rc, None)

    def loop_stop(self) -> None:
        self.loop_stopped = True

    def disconnect(self) -> int:
        self.disconnected = True
        if self.on_disconnect is not None:
            self.on_disconnect(self, None, None, 0, None)
        return 0

    def subscribe(self, topic: str, qos: int = 0) -> tuple[int, int]:
        self.subscriptions.append((topic, qos))
        return (0, 1)

    def publish(
        self,
        topic: str,
        payload: str,
        qos: int = 0,
        retain: bool = False,
    ) -> FakePublishInfo:
        info = FakePublishInfo(rc=self.publish_rc)
        self.publish_infos.append(info)
        self.published.append(
            {"topic": topic, "payload": payload, "qos": qos, "retain": retain}
        )
        return info


def _make_config(**overrides: str):
    env = {
        "MOVA_USERNAME": "user@example.com",
        "MOVA_PASSWORD": "secret-password",
        "MQTT_HOST": "broker.local",
        "MQTT_PORT": "1883",
        "MQTT_TOPIC_PREFIX": "mova",
    }
    env.update(overrides)
    return load_config(env)


def test_mqtt_client_configures_lwt_auth_tls_and_connects() -> None:
    fake = FakePahoClient("test-client")
    cfg = _make_config(
        MQTT_USER="fhem",
        MQTT_PASS="broker-secret",
        MQTT_TLS="true",
        MQTT_PORT="8883",
        MQTT_TOPIC_PREFIX="home/mova",
    )
    received: list[tuple[str, str]] = []
    client = LocalMqttClient(
        cfg,
        on_command=lambda did, payload: received.append((did, payload)),
        client_id="test-client",
        client_factory=lambda _cid: fake,
    )

    assert fake.will_args == ("home/mova/bridge/availability", "offline", 1, True)
    assert fake.auth_args == ("fhem", "broker-secret")
    assert fake.tls_kwargs == {"tls_version": ssl.PROTOCOL_TLS_CLIENT}
    assert fake.reconnect_delays == (5, 300)

    client.connect(timeout=1.0)
    assert client.is_connected is True
    assert fake.connected_to == ("broker.local", 8883, 60)
    assert fake.subscriptions == [("home/mova/+/set", 1)]
    assert fake.published == [
        {
            "topic": "home/mova/bridge/availability",
            "payload": "online",
            "qos": 1,
            "retain": True,
        }
    ]


def test_mqtt_client_publish_state_and_disconnect_gracefully() -> None:
    fake = FakePahoClient("test-client")
    client = LocalMqttClient(
        _make_config(),
        on_command=lambda _did, _payload: None,
        client_factory=lambda _cid: fake,
    )

    with pytest.raises(MqttPublishError):
        client.publish_state("dev1", {"battery": 90})

    client.connect(timeout=1.0)
    client.publish_state("dev1", {"battery": 100, "state": "docked"})

    state_msg = fake.published[-1]
    assert state_msg["topic"] == "mova/dev1/state"
    assert state_msg["retain"] is True
    assert state_msg["qos"] == 1
    assert json.loads(state_msg["payload"]) == {"battery": 100, "state": "docked"}

    client.disconnect_gracefully()
    assert client.is_connected is False
    assert fake.disconnected is True
    assert fake.loop_stopped is True
    assert fake.published[-1] == {
        "topic": "mova/bridge/availability",
        "payload": "offline",
        "qos": 1,
        "retain": True,
    }
    assert fake.publish_infos[-1].waited is True


def test_mqtt_client_message_routing_and_error_isolation() -> None:
    fake = FakePahoClient("test-client")
    received: list[tuple[str, str]] = []

    def on_command(did: str, payload: str) -> None:
        if payload == "boom":
            raise RuntimeError("callback failure")
        received.append((did, payload))

    client = LocalMqttClient(
        _make_config(MQTT_TOPIC_PREFIX="fhem/mova"),
        on_command=on_command,
        client_factory=lambda _cid: fake,
    )
    client.connect(timeout=1.0)

    # Valid device command
    fake.on_message(fake, None, FakeMessage("fhem/mova/12345/set", b"start"))
    # Ignored topics: bridge, nested path, state topic, invalid UTF-8
    fake.on_message(fake, None, FakeMessage("fhem/mova/bridge/set", b"start"))
    fake.on_message(fake, None, FakeMessage("fhem/mova/a/b/set", b"start"))
    fake.on_message(fake, None, FakeMessage("fhem/mova/12345/state", b"{}"))
    fake.on_message(fake, None, FakeMessage("fhem/mova/12345/set", b"\xff\xfe"))
    # Callback exception must not crash network thread
    fake.on_message(fake, None, FakeMessage("fhem/mova/12345/set", b"boom"))

    assert received == [("12345", "start")]


def test_mqtt_client_connect_errors() -> None:
    fake_refused = FakePahoClient("c1", connect_exception=OSError("connection refused"))
    client1 = LocalMqttClient(
        _make_config(),
        on_command=lambda _did, _payload: None,
        client_factory=lambda _cid: fake_refused,
    )
    with pytest.raises(MqttConnectionError, match="connection refused"):
        client1.connect(timeout=0.1)

    fake_rejected = FakePahoClient("c2", auto_connect_rc=FakeReasonCode(5, is_failure=True))
    client2 = LocalMqttClient(
        _make_config(),
        on_command=lambda _did, _payload: None,
        client_factory=lambda _cid: fake_rejected,
    )
    with pytest.raises(MqttConnectionError, match="rejected"):
        client2.connect(timeout=0.05)
    assert fake_rejected.loop_stopped is True


def test_default_factory_uses_paho_v2_api(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys
    import types

    created: dict[str, Any] = {}

    class DummyClient:
        def __init__(self, **kwargs: Any) -> None:
            created.update(kwargs)

    dummy_mqtt = types.ModuleType("paho.mqtt.client")
    dummy_mqtt.CallbackAPIVersion = types.SimpleNamespace(  # type: ignore[attr-defined]
        VERSION2="v2-sentinel"
    )
    dummy_mqtt.MQTTv311 = 4  # type: ignore[attr-defined]
    dummy_mqtt.Client = DummyClient  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "paho", types.ModuleType("paho"))
    monkeypatch.setitem(sys.modules, "paho.mqtt", types.ModuleType("paho.mqtt"))
    monkeypatch.setitem(sys.modules, "paho.mqtt.client", dummy_mqtt)

    from bridge.mqtt_client import _default_paho_client_factory

    client = _default_paho_client_factory("mova-test")
    assert isinstance(client, DummyClient)
    assert created == {
        "callback_api_version": "v2-sentinel",
        "client_id": "mova-test",
        "protocol": 4,
    }


def test_real_paho_v2_client_initialization() -> None:
    paho_mqtt = pytest.importorskip("paho.mqtt.client")
    cfg = _make_config(MQTT_USER="fhem", MQTT_PASS="secret", MQTT_TLS="true")
    client = LocalMqttClient(cfg, on_command=lambda _did, _payload: None)
    assert isinstance(client._client, paho_mqtt.Client)
    assert client.availability_topic == "mova/bridge/availability"
    assert client.command_wildcard_topic == "mova/+/set"
