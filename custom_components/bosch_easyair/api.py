"""Client primitives for Bosch EasyAir/BCC thermostats."""
from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from json import dumps as json_dumps, loads as json_loads
import logging
import re
import time
from typing import Any
from urllib.parse import urljoin, urlsplit

from aiohttp import ClientError, ClientResponse, ClientSession, ClientTimeout
from homeassistant.const import UnitOfTemperature

from .const import (
    BCC_API_BASE_URL,
    COGNITO_CLIENT_ID,
    COGNITO_OAUTH_REDIRECT_URI,
    DEFAULT_LANGUAGE_TAG,
    EASYAIR_AUTH_BASE_URL,
    EASYAIR_USER_AGENT,
)

_LOGGER = logging.getLogger(__name__)

TOKEN_PATH = "/oauth2/token"

# RFC 6749 error codes that mean the grant itself is dead. Cognito answers with
# HTTP 400 (not 401) for an expired or revoked refresh token, so these have to
# be mapped explicitly or reauth never fires.
OAUTH_AUTH_ERROR_CODES = frozenset(
    {
        "access_denied",
        "invalid_client",
        "invalid_grant",
        "invalid_request",
        "invalid_scope",
        "unauthorized_client",
        "unsupported_grant_type",
    }
)

REDACTED = "<redacted>"
SENSITIVE_RESPONSE_KEYS = frozenset(
    {
        "accesstoken",
        "accountid",
        "apikey",
        "authorization",
        "authorizationcode",
        "clientsecret",
        "codeverifier",
        "cookie",
        "deviceid",
        "email",
        "errordescription",
        "gatewayid",
        "idtoken",
        "password",
        "phone",
        "refreshtoken",
        "secret",
        "serialnumber",
        "session",
        "sessionid",
        "token",
        "userid",
        "username",
    }
)
_SENSITIVE_TEXT_VALUE_RE = re.compile(
    r"(?i)\b(access[_-]?token|refresh[_-]?token|id[_-]?token|api[_-]?key|"
    r"authorization|authorization[_-]?code|client[_-]?secret|password|secret|"
    r"code[_-]?verifier|device[_-]?id|gateway[_-]?id|serial[_-]?number|"
    r"account[_-]?id|user[_-]?id|username|email|phone|cookie|session[_-]?id)"
    r"\b(\s*[:=]\s*)([^\s,;&]+)"
)
_BEARER_TOKEN_RE = re.compile(r"(?i)\bBearer\s+[^\s,;&]+")
_JWT_RE = re.compile(
    r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b"
)
_EMAIL_RE = re.compile(r"\b[^\s@]+@[^\s@]+\.[^\s@]+\b")
_DEVICE_IDENTIFIER_RE = re.compile(
    r"(?i)\b(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}\b|"
    r"\b(?=[0-9a-f]{12}\b)(?=[0-9a-f]*[a-f])[0-9a-f]{12}\b"
)

# Setpoint pairs arrive as "<cool>-<heat>"; both halves may be negative, so the
# separator cannot be found by splitting on the first "-".
_TEMP_PAIR_RE = re.compile(
    r"^\s*(?P<cool>[+-]?\d+(?:\.\d+)?)\s*-\s*(?P<heat>[+-]?\d+(?:\.\d+)?)\s*$"
)

# Ceiling value for a "reasonable" Celsius temp. Anything higher than this
# _must_ be intended to be Fahrenheit 
_CELSIUS_CEILING = 35

# Keys we know how to read out of a /control/status payload. Used to detect a
# response shape we did not expect (e.g. a {"data": {...}} envelope).
_STATUS_FIELDS = frozenset(
    {
        "fanstatus",
        "humidity",
        "mode",
        "power",
        "roomTemp",
        "room_temp",
        "stage",
        "temp",
        "tempUnit",
        "temp_unit",
    }
)

BCC_MODE_OFF = "0"
BCC_MODE_COOL = "1"
BCC_MODE_HEAT = "2"
BCC_MODE_AUTO = "3"

BCC_TO_HVAC_MODE = {
    BCC_MODE_OFF: "off",
    BCC_MODE_COOL: "cool",
    BCC_MODE_HEAT: "heat",
    BCC_MODE_AUTO: "auto",
}
HVAC_MODE_TO_BCC = {value: key for key, value in BCC_TO_HVAC_MODE.items()}


class EasyAirError(Exception):
    """Base exception for EasyAir API errors."""


class EasyAirAuthError(EasyAirError):
    """Raised when the EasyAir API rejects credentials."""


class EasyAirConnectionError(EasyAirError):
    """Raised when the EasyAir API cannot be reached."""


class EasyAirInvalidInputError(EasyAirError):
    """Raised when a requested change cannot be expressed for this thermostat.

    Distinct from the connection/auth failures because it is the caller's
    request that is wrong, not the cloud: entity code maps it to
    ``ServiceValidationError`` so the message reaches the user.
    """


@dataclass(frozen=True)
class EasyAirTokens:
    """EasyAir OAuth tokens."""

    access_token: str
    refresh_token: str | None = None
    expires_in: int | None = None


@dataclass(frozen=True)
class EasyAirThermostat:
    """Normalized thermostat state used by Home Assistant entities."""

    id: str
    name: str
    model: str | None
    serial_number: str | None
    firmware_version: str | None
    wifi_firmware_version: str | None
    current_temperature: float | None
    target_temperature: float | None
    target_temperature_low: float | None
    target_temperature_high: float | None
    min_temperature: float | None
    max_temperature: float | None
    humidity: int | None
    temperature_unit: UnitOfTemperature
    hvac_mode: str | None
    hvac_action: str | None
    available_modes: list[str]
    raw: Mapping[str, Any]
    # Defaulted fields sit after ``raw`` so existing keyword constructions keep
    # working; they are populated by ``_parse_thermostat`` like the rest.
    fan_running: bool | None = None
    fan_setting: bool | None = None
    stage: str | None = None
    power: str | None = None


class EasyAirClient:
    """Async client for the Bosch EasyAir BCC cloud API."""

    def __init__(
        self,
        session: ClientSession,
        access_token: str,
        refresh_token: str | None = None,
        token_updater: Callable[[EasyAirTokens], Awaitable[None]] | None = None,
        api_base_url: str = BCC_API_BASE_URL,
        auth_base_url: str = EASYAIR_AUTH_BASE_URL,
        language_tag: str = DEFAULT_LANGUAGE_TAG,
    ) -> None:
        """Initialize the client."""
        self._session = session
        self._access_token = access_token
        self._refresh_token = refresh_token
        self._token_updater = token_updater
        self._api_base_url = api_base_url.rstrip("/") + "/"
        self._auth_base_url = auth_base_url.rstrip("/") + "/"
        self._language_tag = language_tag
        self._refresh_lock = asyncio.Lock()
        self._temperature_units: dict[str, UnitOfTemperature] = {}

    async def async_get_thermostats(self) -> list[EasyAirThermostat]:
        """Return BCC thermostats visible to the configured EasyAir account."""
        payload = await self._request("GET", "/device/list")
        devices = payload.get("data", []) if isinstance(payload, Mapping) else []
        thermostats: list[EasyAirThermostat] = []

        for device in devices:
            if not isinstance(device, Mapping):
                continue
            device_id = _as_string(device.get("gatewayId"))
            if not device_id:
                continue

            raw = dict(device)
            listed_temperature_unit = _explicit_temperature_unit(raw)
            try:
                status = await self.async_get_status(device_id)
            except EasyAirError as err:
                _LOGGER.debug(
                    "Falling back to device/list state for %s: %s", device_id, err
                )
            else:
                if isinstance(status, Mapping):
                    raw.update(_unwrap_status(status, device_id))
                elif status is not None:
                    _LOGGER.debug(
                        "Ignoring non-mapping status for %s: %r", device_id, status
                    )

            thermostat = _parse_thermostat(
                raw,
                fallback_temperature_unit=(
                    listed_temperature_unit
                    or self._temperature_units.get(device_id)
                ),
            )
            self._temperature_units[device_id] = thermostat.temperature_unit
            thermostats.append(thermostat)

        _LOGGER.debug("Parsed %s EasyAir thermostat(s)", len(thermostats))
        return thermostats

    async def async_get_status(self, device_id: str) -> Any:
        """Return detailed BCC status for a thermostat.

        The BCC endpoint normally returns a mapping, but a 204 yields ``None``
        and a malformed response could yield a non-mapping value; callers must
        guard accordingly.
        """
        return await self._request(
            "GET",
            "/control/status",
            params={"device_id": device_id, "timestamp": _timestamp_ms()},
        )

    async def async_exchange_authorization_code(
        self, code: str, code_verifier: str
    ) -> EasyAirTokens:
        """Exchange an EasyAir authorization code for OAuth tokens."""
        payload = await self._request(
            "POST",
            TOKEN_PATH,
            base_url=self._auth_base_url,
            auth=False,
            token_request=True,
            form={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": COGNITO_CLIENT_ID,
                "redirect_uri": COGNITO_OAUTH_REDIRECT_URI,
                "code_verifier": code_verifier,
            },
        )
        tokens = _tokens_from_payload(payload)
        self._access_token = tokens.access_token
        self._refresh_token = tokens.refresh_token
        if self._token_updater:
            await self._token_updater(tokens)
        return tokens

    async def async_set_temperature(
        self,
        device_id: str,
        *,
        target_temperature: float | None = None,
        target_temperature_low: float | None = None,
        target_temperature_high: float | None = None,
        current: EasyAirThermostat | None = None,
    ) -> None:
        """Set thermostat setpoint values."""
        cool_setpoint = current.target_temperature_high if current else None
        heat_setpoint = current.target_temperature_low if current else None

        if target_temperature is not None:
            # BCC always writes both setpoints, so a lone target temperature is
            # only meaningful when the current mode says which half it is. In
            # auto/off (or with no known state) guessing would silently move the
            # cool setpoint, so refuse instead.
            mode = current.hvac_mode if current else None
            if mode == "cool":
                cool_setpoint = target_temperature
            elif mode == "heat":
                heat_setpoint = target_temperature
            else:
                raise EasyAirInvalidInputError(
                    "A single target temperature is ambiguous in "
                    f"{mode or 'unknown'} mode; set the low and high "
                    "setpoints instead"
                )

        if target_temperature_low is not None:
            heat_setpoint = target_temperature_low
        if target_temperature_high is not None:
            cool_setpoint = target_temperature_high

        if cool_setpoint is None and heat_setpoint is None:
            return
        if cool_setpoint is None or heat_setpoint is None:
            raise EasyAirInvalidInputError(
                "Both BCC cool and heat setpoints are required"
            )

        await self._request(
            "POST",
            "/control/temp",
            json={
                "device_id": device_id,
                "temp": _format_temp_pair(cool_setpoint, heat_setpoint),
                # The captured app always writes a permanent hold, which
                # overrides the thermostat's own schedule until it is cleared
                # from the app. Documented in README.md; releasing the hold
                # needs a control call we have not captured.
                "hold": "1",
                "timestamp": _timestamp_ms(),
            },
        )

    async def async_set_hvac_mode(self, device_id: str, hvac_mode: str) -> str:
        """Set thermostat HVAC mode and return the mode the API applied."""
        mode = HVAC_MODE_TO_BCC[hvac_mode]
        payload = await self._request(
            "POST",
            "/control/change_mode",
            json={
                "device_id": device_id,
                "mode": mode,
                # Every captured mode change sent distr="0"; the field was
                # never observed with another value, so it is replayed as-is.
                "distr": "0",
                "timestamp": _timestamp_ms(),
            },
        )
        if isinstance(payload, Mapping):
            confirmed_mode = BCC_TO_HVAC_MODE.get(
                _as_string(payload.get("mode")) or ""
            )
            if confirmed_mode is not None:
                return confirmed_mode

        # Some successful API responses may be empty. In that case the
        # accepted request remains the best available state until the next
        # regular poll.
        _LOGGER.debug(
            "Mode response for %s did not include a recognized mode", device_id
        )
        return hvac_mode

    async def async_set_fan(self, device_id: str, enabled: bool) -> None:
        """Set thermostat fan circulation."""
        await self._request(
            "POST",
            "/control/fan",
            json={
                "device_id": device_id,
                "fan": "1" if enabled else "0",
                "timestamp": _timestamp_ms(),
            },
        )

    async def async_refresh_access_token(self) -> EasyAirTokens:
        """Refresh the Cognito access token."""
        if not self._refresh_token:
            raise EasyAirAuthError("No EasyAir refresh token is configured")

        payload = await self._request(
            "POST",
            TOKEN_PATH,
            base_url=self._auth_base_url,
            auth=False,
            token_request=True,
            form={
                "grant_type": "refresh_token",
                "client_id": COGNITO_CLIENT_ID,
                "refresh_token": self._refresh_token,
            },
        )
        tokens = _tokens_from_payload(
            payload, fallback_refresh_token=self._refresh_token
        )
        self._access_token = tokens.access_token
        self._refresh_token = tokens.refresh_token
        if self._token_updater:
            await self._token_updater(tokens)
        return tokens

    async def _async_refresh_access_token_locked(self, stale_token: str) -> None:
        """Refresh the access token, coalescing concurrent refreshes.

        A single ``asyncio.Lock`` serializes refreshes so that overlapping
        401/403 responses cannot rotate the Cognito refresh token more than once
        per cycle and invalidate each other. Requests that were waiting on the
        lock skip the refresh once the token has already been rotated.
        """
        async with self._refresh_lock:
            if self._access_token != stale_token:
                # Another request already refreshed the token; reuse it.
                return
            await self.async_refresh_access_token()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        auth: bool = True,
        base_url: str | None = None,
        form: Mapping[str, Any] | None = None,
        json: Mapping[str, Any] | None = None,
        params: Mapping[str, Any] | None = None,
        retry_auth: bool = True,
        token_request: bool = False,
    ) -> Any:
        """Send a request to EasyAir."""
        url = urljoin(base_url or self._api_base_url, _normalize_path(path).lstrip("/"))
        request_token = self._access_token
        headers = self._headers(auth=auth, form=form is not None)

        try:
            async with self._session.request(
                method,
                url,
                headers=headers,
                data=form,
                json=json,
                params=params,
                timeout=ClientTimeout(total=20),
            ) as response:
                return await self._handle_response(
                    response,
                    method,
                    path,
                    auth=auth,
                    base_url=base_url,
                    form=form,
                    json=json,
                    params=params,
                    retry_auth=retry_auth,
                    token_request=token_request,
                    request_token=request_token,
                )
        except EasyAirError:
            raise
        except asyncio.TimeoutError as err:
            raise EasyAirConnectionError(
                f"EasyAir {_request_label(method, path)} timed out"
            ) from err
        except ClientError as err:
            raise EasyAirConnectionError(
                f"EasyAir {_request_label(method, path)} failed "
                f"({type(err).__name__})"
            ) from None

    async def _handle_response(
        self,
        response: ClientResponse,
        method: str,
        path: str,
        *,
        auth: bool,
        base_url: str | None,
        form: Mapping[str, Any] | None,
        json: Mapping[str, Any] | None,
        params: Mapping[str, Any] | None,
        retry_auth: bool,
        token_request: bool,
        request_token: str,
    ) -> Any:
        """Validate and decode an EasyAir response."""
        if token_request and response.status >= 400:
            raise await _token_endpoint_error(response)
        if response.status in (401, 403):
            if auth and retry_auth and self._refresh_token:
                await self._async_refresh_access_token_locked(request_token)
                return await self._request(
                    method,
                    path,
                    auth=auth,
                    base_url=base_url,
                    form=form,
                    json=json,
                    params=params,
                    retry_auth=False,
                    token_request=token_request,
                )
            raise EasyAirAuthError(
                f"EasyAir {_request_label(method, path)} rejected authentication"
            )
        if response.status >= 400:
            body = await response.text()
            raise EasyAirConnectionError(
                f"EasyAir {_request_label(method, path)} failed with "
                f"HTTP {response.status}: {_safe_response_excerpt(body)}"
            )
        if response.status == 204:
            return None
        content_type = response.headers.get("Content-Type", "")
        if "json" not in content_type:
            body = await response.text()
            raise EasyAirConnectionError(
                f"EasyAir {_request_label(method, path)} returned a non-JSON "
                f"response: {_safe_response_excerpt(body)}"
            )
        return await response.json()

    def _headers(self, *, auth: bool, form: bool) -> dict[str, str]:
        """Build request headers."""
        headers = {
            "Accept": "application/json",
            "Cache-Control": "no-cache, no-store",
            "Language-Tag": self._language_tag,
            "User-Agent": EASYAIR_USER_AGENT,
        }
        headers["Content-Type"] = (
            "application/x-www-form-urlencoded" if form else "application/json"
        )
        if auth:
            headers["Authorization"] = f"Bearer {self._access_token}"
        return headers


async def _token_endpoint_error(response: ClientResponse) -> EasyAirError:
    """Return the error to raise for a failed Cognito token request.

    Cognito reports a dead grant as HTTP 400 with an RFC 6749 ``error`` body
    rather than 401, so mapping on status alone would send an expired refresh
    token down the "connection failed" path and the integration would retry it
    forever instead of asking the user to sign in again.
    """
    body = await response.text()
    error_code = None
    try:
        payload = json_loads(body)
    except ValueError:
        payload = None
    if isinstance(payload, Mapping):
        error_code = (_as_string(payload.get("error")) or "").lower() or None

    safe_error_code = (
        error_code if error_code in OAUTH_AUTH_ERROR_CODES else None
    )
    message = "EasyAir POST /oauth2/token failed with HTTP {}{}: {}".format(
        response.status,
        f" ({safe_error_code})" if safe_error_code else "",
        _safe_response_excerpt(body),
    )

    # Rate limiting and server faults are transient; retrying is correct there.
    if response.status == 429 or response.status >= 500:
        return EasyAirConnectionError(message)
    if error_code is None or error_code in OAUTH_AUTH_ERROR_CODES:
        return EasyAirAuthError(message)
    return EasyAirConnectionError(message)


def _unwrap_status(status: Mapping[str, Any], device_id: str) -> Mapping[str, Any]:
    """Return the usable body of a ``/control/status`` payload.

    ``/device/list`` wraps its result in ``{"data": [...]}``. The status
    contract is inferred from captures rather than documented, so accept the
    same envelope here and log loudly when nothing recognizable comes back
    instead of silently falling through to the stale device-list fields.
    """
    if not _STATUS_FIELDS.isdisjoint(status):
        return status

    inner = status.get("data")
    if isinstance(inner, Mapping) and not _STATUS_FIELDS.isdisjoint(inner):
        _LOGGER.debug("Unwrapped enveloped status payload for %s", device_id)
        return inner

    _LOGGER.debug(
        "Status payload for %s contributed no known fields (keys: %s)",
        device_id,
        sorted(status),
    )
    return status


def account_id_from_token(token: str | None) -> str | None:
    """Return the Cognito ``sub`` claim carried by a JWT access or id token.

    The claim is only used to derive a stable, account-scoped unique id for the
    config entry, so the signature is deliberately not verified — no trust
    decision is made on the basis of this value.
    """
    if not token:
        return None
    parts = token.split(".")
    if len(parts) != 3:
        return None
    segment = parts[1]
    try:
        claims = json_loads(
            base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))
        )
    except ValueError:
        return None
    if not isinstance(claims, Mapping):
        return None
    return _as_string(claims.get("sub"))


def _parse_thermostat(
    raw: Mapping[str, Any],
    *,
    fallback_temperature_unit: UnitOfTemperature | None = None,
) -> EasyAirThermostat:
    """Normalize a BCC thermostat object."""
    device_id = _as_string(raw.get("device_id")) or _as_string(raw.get("gatewayId"))
    if not device_id:
        raise EasyAirError("BCC thermostat payload is missing gatewayId/device_id")

    cool_setpoint, heat_setpoint = _split_temp_pair(raw.get("temp"))
    current_temperature = _first_float(raw.get("room_temp"), raw.get("roomTemp"))
    current_mode = BCC_TO_HVAC_MODE.get(_as_string(raw.get("mode")) or "")
    target_temperature = cool_setpoint
    if current_mode == "heat":
        target_temperature = heat_setpoint
    elif current_mode == "off":
        target_temperature = None

    return EasyAirThermostat(
        id=device_id,
        name=_as_string(raw.get("memo")) or "Bosch EasyAir",
        model=_as_string(raw.get("model")) or _as_string(raw.get("deviceType")),
        serial_number=device_id,
        firmware_version=_as_string(raw.get("firmware")),
        wifi_firmware_version=_as_string(raw.get("wifiFirmware")),
        current_temperature=current_temperature,
        target_temperature=target_temperature,
        target_temperature_low=heat_setpoint,
        target_temperature_high=cool_setpoint,
        # temp_low/temp_high are not mapped to min/max: the same payload sends
        # setpoints in `temp`, so those fields are at least as likely to be the
        # auto-mode deadband as device capability limits. Clamping the HA
        # slider to the current setpoints would be worse than falling back to
        # ClimateEntity's defaults, so leave them unset until the captures
        # confirm otherwise.
        min_temperature=None,
        max_temperature=None,
        humidity=_as_int(raw.get("humidity")),
        temperature_unit=_temperature_unit(raw, fallback_temperature_unit),
        hvac_mode=current_mode,
        hvac_action=_hvac_action(
            raw,
            current_mode,
            current_temperature=current_temperature,
            heat_setpoint=heat_setpoint,
            cool_setpoint=cool_setpoint,
        ),
        available_modes=["off", "cool", "heat", "auto"],
        raw=raw,
        fan_running=_fan_running(raw),
        fan_setting=_fan_setting(raw),
        stage=_as_string(raw.get("stage")),
        power=_as_string(raw.get("power")),
    )


def _tokens_from_payload(
    payload: Any, *, fallback_refresh_token: str | None = None
) -> EasyAirTokens:
    """Return OAuth tokens from a Cognito token response."""
    if not isinstance(payload, Mapping) or "access_token" not in payload:
        raise EasyAirAuthError("EasyAir token response did not return an access token")

    return EasyAirTokens(
        access_token=str(payload["access_token"]),
        refresh_token=_as_string(payload.get("refresh_token")) or fallback_refresh_token,
        expires_in=_as_int(payload.get("expires_in")),
    )


def _split_temp_pair(value: Any) -> tuple[float | None, float | None]:
    """Return BCC cool and heat setpoints from a temp pair.

    Captured BCC110 traffic sends setpoints as ``"<cool>-<heat>"``. Either half
    can be negative on a Celsius unit, so the pair is matched with a regex
    anchored on both numbers rather than split on the first ``-``. Round-trips
    with :func:`_format_temp_pair`.
    """
    text = _as_string(value)
    if text is None:
        return None, None
    if (match := _TEMP_PAIR_RE.match(text)) is None:
        _LOGGER.warning("Unable to parse BCC temp pair %r", text)
        return None, None
    return float(match["cool"]), float(match["heat"])


def _format_temp_pair(cool_setpoint: float, heat_setpoint: float) -> str:
    """Format BCC cool and heat setpoints.

    The EasyAir app writes both values with exactly one decimal place, including
    whole Fahrenheit degrees (for example, ``"75.0-65.0"``). The API validates
    that wire format and rejects integer-looking pairs such as ``"75-65"``.
    """
    return f"{_format_temp(cool_setpoint)}-{_format_temp(heat_setpoint)}"


def _format_temp(setpoint: float) -> str:
    """Format a single BCC setpoint with the app's one decimal place."""
    return f"{setpoint:.1f}"


def _explicit_temperature_unit(
    raw: Mapping[str, Any],
) -> UnitOfTemperature | None:
    """Return a temperature unit only when the payload explicitly supplies one."""
    unit = _as_string(raw.get("temp_unit") or raw.get("tempUnit"))
    if unit is None:
        return None
    normalized = unit.upper()
    if normalized in ("F", "FAHRENHEIT", "°F"):
        return UnitOfTemperature.FAHRENHEIT
    if normalized in ("C", "CELSIUS", "°C"):
        return UnitOfTemperature.CELSIUS
    _LOGGER.debug("Ignoring unrecognized BCC temperature unit %r", unit)
    return None


def _temperature_unit(
    raw: Mapping[str, Any],
    fallback: UnitOfTemperature | None = None,
) -> UnitOfTemperature:
    """Normalize a temperature unit without silently changing known units."""
    if unit := _explicit_temperature_unit(raw):
        return unit
    if fallback is not None:
        return fallback

    # Some BCC payloads omit tempUnit entirely. Values above the Celsius
    # capability ceiling are unambiguously Fahrenheit and are safer evidence
    # than the old unconditional Celsius default.
    cool_setpoint, heat_setpoint = _split_temp_pair(raw.get("temp"))
    temperatures = (
        _first_float(raw.get("room_temp"), raw.get("roomTemp")),
        cool_setpoint,
        heat_setpoint,
    )
    if any(
        temperature is not None and temperature > _CELSIUS_CEILING
        for temperature in temperatures
    ):
        return UnitOfTemperature.FAHRENHEIT
    return UnitOfTemperature.CELSIUS


def _equipment_running(raw: Mapping[str, Any]) -> bool:
    """Return whether ``power``/``stage`` show a heat or cool call in progress."""
    power = _as_string(raw.get("power"))
    stage = _as_string(raw.get("stage"))
    return not (power in (None, "0") and stage in (None, "0"))


def _hvac_action(
    raw: Mapping[str, Any],
    hvac_mode: str | None,
    *,
    current_temperature: float | None = None,
    heat_setpoint: float | None = None,
    cool_setpoint: float | None = None,
) -> str | None:
    """Infer HVAC action from BCC status fields.

    ``fanstatus`` is the blower's *running* status, not the fan setting: live
    logbook data shows it tracking ``stage`` 1/0 through a heat call with the
    fan set to auto. So it only names what is running when nothing else is --
    a blower turning with no heat/cool call is fan circulation. During a call
    it is just a side effect of that call and is ignored here.

    In ``auto`` (the normal HEAT_COOL state for a BCC110) no captured field
    says whether a running call is heating or cooling, so it is inferred from
    the temperatures: a call only starts once the room reaches one setpoint,
    so the room is nearer the setpoint being served than the other one. That
    holds for the whole call unless the deadband is narrower than the
    thermostat's own swing. Returns ``None`` when the room sits exactly
    halfway, when a temperature is missing, or for an unrecognized mode;
    reporting ``idle`` there would contradict the ``power``/``stage`` evidence
    just checked, so an unknown action is reported instead.
    """
    if hvac_mode == "off":
        return "off"
    if not _equipment_running(raw):
        return "fan" if _fan_running(raw) else "idle"
    if hvac_mode == "heat":
        return "heating"
    if hvac_mode == "cool":
        return "cooling"
    if hvac_mode == "auto":
        return _auto_call_direction(current_temperature, heat_setpoint, cool_setpoint)
    return None


def _auto_call_direction(
    current_temperature: float | None,
    heat_setpoint: float | None,
    cool_setpoint: float | None,
) -> str | None:
    """Return ``heating``/``cooling`` for a running auto-mode call, or ``None``.

    See :func:`_hvac_action` for why the nearer setpoint is the one in use.
    """
    if None in (current_temperature, heat_setpoint, cool_setpoint):
        return None
    to_heat = abs(current_temperature - heat_setpoint)
    to_cool = abs(current_temperature - cool_setpoint)
    if to_heat < to_cool:
        return "heating"
    if to_cool < to_heat:
        return "cooling"
    return None


def _fan_running(raw: Mapping[str, Any]) -> bool | None:
    """Return whether the blower is currently running, from ``fanstatus``.

    ``None`` means the payload did not include the field.
    """
    fan_status = _as_string(raw.get("fanstatus"))
    if fan_status == "1":
        return True
    if fan_status == "0":
        return False
    return None


def _fan_setting(raw: Mapping[str, Any]) -> bool | None:
    """Infer the fan setting (``True`` = on/continuous, ``False`` = auto).

    The status payload has no field for the setting that ``/control/fan``
    writes; it only reports ``fanstatus``, whether the blower is running. Two
    situations still pin the setting down:

    - blower stopped: the setting must be auto (on would keep it running);
    - blower running with no heat/cool call: the setting must be on (auto
      would have stopped it).

    A blower running *during* a call is consistent with either setting, so
    ``None`` is returned and the caller keeps whatever it last knew. The fan
    switch relies on this so it can track changes made from the app or the
    thermostat itself, not only its own writes.
    """
    running = _fan_running(raw)
    if running is False:
        return False
    if running is True and not _equipment_running(raw):
        return True
    return None


def _as_string(value: Any) -> str | None:
    """Return a stripped string value."""
    if value is None:
        return None
    return str(value).strip() or None


def _as_float(value: Any) -> float | None:
    """Return a numeric value when possible."""
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _first_float(*values: Any) -> float | None:
    """Return the first value that can be parsed as a float."""
    for value in values:
        parsed = _as_float(value)
        if parsed is not None:
            return parsed
    return None


def _as_int(value: Any) -> int | None:
    """Return an integer value when possible."""
    if value in (None, ""):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _normalize_path(path: str) -> str:
    """Return an absolute API path."""
    return path if path.startswith("/") else f"/{path}"


def _request_label(method: str, path: str) -> str:
    """Return a safe request label without query parameters or credentials."""
    return f"{method.upper()} {_normalize_path(urlsplit(path).path)}"


def _safe_response_excerpt(body: str, limit: int = 500) -> str:
    """Return a bounded response body with sensitive JSON fields redacted."""
    try:
        payload = json_loads(body)
    except ValueError:
        excerpt = _redact_sensitive_text(body)
    else:
        excerpt = json_dumps(
            _redact_response_value(payload),
            ensure_ascii=True,
            separators=(",", ":"),
        )
    return excerpt[:limit]


def _redact_response_value(value: Any) -> Any:
    """Recursively redact values belonging to sensitive response keys."""
    if isinstance(value, Mapping):
        redacted: dict[str, Any] = {}
        for key, item in value.items():
            key_text = str(key)
            normalized_key = re.sub(r"[^a-z0-9]", "", key_text.lower())
            redacted[key_text] = (
                REDACTED
                if normalized_key in SENSITIVE_RESPONSE_KEYS
                else _redact_response_value(item)
            )
        return redacted
    if isinstance(value, list):
        return [_redact_response_value(item) for item in value]
    if isinstance(value, str):
        return _redact_sensitive_text(value)
    return value


def _redact_sensitive_text(value: str) -> str:
    """Redact recognizable credentials and identifiers in free-form text."""
    value = _BEARER_TOKEN_RE.sub(f"Bearer {REDACTED}", value)
    value = _JWT_RE.sub(REDACTED, value)
    value = _EMAIL_RE.sub(REDACTED, value)
    value = _DEVICE_IDENTIFIER_RE.sub(REDACTED, value)
    return _SENSITIVE_TEXT_VALUE_RE.sub(
        lambda match: f"{match[1]}{match[2]}{REDACTED}",
        value,
    )


def _timestamp_ms() -> str:
    """Return a millisecond timestamp string like the EasyAir app sends."""
    return str(int(time.time() * 1000))
