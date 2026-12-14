"""SmartHQ cloud REST client used by the Sourdough Sidekick integration."""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Dict, List, Optional

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_entry_oauth2_flow
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .errors import SmartHQAuthError, SmartHQError, describe_error, safe_url
from .const import (
    API_BASE,
    DEVICES_URL,
    DEVICE_PRESENCE_URL,
    DEVICE_SETTINGS_URL,
    DEVICE_SETTING_DETAIL_URL,
)

_LOGGER = logging.getLogger(__name__)

# (HTTP method, body field) combinations tried for a setting update.
_SETTING_ATTEMPTS: tuple[tuple[str, str], ...] = (
    ("PUT", "current"),
    ("PATCH", "current"),
    ("PUT", "ruleEnabled"),
    ("PATCH", "ruleEnabled"),
    ("PATCH", "enabled"),
    ("PATCH", "value"),
)


REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30)


def _is_2xx(status: int) -> bool:
    return 200 <= status < 300


async def _gather_limited(coros, limit: int = 4):
    """Gather with concurrency limit."""
    sem = asyncio.Semaphore(limit)

    async def _run(coro):
        async with sem:
            return await coro

    return await asyncio.gather(*[_run(c) for c in coros])


class SmartHQApi:
    """Thin wrapper around the SmartHQ Digital Twin (Client) API."""

    def __init__(self, hass: HomeAssistant, entry) -> None:
        self.hass = hass
        self.entry = entry
        self._oauth: config_entry_oauth2_flow.OAuth2Session | None = None
        # Which body field the settings endpoint accepted (see async_set_setting).
        self._setting_attempt: tuple[str, str] | None = None

    async def async_get_websocket_endpoint(self) -> str:
        """Return a per-user WebSocket URL (contains access_token)."""
        data = await self._request_json("GET", f"{API_BASE}/v2/websocket")
        ep = (data or {}).get("endpoint") if isinstance(data, dict) else None
        if not ep or not isinstance(ep, str):
            raise SmartHQError("Invalid websocket endpoint response")
        return ep

    # ---------- OAuth session ----------
    async def _oauth_session(self) -> config_entry_oauth2_flow.OAuth2Session:
        if self._oauth:
            return self._oauth
        impl = await config_entry_oauth2_flow.async_get_config_entry_implementation(
            self.hass, self.entry
        )
        self._oauth = config_entry_oauth2_flow.OAuth2Session(
            self.hass, self.entry, impl
        )
        return self._oauth

    # ---------- HTTP helper ----------
    async def _request_json(self, method: str, url: str, **kwargs) -> Any:
        session = async_get_clientsession(self.hass)
        oauth = await self._oauth_session()
        try:
            await oauth.async_ensure_token_valid()
        except aiohttp.ClientResponseError as err:
            # The token endpoint refused the refresh token (revoked/expired).
            if 400 <= err.status < 500:
                raise SmartHQAuthError("SmartHQ token refresh was rejected", status=err.status) from err
            raise SmartHQError(f"SmartHQ token refresh failed: HTTP {err.status}", status=err.status) from err
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise SmartHQError(f"SmartHQ token refresh failed: {describe_error(err)}") from err

        headers = kwargs.pop("headers", {})
        headers["Authorization"] = f"Bearer {oauth.token['access_token']}"
        headers.setdefault("Accept", "application/json")

        try:
            async with session.request(
                method, url, headers=headers, timeout=REQUEST_TIMEOUT, **kwargs
            ) as resp:
                status = resp.status
                text = await resp.text()
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise SmartHQError(f"{method} {safe_url(url)} failed: {describe_error(err)}") from err
        # Never log bodies: the websocket endpoint response contains the
        # access token, and query strings can too.
        _LOGGER.debug("SmartHQ HTTP %s %s -> %s (%d bytes)", method, safe_url(url), status, len(text))

        if not _is_2xx(status):
            raise SmartHQError(f"{method} {safe_url(url)} -> HTTP {status}", status=status)
        if not text:
            return {}
        try:
            return json.loads(text)
        except ValueError:
            return text

    # ---------- Command API (REST) ----------
    async def async_send_command(
        self,
        device_id: str,
        service_type: str,
        domain_type: str,
        service_device_type: str,
        command: Dict[str, Any],
    ) -> Dict[str, Any]:
        """POST /v2/command for one service, e.g. serviceType
        cloud.smarthq.service.mode with domainType cloud.smarthq.domain.brightness.
        Returns the server's response."""
        url = f"{API_BASE}/v2/command"
        
        payload = {
            "kind": "service#command",
            "deviceId": device_id,
            "serviceType": service_type,
            "domainType": domain_type,
            "serviceDeviceType": service_device_type,
            "command": command,
        }
        
        _LOGGER.debug(
            "[REST_CMD] POST /v2/command: device=%s, serviceType=%s, command=%s",
            device_id[:8],
            service_type,
            command.get("commandType", "unknown"),
        )
        result = await self._request_json("POST", url, json=payload)
        _LOGGER.debug("[REST_CMD] Command accepted: %s", command.get("commandType", "unknown"))
        return result

    # ---------- List devices ----------
    async def async_list_devices(self) -> List[Dict[str, Any]]:
        data = await self._request_json("GET", DEVICES_URL)
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            for key in ("items", "devices", "data", "result"):
                if isinstance(data.get(key), list):
                    return data[key]
        return []

    # ---------- Presence ----------
    async def async_get_presence(self, device_id: str) -> Dict[str, Any]:
        url = DEVICE_PRESENCE_URL.format(device_id=device_id)
        data = await self._request_json("GET", url)
        return data if isinstance(data, dict) else {"raw": data}

    # ---------- Settings (summary) ----------
    async def async_get_settings(self, device_id: str) -> List[Dict[str, Any]]:
        url = DEVICE_SETTINGS_URL.format(device_id=device_id)
        try:
            data = await self._request_json("GET", url)
        except SmartHQError as e:
            if e.status == 403:
                _LOGGER.debug("Settings not permitted for %s; skipping", device_id[:8])
                return []
            raise

        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            return data.get("items") or data.get("settings") or data.get("data") or []
        return []
        
    # ---------- Settings (detail + normalize) ----------
    async def get_device_settings(self, device_id: str) -> List[Dict[str, Any]]:
        summary = await self.async_get_settings(device_id)
        rule_ids: List[str] = []
        for it in summary:
            if isinstance(it, dict):
                rid = it.get("ruleId") or it.get("id") or it.get("ruleID")
                if rid:
                    rule_ids.append(str(rid))

        if not rule_ids:
            _LOGGER.debug("No rule ids for %s", device_id)
            return []

        coros = [
            self._request_json(
                "GET",
                DEVICE_SETTING_DETAIL_URL.format(device_id=device_id, rule_id=rid),
            )
            for rid in rule_ids
        ]
        # A failure raises: returning [] here would make every switch vanish.
        details = await _gather_limited(coros, limit=4)

        normalized: List[Dict[str, Any]] = []
        for rid, d in zip(rule_ids, details):
            n = self._normalize_setting_detail(d)
            if not n or not n.get("type"):
                _LOGGER.debug("DETAIL RAW (missing type) %s: %s", rid, str(d)[:500])
            if n:
                normalized.append(n)
        return normalized

    @staticmethod
    def _normalize_setting_detail(d: Any) -> Optional[Dict[str, Any]]:
        # May receive a list
        if isinstance(d, list) and d and isinstance(d[0], dict):
            d = d[0]
        if not isinstance(d, dict):
            return None

        for k in ("data", "item", "result", "payload"):
            if isinstance(d.get(k), dict):
                d = d[k]
        for k in ("rule", "setting"):
            if isinstance(d.get(k), dict):
                d = d[k]

        rid = (
            d.get("ruleId") or d.get("id") or d.get("ruleID")
            or d.get("settingId") or d.get("settingID")
        )
        if not rid:
            return None

        typ = (
            d.get("type") or d.get("valueType") or d.get("dataType")
            or d.get("settingType")
        )

        current_candidates = [
            d.get("current"), d.get("value"), d.get("currentValue"),
            (d.get("state") or {}).get("value"),
            (d.get("status") or {}).get("value"),
            (d.get("selection") or {}).get("value"),
            (d.get("properties") or {}).get("current"),
            (d.get("properties") or {}).get("value"),
            d.get("ruleEnabled"), d.get("enabled"),
        ]
        value = next((v for v in current_candidates if v is not None), None)

        opts = (
            d.get("options") or d.get("values") or d.get("allowedValues")
            or d.get("enum") or d.get("choices") or d.get("possibleValues")
            or (d.get("selection") or {}).get("options")
        )
        min_v = (
            d.get("min") or d.get("minimum") or d.get("minValue")
            or (d.get("range") or {}).get("min")
            or (d.get("allowedRange") or {}).get("min")
        )
        max_v = (
            d.get("max") or d.get("maximum") or d.get("maxValue")
            or (d.get("range") or {}).get("max")
            or (d.get("allowedRange") or {}).get("max")
        )
        step_v = (
            d.get("step") or d.get("increment") or d.get("stepSize") or d.get("stepValue")
            or (d.get("range") or {}).get("step")
            or (d.get("allowedRange") or {}).get("step")
        )

        if (str(d.get("kind")).lower() == "device#setting"
            and value is None
            and not isinstance(opts, list)
            and min_v is None and max_v is None):
            return None

        if not typ:
            if ("ruleEnabled" in d) or ("enabled" in d) or isinstance(value, bool):
                typ = "BOOLEAN"
            elif isinstance(opts, list):
                typ = "ENUM"
            elif isinstance(value, (int, float)) or (min_v is not None or max_v is not None):
                typ = "RANGE" if (min_v is not None or max_v is not None) else "NUMBER"
            elif isinstance(value, str):
                typ = "STRING"

        if typ and str(typ).upper() in {"RANGE", "NUMBER"}:
            def _num(x):
                try:
                    return float(x) if x is not None else None
                except Exception:
                    return None
            min_v, max_v, step_v = _num(min_v), _num(max_v), _num(step_v)
            try:
                if value is not None and not isinstance(value, (int, float)):
                    value = float(value)
            except Exception:
                pass

        norm: Dict[str, Any] = {
            "id": str(rid),
            "type": (str(typ).upper() if typ else None),
            "current": value,
        }
        if isinstance(opts, list) and opts:
            norm["options"] = opts
        if min_v is not None:
            norm["min"] = min_v
        if max_v is not None:
            norm["max"] = max_v
        if step_v is not None:
            norm["step"] = step_v

        title = d.get("title") or d.get("name") or d.get("label")
        if title:
            norm["title"] = title
        desc = d.get("description")
        if desc:
            norm["description"] = desc

        return norm


    async def async_set_setting(self, device_id: str, rule_id: str, enabled: bool) -> None:
        """Turn a boolean SmartHQ setting (notification rule) on or off.

        SmartHQ does not document the update body, so the method and field
        are tried in turn on the setting's own URL only; the first accepted
        combination is reused. Only "wrong method" (405) and "wrong body"
        (400) move on to the next attempt; any other error is final.
        Raises SmartHQError when the setting could not be changed.
        """
        url = DEVICE_SETTING_DETAIL_URL.format(device_id=device_id, rule_id=rule_id)
        attempts = list(_SETTING_ATTEMPTS)
        if self._setting_attempt in attempts:
            attempts.remove(self._setting_attempt)
            attempts.insert(0, self._setting_attempt)

        last_err: SmartHQError | None = None
        for method, field in attempts:
            try:
                await self._request_json(method, url, json={"kind": "device#setting", field: enabled})
            except SmartHQError as err:
                if err.status not in (400, 405):
                    raise
                last_err = err
                _LOGGER.debug("[API] Setting update %s/%s not accepted (HTTP %s)", method, field, err.status)
                continue
            self._setting_attempt = (method, field)
            _LOGGER.debug("[API] Setting %s set to %s via %s/%s", rule_id, enabled, method, field)
            return
        raise last_err or SmartHQError("SmartHQ did not accept the setting change")


    async def async_get_device_item(self, device_id: str) -> dict:
        url = f"{DEVICES_URL}/{device_id}"
        data = await self._request_json("GET", url)
        return data if isinstance(data, dict) else {}


