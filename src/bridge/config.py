"""Configuration loader and secret-safe logging utilities."""

from __future__ import annotations

import logging
import os
import re
import sys
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

REDACTED = "***REDACTED***"
VALID_LOG_LEVELS: frozenset[str] = frozenset({"DEBUG", "INFO", "WARNING", "ERROR"})
_TRUTHY_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_FALSY_VALUES: frozenset[str] = frozenset({"0", "false", "no", "off"})

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"""(["']?(?:access_token|refresh_token|password|mqtt_pass|"""
        r"""mova_password|dreame-auth)["']?\s*[:=]\s*["']?)([^"',\s}\]]+)""",
        re.IGNORECASE,
    ),
    re.compile(r"(Authorization\s*[:=]\s*(?:Bearer|Basic)\s+)([^\s,'\"]+)", re.IGNORECASE),
)


class ConfigError(ValueError):
    """Raised when required configuration is missing or invalid."""


@dataclass(frozen=True, slots=True)
class Config:
    """Validated runtime configuration for mova-mqtt-bridge."""

    mova_username: str
    mova_password: str = field(repr=False)
    mova_country: str = "de"
    mqtt_host: str = "127.0.0.1"
    mqtt_port: int = 1883
    mqtt_user: str = ""
    mqtt_pass: str = field(default="", repr=False)
    mqtt_tls: bool = False
    mqtt_topic_prefix: str = "mova"
    poll_interval: int = 30
    data_dir: Path = Path("/data")
    log_level: str = "INFO"

    def secrets(self) -> tuple[str, ...]:
        """Return non-empty secret values that must never appear in logs."""
        values: list[str] = []
        if self.mova_password:
            values.append(self.mova_password)
        if self.mqtt_pass:
            values.append(self.mqtt_pass)
        return tuple(values)


def _parse_bool(name: str, raw_value: str) -> bool:
    normalized = raw_value.strip().lower()
    if normalized in _TRUTHY_VALUES:
        return True
    if normalized in _FALSY_VALUES:
        return False
    raise ConfigError(
        f"Invalid boolean for {name}: {raw_value!r} (expected one of true/false/1/0/yes/no/on/off)"
    )


def _parse_int(
    name: str,
    raw_value: str,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    try:
        parsed = int(raw_value.strip())
    except ValueError as exc:
        raise ConfigError(f"Invalid integer for {name}: {raw_value!r}") from exc

    if minimum is not None and parsed < minimum:
        raise ConfigError(f"{name} must be >= {minimum}, got {parsed}")
    if maximum is not None and parsed > maximum:
        raise ConfigError(f"{name} must be <= {maximum}, got {parsed}")
    return parsed


def load_config(environ: Mapping[str, str] | None = None) -> Config:
    """Load and validate configuration from environment variables (fail-fast)."""
    env = os.environ if environ is None else environ

    mova_username = env.get("MOVA_USERNAME", "").strip()
    if not mova_username:
        raise ConfigError("Missing required environment variable: MOVA_USERNAME")

    mova_password = env.get("MOVA_PASSWORD", "")
    if not mova_password or not mova_password.strip():
        raise ConfigError("Missing required environment variable: MOVA_PASSWORD")

    mova_country = env.get("MOVA_COUNTRY", "de").strip().lower()
    if not mova_country or not mova_country.isascii() or not mova_country.isalpha():
        raise ConfigError(f"Invalid MOVA_COUNTRY value: {mova_country!r}")
    if not (2 <= len(mova_country) <= 5):
        raise ConfigError(f"Invalid MOVA_COUNTRY length: {mova_country!r}")

    mqtt_host = env.get("MQTT_HOST", "127.0.0.1").strip()
    if not mqtt_host or any(ch.isspace() for ch in mqtt_host):
        raise ConfigError("MQTT_HOST must be a non-empty hostname or IP without whitespace")

    mqtt_port = _parse_int("MQTT_PORT", env.get("MQTT_PORT", "1883"), minimum=1, maximum=65535)
    mqtt_user = env.get("MQTT_USER", "").strip()
    mqtt_pass = env.get("MQTT_PASS", "")
    mqtt_tls = _parse_bool("MQTT_TLS", env.get("MQTT_TLS", "false"))

    raw_prefix = env.get("MQTT_TOPIC_PREFIX", "mova").strip().strip("/")
    if not raw_prefix:
        raise ConfigError("MQTT_TOPIC_PREFIX must not be empty")
    if any(ch in raw_prefix for ch in ("#", "+")) or any(ch.isspace() for ch in raw_prefix):
        raise ConfigError(
            f"MQTT_TOPIC_PREFIX must not contain wildcards or whitespace: {raw_prefix!r}"
        )

    poll_interval = _parse_int("POLL_INTERVAL", env.get("POLL_INTERVAL", "30"), minimum=1)

    raw_data_dir = env.get("DATA_DIR", "/data").strip()
    if not raw_data_dir:
        raise ConfigError("DATA_DIR must not be empty")
    data_dir = Path(raw_data_dir)

    log_level = env.get("LOG_LEVEL", "INFO").strip().upper()
    if log_level not in VALID_LOG_LEVELS:
        allowed = ", ".join(sorted(VALID_LOG_LEVELS))
        raise ConfigError(f"Invalid LOG_LEVEL {log_level!r}; expected one of: {allowed}")

    return Config(
        mova_username=mova_username,
        mova_password=mova_password,
        mova_country=mova_country,
        mqtt_host=mqtt_host,
        mqtt_port=mqtt_port,
        mqtt_user=mqtt_user,
        mqtt_pass=mqtt_pass,
        mqtt_tls=mqtt_tls,
        mqtt_topic_prefix=raw_prefix,
        poll_interval=poll_interval,
        data_dir=data_dir,
        log_level=log_level,
    )


class SecretRedactingFilter(logging.Filter):
    """Logging filter that scrubs registered secrets and common token patterns."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._secrets: list[str] = []
        for secret in secrets:
            self.add_secret(secret)

    def add_secret(self, secret: str) -> None:
        """Register an additional runtime secret (e.g., access or refresh token)."""
        if not secret:
            return
        with self._lock:
            if secret not in self._secrets:
                self._secrets.append(secret)
                # Redact longer secrets first to avoid partial substring leakage.
                self._secrets.sort(key=len, reverse=True)

    def redact(self, text: str) -> str:
        """Return *text* with all registered secrets and token patterns masked."""
        result = text
        with self._lock:
            snapshot = tuple(self._secrets)
        for secret in snapshot:
            if secret in result:
                result = result.replace(secret, REDACTED)
        for pattern in _SECRET_PATTERNS:
            result = pattern.sub(rf"\1{REDACTED}", result)
        return result

    def filter(self, record: logging.LogRecord) -> bool:
        """Scrub formatted message and exception text on the log record."""
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        record.msg = self.redact(rendered)
        record.args = None
        if record.exc_text:
            record.exc_text = self.redact(record.exc_text)
        return True


class _SecretRedactingFormatter(logging.Formatter):
    """Formatter wrapper that ensures traceback output is also redacted."""

    def __init__(self, fmt: str, redactor: SecretRedactingFilter) -> None:
        super().__init__(fmt=fmt)
        self._redactor = redactor

    def format(self, record: logging.LogRecord) -> str:
        return self._redactor.redact(super().format(record))


def configure_logging(
    level: str,
    secrets: Iterable[str] = (),
) -> SecretRedactingFilter:
    """Configure application logging with mandatory secret redaction."""
    normalized = level.strip().upper()
    if normalized not in VALID_LOG_LEVELS:
        raise ConfigError(f"Invalid log level: {level!r}")

    redactor = SecretRedactingFilter(secrets)
    handler = logging.StreamHandler(sys.stdout)
    handler.setLevel(getattr(logging, normalized))
    handler.addFilter(redactor)
    handler.setFormatter(
        _SecretRedactingFormatter(
            fmt="%(asctime)s %(levelname)s [%(name)s] %(message)s",
            redactor=redactor,
        )
    )

    root_logger = logging.getLogger()
    root_logger.setLevel(getattr(logging, normalized))
    root_logger.handlers.clear()
    root_logger.addHandler(handler)
    root_logger.addFilter(redactor)

    return redactor
