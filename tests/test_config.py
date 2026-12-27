"""Unit tests for configuration validation and secret-safe logging."""

from __future__ import annotations

import io
import logging
from pathlib import Path

import pytest

from bridge.config import (
    REDACTED,
    ConfigError,
    SecretRedactingFilter,
    configure_logging,
    load_config,
)


def _base_env(**overrides: str) -> dict[str, str]:
    env = {
        "MOVA_USERNAME": "user@example.com",
        "MOVA_PASSWORD": "SuperSecretMovaPassword123!",
    }
    env.update(overrides)
    return env


def test_load_config_defaults() -> None:
    cfg = load_config(_base_env())
    assert cfg.mova_username == "user@example.com"
    assert cfg.mova_password == "SuperSecretMovaPassword123!"
    assert cfg.mova_country == "de"
    assert cfg.mqtt_host == "127.0.0.1"
    assert cfg.mqtt_port == 1883
    assert cfg.mqtt_user == ""
    assert cfg.mqtt_pass == ""
    assert cfg.mqtt_tls is False
    assert cfg.mqtt_topic_prefix == "mova"
    assert cfg.poll_interval == 30
    assert cfg.data_dir == Path("/data")
    assert cfg.log_level == "INFO"


def test_load_config_custom_values() -> None:
    cfg = load_config(
        _base_env(
            MOVA_COUNTRY="US",
            MQTT_HOST="mosquitto.local",
            MQTT_PORT="8883",
            MQTT_USER="fhem",
            MQTT_PASS="MqttSecretPass!",
            MQTT_TLS="true",
            MQTT_TOPIC_PREFIX="/smarthome/mova/",
            POLL_INTERVAL="45",
            DATA_DIR="/var/lib/mova",
            LOG_LEVEL="debug",
        )
    )
    assert cfg.mova_country == "us"
    assert cfg.mqtt_host == "mosquitto.local"
    assert cfg.mqtt_port == 8883
    assert cfg.mqtt_user == "fhem"
    assert cfg.mqtt_pass == "MqttSecretPass!"
    assert cfg.mqtt_tls is True
    assert cfg.mqtt_topic_prefix == "smarthome/mova"
    assert cfg.poll_interval == 45
    assert cfg.data_dir == Path("/var/lib/mova")
    assert cfg.log_level == "DEBUG"


@pytest.mark.parametrize(
    "missing_key",
    ["MOVA_USERNAME", "MOVA_PASSWORD"],
)
def test_load_config_missing_required_fails_fast(missing_key: str) -> None:
    env = _base_env()
    del env[missing_key]
    with pytest.raises(ConfigError, match=missing_key):
        load_config(env)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("MOVA_USERNAME", "   "),
        ("MOVA_PASSWORD", "   "),
        ("MOVA_COUNTRY", "123"),
        ("MOVA_COUNTRY", "a"),
        ("MQTT_HOST", ""),
        ("MQTT_HOST", "broker local"),
        ("MQTT_PORT", "0"),
        ("MQTT_PORT", "65536"),
        ("MQTT_PORT", "not-a-port"),
        ("MQTT_TLS", "maybe"),
        ("MQTT_TOPIC_PREFIX", "///"),
        ("MQTT_TOPIC_PREFIX", "mova/#"),
        ("MQTT_TOPIC_PREFIX", "mova/+/state"),
        ("POLL_INTERVAL", "0"),
        ("POLL_INTERVAL", "-10"),
        ("POLL_INTERVAL", "thirty"),
        ("DATA_DIR", "   "),
        ("LOG_LEVEL", "TRACE"),
    ],
)
def test_load_config_invalid_values_fail_fast(key: str, value: str) -> None:
    with pytest.raises(ConfigError):
        load_config(_base_env(**{key: value}))


def test_config_repr_hides_secrets() -> None:
    cfg = load_config(_base_env(MQTT_PASS="SuperSecretMqttPass999!"))
    rendered = repr(cfg)
    assert "SuperSecretMovaPassword123!" not in rendered
    assert "SuperSecretMqttPass999!" not in rendered
    assert "user@example.com" in rendered


def test_secret_redacting_filter_and_debug_logging() -> None:
    stream = io.StringIO()
    mova_secret = "MovaPass#Secret42"
    mqtt_secret = "MqttPass#Secret99"
    token_secret = "eyJhbGciOiJIUzI1NiJ9.supersecretpayload"

    redactor = configure_logging("DEBUG", secrets=(mova_secret, mqtt_secret))
    redactor.add_secret(token_secret)

    root = logging.getLogger()
    handler = root.handlers[0]
    assert isinstance(handler, logging.StreamHandler)
    handler.setStream(stream)

    test_logger = logging.getLogger("bridge.test")
    test_logger.debug("Password is %s and mqtt pass is %s", mova_secret, mqtt_secret)
    test_logger.debug(
        'Headers: Authorization: Bearer %s {"refresh_token": "tok_refresh_xyz"}',
        token_secret,
    )
    try:
        raise RuntimeError(f"Leaked {mova_secret} and {token_secret}")
    except RuntimeError:
        test_logger.exception("Failure while calling API")

    output = stream.getvalue()
    assert mova_secret not in output
    assert mqtt_secret not in output
    assert token_secret not in output
    assert "tok_refresh_xyz" not in output
    assert REDACTED in output


def test_secret_filter_direct_redact() -> None:
    filt = SecretRedactingFilter(["my-secret-value"])
    masked = filt.redact("payload password=other_secret token=my-secret-value")
    assert "my-secret-value" not in masked
    assert "other_secret" not in masked
    assert masked.count(REDACTED) == 2
