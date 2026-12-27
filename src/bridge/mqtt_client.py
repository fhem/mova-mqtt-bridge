"""Local MQTT broker client using the paho-mqtt v2 callback API."""

from __future__ import annotations

import contextlib
import json
import logging
import ssl
import threading
import uuid
from collections.abc import Callable, Mapping
from typing import Any, Literal, Protocol

from bridge.config import Config

logger = logging.getLogger(__name__)

CommandCallback = Callable[[str, str], None]
AvailabilityState = Literal["online", "offline"]


class PublishInfoProtocol(Protocol):
    """Minimal protocol satisfied by `paho.mqtt.client.MQTTMessageInfo`."""

    rc: int

    def wait_for_publish(self, timeout: float | None = None) -> None: ...


class PahoClientProtocol(Protocol):
    """Minimal protocol satisfied by `paho.mqtt.client.Client` (v2 API)."""

    on_connect: object
    on_disconnect: object
    on_message: object

    def will_set(
        self,
        topic: str,
        payload: str | bytes | None = None,
        qos: int = 0,
        retain: bool = False,
    ) -> None: ...

    def username_pw_set(self, username: str, password: str | None = None) -> None: ...

    def tls_set(self, *, tls_version: int | None = None) -> None: ...

    def reconnect_delay_set(self, min_delay: int = 1, max_delay: int = 120) -> None: ...

    def connect(self, host: str, port: int = 1883, keepalive: int = 60) -> int: ...

    def loop_start(self) -> object: ...

    def loop_stop(self) -> object: ...

    def disconnect(self) -> object: ...

    def subscribe(self, topic: str, qos: int = 0) -> object: ...

    def publish(
        self,
        topic: str,
        payload: str | bytes | None = None,
        qos: int = 0,
        retain: bool = False,
    ) -> PublishInfoProtocol: ...


class MqttError(Exception):
    """Base exception for local MQTT client failures."""


class MqttConnectionError(MqttError):
    """Raised when connecting to the local MQTT broker fails."""


class MqttPublishError(MqttError):
    """Raised when publishing a message to the local MQTT broker fails."""


def _is_reason_code_failure(reason_code: object) -> bool:
    is_failure = getattr(reason_code, "is_failure", None)
    if isinstance(is_failure, bool):
        return is_failure
    if isinstance(reason_code, int):
        return reason_code != 0
    return str(reason_code).lower() not in {"0", "success"}


def _default_paho_client_factory(client_id: str) -> PahoClientProtocol:
    import paho.mqtt.client as mqtt

    client: PahoClientProtocol = mqtt.Client(
        callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
        client_id=client_id,
        protocol=mqtt.MQTTv311,
    )
    return client


class LocalMqttClient:
    """Manages local MQTT connectivity, LWT availability, state publishing, and commands."""

    def __init__(
        self,
        config: Config,
        on_command: CommandCallback,
        *,
        client_id: str | None = None,
        client_factory: Callable[[str], PahoClientProtocol] | None = None,
    ) -> None:
        self._config = config
        self._on_command = on_command
        self._prefix = config.mqtt_topic_prefix
        self._client_id = client_id or f"mova-mqtt-bridge-{uuid.uuid4().hex[:8]}"
        self._factory = client_factory or _default_paho_client_factory

        self._client: PahoClientProtocol = self._factory(self._client_id)
        self._connected_event = threading.Event()
        self._connect_error: str | None = None
        self._loop_started = False
        self._state_lock = threading.Lock()

        self._configure_client()

    @property
    def availability_topic(self) -> str:
        """Retained LWT/availability topic."""
        return f"{self._prefix}/bridge/availability"

    @property
    def command_wildcard_topic(self) -> str:
        """Wildcard subscription topic for device commands."""
        return f"{self._prefix}/+/set"

    @property
    def is_connected(self) -> bool:
        """Return True when the local broker connection is active."""
        return self._connected_event.is_set()

    def state_topic(self, device_id: str) -> str:
        """Return the retained state topic for *device_id*."""
        return f"{self._prefix}/{device_id}/state"

    def command_topic(self, device_id: str) -> str:
        """Return the command topic for *device_id*."""
        return f"{self._prefix}/{device_id}/set"

    def extract_device_id(self, topic: str) -> str | None:
        """Extract `device_id` from `{prefix}/{device_id}/set`, or None if invalid."""
        expected_prefix = f"{self._prefix}/"
        if not topic.startswith(expected_prefix) or not topic.endswith("/set"):
            return None
        middle = topic[len(expected_prefix) : -len("/set")]
        if not middle or "/" in middle or middle == "bridge":
            return None
        return middle

    def _configure_client(self) -> None:
        self._client.will_set(
            self.availability_topic,
            payload="offline",
            qos=1,
            retain=True,
        )
        if self._config.mqtt_user:
            self._client.username_pw_set(
                self._config.mqtt_user,
                self._config.mqtt_pass if self._config.mqtt_pass else None,
            )
        if self._config.mqtt_tls:
            self._client.tls_set(tls_version=ssl.PROTOCOL_TLS_CLIENT)

        if hasattr(self._client, "reconnect_delay_set"):
            self._client.reconnect_delay_set(min_delay=5, max_delay=300)

        self._client.on_connect = self._on_connect
        self._client.on_disconnect = self._on_disconnect
        self._client.on_message = self._on_message

    def _on_connect(
        self,
        client: PahoClientProtocol,
        userdata: object,
        flags: object,
        reason_code: object,
        properties: object = None,
    ) -> None:
        del userdata, flags, properties
        if _is_reason_code_failure(reason_code):
            self._connect_error = f"MQTT broker rejected connection (reason_code={reason_code})"
            self._connected_event.clear()
            logger.error("%s", self._connect_error)
            return

        self._connect_error = None
        self._connected_event.set()
        logger.info(
            "Connected to local MQTT broker %s:%d",
            self._config.mqtt_host,
            self._config.mqtt_port,
        )
        client.subscribe(self.command_wildcard_topic, qos=1)
        client.publish(self.availability_topic, payload="online", qos=1, retain=True)

    def _on_disconnect(
        self,
        client: PahoClientProtocol,
        userdata: object,
        disconnect_flags: object,
        reason_code: object,
        properties: object = None,
    ) -> None:
        del client, userdata, disconnect_flags, properties
        self._connected_event.clear()
        if _is_reason_code_failure(reason_code):
            logger.warning(
                "Unexpected disconnect from local MQTT broker (reason_code=%s)",
                reason_code,
            )
        else:
            logger.info("Disconnected from local MQTT broker")

    def _on_message(
        self,
        client: PahoClientProtocol,
        userdata: object,
        message: object,
    ) -> None:
        del client, userdata
        topic = str(getattr(message, "topic", ""))
        device_id = self.extract_device_id(topic)
        if device_id is None:
            logger.debug("Ignoring MQTT message on unrelated topic %s", topic)
            return

        raw_payload = getattr(message, "payload", b"")
        if isinstance(raw_payload, bytes):
            try:
                payload_text = raw_payload.decode("utf-8")
            except UnicodeDecodeError:
                logger.warning("Ignoring non-UTF-8 MQTT command payload for device %s", device_id)
                return
        else:
            payload_text = str(raw_payload)

        logger.debug("Received MQTT command for device %s on %s", device_id, topic)
        try:
            self._on_command(device_id, payload_text)
        except Exception as exc:
            logger.error("Unhandled error while processing command for %s: %s", device_id, exc)

    def connect(self, timeout: float = 10.0) -> None:
        """Connect to the local MQTT broker and start the background network loop."""
        with self._state_lock:
            if self._connected_event.is_set():
                return
            self._connect_error = None
            try:
                self._client.connect(
                    self._config.mqtt_host,
                    self._config.mqtt_port,
                    keepalive=60,
                )
            except OSError as exc:
                raise MqttConnectionError(
                    f"Failed to connect to MQTT broker "
                    f"{self._config.mqtt_host}:{self._config.mqtt_port}: {exc}"
                ) from exc

            if not self._loop_started:
                self._client.loop_start()
                self._loop_started = True

        if not self._connected_event.wait(timeout=timeout):
            reason = self._connect_error or f"Timed out after {timeout:.1f}s waiting for CONNACK"
            self._stop_loop_quietly()
            raise MqttConnectionError(reason)

    def _stop_loop_quietly(self) -> None:
        with self._state_lock:
            if self._loop_started:
                try:
                    self._client.loop_stop()
                except Exception as exc:
                    logger.debug("Ignoring error while stopping MQTT loop: %s", exc)
                self._loop_started = False

    def publish_availability(self, status: AvailabilityState) -> PublishInfoProtocol:
        """Publish retained `online` or `offline` status to the bridge availability topic."""
        return self._client.publish(
            self.availability_topic,
            payload=status,
            qos=1,
            retain=True,
        )

    def publish_state(self, device_id: str, state: Mapping[str, Any]) -> None:
        """Publish a device's flat JSON state to `{prefix}/{device_id}/state` (retained)."""
        if not self.is_connected:
            raise MqttPublishError("Cannot publish device state while disconnected from broker")

        payload = json.dumps(dict(state), sort_keys=True, separators=(",", ":"))
        info = self._client.publish(
            self.state_topic(device_id),
            payload=payload,
            qos=1,
            retain=True,
        )
        rc = getattr(info, "rc", 0)
        if rc != 0:
            raise MqttPublishError(f"MQTT publish failed for device {device_id} (rc={rc})")

    def disconnect_gracefully(self, timeout: float = 2.0) -> None:
        """Publish `offline` availability, flush, and cleanly disconnect from the broker."""
        try:
            if self._connected_event.is_set():
                info = self.publish_availability("offline")
                wait_fn = getattr(info, "wait_for_publish", None)
                if callable(wait_fn):
                    with contextlib.suppress(RuntimeError, ValueError):
                        wait_fn(timeout=timeout)
            self._client.disconnect()
        except Exception as exc:
            logger.debug("Error during MQTT disconnect: %s", exc)
        finally:
            self._connected_event.clear()
            self._stop_loop_quietly()
