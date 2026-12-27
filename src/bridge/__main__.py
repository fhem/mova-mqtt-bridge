"""Entrypoint and lifecycle orchestrator for mova-mqtt-bridge."""

from __future__ import annotations

import logging
import signal
import sys
import threading
import types
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from bridge.config import Config, ConfigError, configure_logging, load_config
from bridge.miot_mapper import (
    MiotMappingError,
    build_poll_properties,
    map_properties_to_state,
    parse_command_payload,
)
from bridge.mova_client import MovaClient, MovaDevice, MovaError
from bridge.mqtt_client import LocalMqttClient, MqttConnectionError, MqttError

logger = logging.getLogger(__name__)

BACKOFF_INITIAL_SECONDS = 5.0
BACKOFF_MAX_SECONDS = 300.0


@dataclass(slots=True)
class ExponentialBackoff:
    """Exponential backoff timer bounded between `initial` and `maximum` seconds."""

    initial: float = BACKOFF_INITIAL_SECONDS
    maximum: float = BACKOFF_MAX_SECONDS
    factor: float = 2.0
    _current: float = 0.0

    def next_delay(self) -> float:
        """Return the next backoff delay in seconds and advance internal state."""
        delay = self.initial if self._current <= 0.0 else min(self.maximum, self._current)
        self._current = min(self.maximum, delay * self.factor)
        return delay

    def reset(self) -> None:
        """Reset backoff delay back to the initial value."""
        self._current = 0.0


class BridgeOrchestrator:
    """Coordinates MOVAhome Cloud polling, command execution, reconnects, and shutdown."""

    def __init__(
        self,
        config: Config,
        mova_client: MovaClient,
        mqtt_client: LocalMqttClient | None = None,
        *,
        stop_event: threading.Event | None = None,
        mqtt_backoff: ExponentialBackoff | None = None,
        cloud_backoff: ExponentialBackoff | None = None,
    ) -> None:
        self._config = config
        self._mova = mova_client
        self._stop_event = stop_event if stop_event is not None else threading.Event()
        self._mqtt = (
            mqtt_client
            if mqtt_client is not None
            else LocalMqttClient(config, on_command=self.handle_command)
        )
        self._mqtt_backoff = mqtt_backoff or ExponentialBackoff()
        self._cloud_backoff = cloud_backoff or ExponentialBackoff()
        self._devices_lock = threading.Lock()
        self._devices: dict[str, MovaDevice] = {}
        self._states: dict[str, dict[str, Any]] = {}

    @property
    def stop_event(self) -> threading.Event:
        """Event triggered when graceful shutdown is requested."""
        return self._stop_event

    def request_shutdown(
        self,
        signum: int | None = None,
        _frame: types.FrameType | None = None,
    ) -> None:
        """Signal the orchestrator loop to stop cleanly."""
        if signum is not None:
            try:
                sig_name = signal.Signals(signum).name
            except ValueError:
                sig_name = str(signum)
            logger.info("Received signal %s; initiating graceful shutdown", sig_name)
        self._stop_event.set()

    def _install_signal_handlers(self) -> None:
        if threading.current_thread() is not threading.main_thread():
            return
        signal.signal(signal.SIGTERM, self.request_shutdown)
        signal.signal(signal.SIGINT, self.request_shutdown)

    def discover_devices(self) -> list[MovaDevice]:
        """Fetch devices from MOVAhome Cloud and update the local registry."""
        devices = self._mova.get_devices()
        with self._devices_lock:
            self._devices = {device.did: device for device in devices}
        return devices

    def poll_device(self, device: MovaDevice) -> dict[str, Any]:
        """Poll a single device's MIoT properties and publish its state to MQTT."""
        raw_properties = self._mova.get_properties(device, build_poll_properties(device.did))
        with self._devices_lock:
            previous = self._states.get(device.did)
        mapped = map_properties_to_state(raw_properties, base_state=previous)
        with self._devices_lock:
            self._states[device.did] = dict(mapped)
        self._mqtt.publish_state(device.did, mapped)
        logger.debug("Published updated state for device %s", device.did)
        return mapped

    def poll_all_devices(self) -> None:
        """Ensure devices are known and poll all discovered devices."""
        with self._devices_lock:
            devices = list(self._devices.values())
        if not devices:
            devices = self.discover_devices()
            if not devices:
                logger.warning("No Mova devices found on account; will retry on next poll")
                return

        for device in devices:
            if self._stop_event.is_set():
                return
            self.poll_device(device)

    def handle_command(self, device_id: str, payload: str) -> None:
        """Parse an incoming MQTT command payload and dispatch it to MOVAhome Cloud."""
        try:
            command = parse_command_payload(payload)
        except MiotMappingError as exc:
            logger.warning("Ignoring invalid command for device %s: %s", device_id, exc)
            return

        with self._devices_lock:
            device = self._devices.get(device_id)
        if device is None:
            logger.warning("Ignoring command for unknown device %s", device_id)
            return

        try:
            self._mova.execute_command(device, command)
            logger.info("Executed %s command for device %s", command.kind, device_id)
        except MovaError as exc:
            logger.error("Failed to dispatch command to device %s: %s", device_id, exc)
            return

        # Best-effort immediate refresh so FHEM sees updated state immediately.
        if not self._stop_event.is_set() and self._mqtt.is_connected:
            try:
                self.poll_device(device)
            except (MovaError, MqttError) as exc:
                logger.debug("Post-command state refresh failed for %s: %s", device_id, exc)

    def _ensure_mqtt_connected(self) -> bool:
        while not self._stop_event.is_set():
            if self._mqtt.is_connected:
                self._mqtt_backoff.reset()
                return True
            try:
                self._mqtt.connect()
                self._mqtt_backoff.reset()
                return True
            except (MqttConnectionError, OSError) as exc:
                delay = self._mqtt_backoff.next_delay()
                logger.warning(
                    "Local MQTT broker connection failed (%s); retrying in %.0fs",
                    exc,
                    delay,
                )
                self._stop_event.wait(delay)
        return False

    def run(self) -> int:
        """Run the bridge until SIGTERM/SIGINT, always shutting down cleanly."""
        self._install_signal_handlers()
        logger.info(
            "Starting mova-mqtt-bridge (region=%s, prefix=%s, poll_interval=%ds)",
            self._mova.region,
            self._config.mqtt_topic_prefix,
            self._config.poll_interval,
        )

        try:
            while not self._stop_event.is_set():
                if not self._ensure_mqtt_connected():
                    break

                try:
                    self.poll_all_devices()
                    self._cloud_backoff.reset()
                except (MovaError, MqttError, OSError) as exc:
                    delay = self._cloud_backoff.next_delay()
                    logger.warning(
                        "Bridge sync error (%s); retrying in %.0fs",
                        exc,
                        delay,
                    )
                    self._stop_event.wait(delay)
                    continue

                self._stop_event.wait(self._config.poll_interval)
        finally:
            logger.info("Shutting down mova-mqtt-bridge")
            self._mqtt.disconnect_gracefully()
            self._mova.close()

        return 0


def main(environ: Mapping[str, str] | None = None) -> int:
    """Process entrypoint for `python -m bridge`."""
    try:
        config = load_config(environ)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 1

    redactor = configure_logging(config.log_level, secrets=config.secrets())
    mova_client = MovaClient(config, secret_filter=redactor)
    orchestrator = BridgeOrchestrator(config, mova_client)
    return orchestrator.run()


if __name__ == "__main__":
    sys.exit(main())
