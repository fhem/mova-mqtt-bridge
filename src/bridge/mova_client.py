"""MOVAhome Cloud API client with token caching, refresh, and MIoT command dispatch."""

from __future__ import annotations

import hashlib
import itertools
import json
import logging
import os
import re
import ssl
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import requests

from bridge.config import Config, SecretRedactingFilter
from bridge.miot_mapper import MiotCommand

logger = logging.getLogger(__name__)

MOVA_API_PORT = 13267
MOVA_DEFAULT_TENANT_ID = "000002"
MOVA_PASSWORD_SALT = "RAylYC%fmSKp7%Tq"  # noqa: S105 - public protocol salt
MOVA_OAUTH_BASIC_AUTH = "Basic ZHJlYW1lX2FwcHYxOkFQXmR2QHpAU1FZVnhOODg="
MOVA_USER_AGENT = "MOVAhome/1.0.0"
MOVA_META_HEADER = "cv=i_1.0.0"
TOKEN_REFRESH_MARGIN_SECONDS = 300
DEFAULT_REQUEST_TIMEOUT = 15.0
AUTH_ERROR_CODES: frozenset[int] = frozenset({401, 40100, 40101, 10002})

COUNTRY_TO_REGION: dict[str, str] = {
    "eu": "eu",
    "de": "eu",
    "at": "eu",
    "ch": "eu",
    "fr": "eu",
    "gb": "eu",
    "uk": "eu",
    "es": "eu",
    "it": "eu",
    "nl": "eu",
    "be": "eu",
    "pl": "eu",
    "se": "eu",
    "no": "eu",
    "dk": "eu",
    "fi": "eu",
    "pt": "eu",
    "cz": "eu",
    "ie": "eu",
    "us": "us",
    "ca": "us",
    "mx": "us",
    "cn": "cn",
    "ru": "ru",
    "sg": "sg",
    "au": "sg",
    "jp": "sg",
    "kr": "sg",
    "in": "sg",
    "my": "sg",
    "th": "sg",
    "vn": "sg",
    "id": "sg",
    "ph": "sg",
}

_HOST_SUFFIX_RE = re.compile(r"-(\d+)\.")


class MovaError(Exception):
    """Base exception for MOVAhome Cloud client errors."""


class MovaAuthError(MovaError):
    """Raised when MOVAhome Cloud authentication or token refresh fails."""


class MovaNetworkError(MovaError):
    """Raised on transient transport, DNS, TLS, or timeout failures."""


class MovaApiError(MovaError):
    """Raised when the MOVAhome Cloud API returns an application error."""


@dataclass(slots=True)
class SessionTokens:
    """Cached OAuth tokens persisted to `${DATA_DIR}/session.json`."""

    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    expires_at: float
    uid: str = ""
    tenant_id: str = MOVA_DEFAULT_TENANT_ID
    region: str = "eu"
    username: str = ""

    def is_expired(self, now: float, margin_seconds: int = TOKEN_REFRESH_MARGIN_SECONDS) -> bool:
        """Return True when the access token is expired or close to expiry."""
        return now >= (self.expires_at - margin_seconds)

    def to_dict(self) -> dict[str, Any]:
        """Serialize session data for disk persistence."""
        return {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "expires_at": self.expires_at,
            "uid": self.uid,
            "tenant_id": self.tenant_id,
            "region": self.region,
            "username": self.username,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SessionTokens:
        """Deserialize session data from disk, raising ValueError if malformed."""
        access_token = data.get("access_token")
        refresh_token = data.get("refresh_token")
        expires_at = data.get("expires_at")
        if not isinstance(access_token, str) or not access_token:
            raise ValueError("Missing access_token in session cache")
        if not isinstance(refresh_token, str) or not refresh_token:
            raise ValueError("Missing refresh_token in session cache")
        if not isinstance(expires_at, (int, float)) or isinstance(expires_at, bool):
            raise ValueError("Invalid expires_at in session cache")
        return cls(
            access_token=access_token,
            refresh_token=refresh_token,
            expires_at=float(expires_at),
            uid=str(data.get("uid", "")),
            tenant_id=str(data.get("tenant_id") or MOVA_DEFAULT_TENANT_ID),
            region=str(data.get("region") or "eu"),
            username=str(data.get("username") or ""),
        )


@dataclass(frozen=True, slots=True)
class MovaDevice:
    """Metadata describing a bound Mova robot vacuum."""

    did: str
    model: str
    region: str
    name: str = ""
    bind_domain: str = ""
    host_suffix: str = "10000"
    online: bool = True


def resolve_region(country: str) -> str:
    """Map an ISO country code (e.g. `de`) to a MOVAhome cloud region (`eu`)."""
    return COUNTRY_TO_REGION.get(country.strip().lower(), "eu")


def extract_host_suffix(bind_domain: str) -> str:
    """Extract the numeric shard suffix from a MOVAhome `bindDomain` value."""
    match = _HOST_SUFFIX_RE.search(bind_domain)
    if match:
        return match.group(1)
    return "10000"


def hash_mova_password(password: str) -> str:
    """Compute the salted MD5 password hash required by the MOVAhome OAuth API."""
    salted = f"{password}{MOVA_PASSWORD_SALT}".encode()
    return hashlib.md5(salted, usedforsecurity=False).hexdigest()


class MovaClient:
    """Thread-safe MOVAhome Cloud API client supporting MIoT REST calls."""

    def __init__(
        self,
        config: Config,
        *,
        session: requests.Session | None = None,
        secret_filter: SecretRedactingFilter | None = None,
        clock: Callable[[], float] = time.time,
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
    ) -> None:
        self._config = config
        self._region = resolve_region(config.mova_country)
        self._base_url = f"https://{self._region}.iot.mova-tech.com:{MOVA_API_PORT}"
        self._session_path: Path = config.data_dir / "session.json"
        self._http = session if session is not None else requests.Session()
        self._owns_http = session is None
        self._secret_filter = secret_filter
        self._clock = clock
        self._timeout = request_timeout
        self._auth_lock = threading.Lock()
        self._request_ids = itertools.count(1)
        self._tokens: SessionTokens | None = None

        self._password_hash = hash_mova_password(config.mova_password)
        if self._secret_filter is not None:
            self._secret_filter.add_secret(config.mova_password)
            self._secret_filter.add_secret(self._password_hash)

    @property
    def region(self) -> str:
        """Resolved MOVAhome cloud region (e.g. `eu`)."""
        return self._region

    @property
    def base_url(self) -> str:
        """Base HTTPS URL for MOVAhome Cloud API requests."""
        return self._base_url

    @property
    def session_path(self) -> Path:
        """Path to the persisted token cache file."""
        return self._session_path

    def close(self) -> None:
        """Close the underlying HTTP session if owned by this client."""
        if self._owns_http:
            self._http.close()

    def _register_tokens(self, tokens: SessionTokens) -> None:
        if self._secret_filter is not None:
            self._secret_filter.add_secret(tokens.access_token)
            self._secret_filter.add_secret(tokens.refresh_token)

    def _load_cached_tokens(self) -> SessionTokens | None:
        if not self._session_path.exists():
            return None
        try:
            raw = self._session_path.read_text(encoding="utf-8")
            loaded = SessionTokens.from_dict(json.loads(raw))
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            logger.warning("Ignoring unreadable session cache at %s: %s", self._session_path, exc)
            return None

        if loaded.username and loaded.username != self._config.mova_username:
            logger.info("Cached session belongs to a different account; re-authenticating")
            return None
        if loaded.region and loaded.region != self._region:
            logger.info("Cached session belongs to region %s; re-authenticating", loaded.region)
            return None

        self._register_tokens(loaded)
        return loaded

    def _save_tokens(self, tokens: SessionTokens) -> None:
        self._register_tokens(tokens)
        data_dir = self._session_path.parent
        try:
            data_dir.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix=".session.", suffix=".tmp", dir=str(data_dir))
            try:
                os.chmod(fd, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(tokens.to_dict(), handle, indent=2)
                    handle.write("\n")
                os.replace(tmp_name, self._session_path)
            except BaseException:
                if os.path.exists(tmp_name):
                    os.unlink(tmp_name)
                raise
        except OSError as exc:
            logger.warning("Could not persist session cache to %s: %s", self._session_path, exc)

    def _base_headers(self, *, tenant_id: str) -> dict[str, str]:
        return {
            "User-Agent": MOVA_USER_AGENT,
            "Tenant-Id": tenant_id,
            "Dreame-Meta": MOVA_META_HEADER,
            "Dreame-Psd": "new",
            "Dreame-Rlc": f"{self._config.mova_country.upper()}-{self._config.mova_country}",
        }

    def _request_oauth_token(self, form_data: dict[str, str], tenant_id: str) -> SessionTokens:
        url = f"{self._base_url}/dreame-auth/oauth/token"
        headers = {
            **self._base_headers(tenant_id=tenant_id),
            "Authorization": MOVA_OAUTH_BASIC_AUTH,
            "Content-Type": "application/x-www-form-urlencoded",
        }
        try:
            response = self._http.post(
                url,
                headers=headers,
                data=form_data,
                timeout=self._timeout,
            )
        except requests.RequestException as exc:
            raise MovaNetworkError(
                f"MOVAhome auth request failed: {exc.__class__.__name__}"
            ) from exc

        if response.status_code >= 500:
            raise MovaNetworkError(f"MOVAhome auth server error: HTTP {response.status_code}")

        try:
            payload = response.json()
        except ValueError as exc:
            raise MovaAuthError(
                f"MOVAhome auth returned non-JSON response (HTTP {response.status_code})"
            ) from exc

        if response.status_code >= 400 or "access_token" not in payload:
            err_desc = (
                payload.get("error_description")
                or payload.get("msg")
                or payload.get("error")
                or "unknown"
            )
            raise MovaAuthError(
                f"MOVAhome authentication failed (HTTP {response.status_code}): {err_desc}"
            )

        expires_in = payload.get("expires_in", 3600)
        expires_seconds = float(expires_in) if isinstance(expires_in, (int, float)) else 3600.0
        tokens = SessionTokens(
            access_token=str(payload["access_token"]),
            refresh_token=str(payload.get("refresh_token") or form_data.get("refresh_token", "")),
            expires_at=self._clock() + max(60.0, expires_seconds),
            uid=str(payload.get("uid", "")),
            tenant_id=str(payload.get("tenant_id") or tenant_id),
            region=self._region,
            username=self._config.mova_username,
        )
        self._tokens = tokens
        self._save_tokens(tokens)
        return tokens

    def _login_with_password(self) -> SessionTokens:
        logger.info("Authenticating with MOVAhome Cloud (region=%s)", self._region)
        form_data = {
            "grant_type": "password",
            "scope": "all",
            "platform": "IOS",
            "type": "account",
            "username": self._config.mova_username,
            "password": self._password_hash,
            "country": self._config.mova_country.upper(),
            "lang": self._config.mova_country.lower(),
        }
        return self._request_oauth_token(form_data, tenant_id=MOVA_DEFAULT_TENANT_ID)

    def _refresh_access_token(self, current: SessionTokens) -> SessionTokens:
        logger.info("Refreshing MOVAhome Cloud access token (region=%s)", self._region)
        form_data = {
            "grant_type": "refresh_token",
            "scope": "all",
            "platform": "IOS",
            "refresh_token": current.refresh_token,
        }
        return self._request_oauth_token(form_data, tenant_id=current.tenant_id)

    def ensure_authenticated(self, *, force_refresh: bool = False) -> SessionTokens:
        """Ensure valid tokens are loaded, refreshing or re-logging in as needed."""
        with self._auth_lock:
            if self._tokens is None:
                self._tokens = self._load_cached_tokens()

            now = self._clock()
            if self._tokens is not None and not force_refresh and not self._tokens.is_expired(now):
                return self._tokens

            if self._tokens is not None and self._tokens.refresh_token:
                try:
                    return self._refresh_access_token(self._tokens)
                except MovaAuthError as exc:
                    logger.warning(
                        "Token refresh rejected (%s); falling back to full login", exc
                    )

            return self._login_with_password()

    def _api_post(
        self,
        path: str,
        body: Mapping[str, Any],
        *,
        retry_on_auth: bool = True,
    ) -> dict[str, Any]:
        tokens = self.ensure_authenticated()
        url = f"{self._base_url}/{path.lstrip('/')}"
        headers = {
            **self._base_headers(tenant_id=tokens.tenant_id),
            "Dreame-Auth": tokens.access_token,
            "Content-Type": "application/json",
        }
        try:
            response = self._http.post(
                url,
                headers=headers,
                json=body,
                timeout=self._timeout,
            )
        except requests.RequestException as exc:
            raise MovaNetworkError(
                f"MOVAhome API request to {path} failed: {exc.__class__.__name__}"
            ) from exc

        if response.status_code == 401 and retry_on_auth:
            logger.info("Received HTTP 401 from %s; refreshing token and retrying", path)
            self.ensure_authenticated(force_refresh=True)
            return self._api_post(path, body, retry_on_auth=False)

        if response.status_code >= 500:
            raise MovaNetworkError(f"MOVAhome API server error: HTTP {response.status_code}")

        try:
            payload = response.json()
        except ValueError as exc:
            raise MovaApiError(
                f"MOVAhome API returned non-JSON payload (HTTP {response.status_code})"
            ) from exc

        if not isinstance(payload, dict):
            raise MovaApiError("Unexpected non-object JSON payload from MOVAhome API")

        code = payload.get("code")
        if isinstance(code, int) and code in AUTH_ERROR_CODES and retry_on_auth:
            logger.info("Received auth error code %s from %s; refreshing token", code, path)
            self.ensure_authenticated(force_refresh=True)
            return self._api_post(path, body, retry_on_auth=False)

        if response.status_code >= 400 or (isinstance(code, int) and code != 0):
            msg = payload.get("msg") or payload.get("message") or "unknown error"
            raise MovaApiError(f"MOVAhome API error on {path} (code={code}): {msg}")

        return payload

    def get_devices(self) -> list[MovaDevice]:
        """Retrieve all Mova devices bound to the authenticated account."""
        payload = self._api_post(
            "dreame-user-iot/iotuserbind/device/listV2",
            {"page": 1, "pageSize": 50},
        )
        data = payload.get("data")
        records: list[Any] = []
        if isinstance(data, dict):
            page = data.get("page")
            if isinstance(page, dict) and isinstance(page.get("records"), list):
                records = page["records"]
            elif isinstance(data.get("records"), list):
                records = data["records"]
        elif isinstance(data, list):
            records = data

        devices: list[MovaDevice] = []
        for item in records:
            if not isinstance(item, dict):
                continue
            did = str(item.get("did", "")).strip()
            if not did:
                continue
            bind_domain = str(item.get("bindDomain") or "")
            devices.append(
                MovaDevice(
                    did=did,
                    model=str(item.get("model") or "unknown"),
                    region=self._region,
                    name=str(item.get("customName") or item.get("name") or did),
                    bind_domain=bind_domain,
                    host_suffix=extract_host_suffix(bind_domain),
                    online=bool(item.get("latestStatus", 1)),
                )
            )
        logger.info("Discovered %d Mova device(s) in region %s", len(devices), self._region)
        return devices

    def _send_miot_command(
        self,
        device: MovaDevice,
        method: str,
        params: object,
    ) -> object:
        request_id = next(self._request_ids)
        path = f"dreame-iot-com-{device.host_suffix}/device/sendCommand"
        body: dict[str, Any] = {
            "did": device.did,
            "id": request_id,
            "data": {
                "did": device.did,
                "id": request_id,
                "method": method,
                "params": params,
            },
        }
        response = self._api_post(path, body)
        data = response.get("data")
        if isinstance(data, dict) and "result" in data:
            return data["result"]
        if "result" in response:
            return response["result"]
        return data

    def get_properties(
        self,
        device: MovaDevice,
        properties: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        """Invoke MIoT `get_properties` for *device*."""
        result = self._send_miot_command(device, "get_properties", list(properties))
        if isinstance(result, list):
            return [entry for entry in result if isinstance(entry, dict)]
        raise MovaApiError(f"Unexpected get_properties result type: {type(result).__name__}")

    def set_properties(
        self,
        device: MovaDevice,
        properties: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        """Invoke MIoT `set_properties` for *device*."""
        result = self._send_miot_command(device, "set_properties", list(properties))
        if isinstance(result, list):
            return [entry for entry in result if isinstance(entry, dict)]
        if isinstance(result, dict):
            return [result]
        return []

    def action(
        self,
        device: MovaDevice,
        siid: int,
        aiid: int,
        params: Sequence[Mapping[str, Any]] = (),
    ) -> dict[str, Any]:
        """Invoke MIoT `action` for *device*."""
        action_params: dict[str, Any] = {
            "did": device.did,
            "siid": siid,
            "aiid": aiid,
            "in": list(params),
        }
        result = self._send_miot_command(device, "action", action_params)
        if isinstance(result, dict):
            return result
        return {"result": result}

    def execute_command(
        self,
        device: MovaDevice,
        command: MiotCommand,
    ) -> list[dict[str, Any]] | dict[str, Any]:
        """Dispatch a normalized :class:`MiotCommand` to *device*."""
        if command.kind == "set_properties":
            if command.piid is None:
                raise MovaApiError("set_properties command is missing piid")
            return self.set_properties(
                device,
                [
                    {
                        "did": device.did,
                        "siid": command.siid,
                        "piid": command.piid,
                        "value": command.value,
                    }
                ],
            )
        if command.aiid is None:
            raise MovaApiError("action command is missing aiid")
        return self.action(device, command.siid, command.aiid, command.params)


def create_cloud_tls_context() -> ssl.SSLContext:
    """Create a strict default TLS context for optional MQTTS cloud connections."""
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context
