from __future__ import annotations

import asyncio
import json
import logging
import re
from urllib.parse import urlsplit
from typing import Any, Dict, List, Optional
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_entry_oauth2_flow
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    DEVICES_URL,
    DEVICE_PRESENCE_URL,
    DEVICE_SETTINGS_URL,
    DEVICE_SETTING_DETAIL_URL,
)

_LOGGER = logging.getLogger(__name__)


class SmartHQError(Exception):
    """API error wrapper. Messages never include credentials or response bodies."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


_SECRET_PARAM_RE = re.compile(r"((?:access_|refresh_|id_)?token|code|secret|password)=[^&\s\"']+", re.IGNORECASE)
_BEARER_RE = re.compile(r"(Bearer\s+)\S+", re.IGNORECASE)


def redact(text: Any) -> str:
    """Strip tokens and other credentials from text before logging it."""
    text = _SECRET_PARAM_RE.sub(r"\1=REDACTED", str(text))
    return _BEARER_RE.sub(r"\1REDACTED", text)


def safe_url(url: str) -> str:
    """scheme://host/path without the query string (which can carry tokens)."""
    try:
        parts = urlsplit(str(url))
    except ValueError:
        return "<url>"
    return f"{parts.scheme}://{parts.hostname or ''}{parts.path}"


def safe_host(url: str) -> str:
    try:
        return urlsplit(str(url)).hostname or "<unknown host>"
    except ValueError:
        return "<unknown host>"


def describe_error(err: BaseException) -> str:
    """Error type plus HTTP status when known; never the message text.

    aiohttp exceptions embed the request URL, and the SmartHQ WebSocket URL
    carries the access token in its query string.
    """
    status = getattr(err, "status", None)
    return f"{type(err).__name__} (HTTP {status})" if status else type(err).__name__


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
    """Thin wrapper around SmartHQ Digital Twin (Client) API."""

    def __init__(self, hass: HomeAssistant, entry) -> None:
        self.hass = hass
        self.entry = entry
        self._oauth: config_entry_oauth2_flow.OAuth2Session | None = None
        self._base_url = "https://client.mysmarthq.com"  # Add BASE URL

    async def async_get_websocket_endpoint(self) -> str:
        """Return a per-user WebSocket URL (contains access_token)."""
        url = "https://client.mysmarthq.com/v2/websocket"
        data = await self._request_json("GET", url)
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
        await oauth.async_ensure_token_valid()

        headers = kwargs.pop("headers", {})
        headers["Authorization"] = f"Bearer {oauth.token['access_token']}"
        headers.setdefault("Accept", "application/json")

        resp = await session.request(method, url, headers=headers, **kwargs)
        text = await resp.text()
        # Never log bodies: the websocket endpoint response contains the
        # access token, and query strings can too.
        _LOGGER.debug("SmartHQ HTTP %s %s -> %s (%d bytes)", method, safe_url(url), resp.status, len(text))

        if not _is_2xx(resp.status):
            raise SmartHQError(f"{method} {safe_url(url)} -> HTTP {resp.status}", status=resp.status)

        try:
            return json.loads(text)
        except Exception:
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
        """Send a command via REST API POST /v2/command.
        
        Args:
            device_id: Device ID
            service_type: e.g., 'cloud.smarthq.service.toggle'
            domain_type: e.g., 'cloud.smarthq.domain.cooking'
            service_device_type: e.g., 'cloud.smarthq.device.smoker'
            command: Command dict with commandType and parameters
        
        Returns:
            Response dict from the server
        """
        url = f"{self._base_url}/v2/command"
        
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
        _LOGGER.debug("[REST_CMD] Full payload: %s", json.dumps(payload, indent=2))
        
        try:
            result = await self._request_json("POST", url, json=payload)
            _LOGGER.debug("[REST_CMD] ✓ Command successful: %s", result)
            return result
        except SmartHQError as e:
            _LOGGER.error("[REST_CMD] ✗ Command failed: %s", e)
            raise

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
            if " 403:" in str(e) or "403" in str(e):
                _LOGGER.warning("Settings 403 for %s; skip", device_id)
                return []
            raise

        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            return data.get("items") or data.get("settings") or data.get("data") or []
        return []
        
    async def async_get_setting_detail(self, device_id: str, rule_id: str) -> dict:
        """GET /v2/device/{deviceId}/setting/{ruleId} and return raw dict."""
        url = DEVICE_SETTING_DETAIL_URL.format(device_id=device_id, rule_id=rule_id)
        try:
            data = await self._request_json("GET", url)
        except SmartHQError as e:
            _LOGGER.warning("get_setting_detail failed for %s/%s: %s", device_id, rule_id, e)
            return {}
        return data if isinstance(data, dict) else {}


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
        try:
            details = await _gather_limited(coros, limit=4)
        except Exception as err:
            _LOGGER.warning("Detail fetch failed for %s: %s", device_id, err)
            return []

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


    async def async_set_setting(self, device_id: str, rule_id: str, enabled: bool) -> bool:
        """
        Toggle a boolean rule/setting. To absorb schema differences per tenant
        try various variations sequentially and consider first 2xx response as success.
        """
        _LOGGER.debug("[API] Setting %s/%s to %s", device_id[:8], rule_id, enabled)
        
        def _body(variant: str) -> Dict[str, Any]:
            base = {"kind": "device#setting"}
            if variant == "current":
                base["current"] = enabled
            elif variant in ("ruleEnabled", "enabled", "value"):
                base[variant] = enabled
            elif variant == "payload_with_ruleId_ruleEnabled":
                base.update({"ruleId": rule_id, "ruleEnabled": enabled})
            elif variant == "payload_with_ruleId_enabled":
                base.update({"ruleId": rule_id, "enabled": enabled})
            elif variant == "payload_with_ruleId_value":
                base.update({"ruleId": rule_id, "value": enabled})
            return base

        attempts: list[tuple[str, str, str]] = [
            ("PUT",   "/v2/device/{did}/setting/{rid}", "current"),
            ("PATCH", "/v2/device/{did}/setting/{rid}", "current"),
            ("PUT",   "/v2/device/{did}/setting/{rid}", "ruleEnabled"),
            ("PATCH", "/v2/device/{did}/setting/{rid}", "ruleEnabled"),
            ("POST",  "/v2/device/{did}/setting/{rid}", "ruleEnabled"),
            ("PATCH", "/v2/device/{did}/setting/{rid}", "enabled"),
            ("PATCH", "/v2/device/{did}/setting/{rid}", "value"),
            ("POST",  "/v2/device/{did}/setting", "payload_with_ruleId_ruleEnabled"),
            ("POST",  "/v2/device/{did}/setting", "payload_with_ruleId_enabled"),
            ("POST",  "/v2/device/{did}/setting", "payload_with_ruleId_value"),
        ]

        last_err: Exception | None = None
        for method, url_fmt, variant in attempts:
            url = "https://client.mysmarthq.com" + url_fmt.format(did=device_id, rid=rule_id)
            body = _body(variant)
            _LOGGER.debug("[API] Trying %s %s with body: %s", method, url, body)
            try:
                resp = await self._request_json(method, url, json=body)
                _LOGGER.debug(
                    "[API] ✓ Setting succeeded: %s %s (variant=%s) -> %s",
                    method, url_fmt, variant, str(resp)[:200],
                )
                return True
            except SmartHQError as e:
                last_err = e
                err_msg = str(e)
                # 405 is method issue so try next, 400 is schema issue so try next variant
                if "405" in err_msg or "Method Not Allowed" in err_msg:
                    _LOGGER.debug("[API] Method not allowed, trying next: %s", err_msg)
                elif "400" in err_msg:
                    _LOGGER.debug("[API] Bad request (schema issue), trying next variant: %s", err_msg)
                else:
                    # 403, 404, 500 may be fatal but try next variant
                    _LOGGER.warning("[API] Unexpected error: %s", err_msg)
            except Exception as e:
                last_err = e
                _LOGGER.debug("[API] Network/parse error: %s", e)

        if last_err:
            _LOGGER.error(
                "[API] ✗ All setting attempts failed for %s/%s=%s: %s",
                device_id, rule_id, enabled, last_err,
            )
        return False
    
    
    # Single device snapshot: contains services array and each service.state
    async def async_get_device_item(self, device_id: str) -> dict:
        url = f"{DEVICES_URL}/{device_id}"
        data = await self._request_json("GET", url)
        return data if isinstance(data, dict) else {}


