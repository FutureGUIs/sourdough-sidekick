from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from typing import Any, Dict, Iterable, List, Optional, Tuple

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util

from .api import SmartHQApi, describe_error, safe_host
from .dispatcher import SIGNAL_DEVICE_UPDATED
from .sidekick import STATE_TIME_KEY

_LOGGER = logging.getLogger(__name__)

PING_IDLE_SECONDS = 60
_CONNECTION_ISSUE = "websocket_unavailable"
RESUBSCRIBE_SECONDS = 300


def _iter_service_items(container: Any) -> Iterable[Dict[str, Any]]:
    """Safely extract service items from services payload."""
    if isinstance(container, list):
        yield from (x for x in container if isinstance(x, dict))
        return
    if isinstance(container, dict):
        for key in ("update", "updates", "changed", "delta", "items", "services", "add"):
            val = container.get(key)
            if isinstance(val, list):
                yield from (x for x in val if isinstance(x, dict))


def _extract_service_tuple(item: Dict[str, Any]) -> Tuple[str, str, str, Dict[str, Any]] | None:
    """Extract (sid, stype, dom, state) from item."""
    sid = str(item.get("serviceId") or "")
    if not sid:
        return None
    stype = str(item.get("serviceType") or "")
    dom = str(item.get("domainType") or "")
    state = item.get("state") or {}
    state = state if isinstance(state, dict) else {}
    return sid, stype, dom, state


class SmartHQWebsocket:
    """SmartHQ WebSocket client."""

    def __init__(self, hass: HomeAssistant, *, api: SmartHQApi, device_ids: List[str], store: Dict[str, Any]) -> None:
        self.hass = hass
        self._api = api
        # Keep the caller's dict even when empty so both sides share one store.
        self._store = store if store is not None else {}
        incoming = set(device_ids or [])
        known_in_store = {k for k, v in (self._store or {}).items() if isinstance(v, dict)}
        self._device_ids = set(incoming or known_in_store)
        self._session: Optional[aiohttp.ClientSession] = None
        self._task: Optional[asyncio.Task] = None
        self._ws: Optional[aiohttp.ClientWebSocketResponse] = None
        self._stopped = asyncio.Event()

    async def start(self) -> None:
        """Start the WebSocket connection on Home Assistant's shared HTTP session."""
        self._session = async_get_clientsession(self.hass)
        self._task = self.hass.async_create_background_task(
            self._runner(), "sourdough_sidekick_websocket"
        )

    async def stop(self) -> None:
        """Stop the WebSocket connection."""
        self._stopped.set()
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        if self._ws:
            with contextlib.suppress(Exception):
                await self._ws.close()
        # The shared session belongs to Home Assistant; never close it here.
        self._session = None

    async def _runner(self) -> None:
        """Main WebSocket connection loop with reconnection logic."""
        backoff = 1
        consecutive_failures = 0
        max_retries = 3
        notified_failure = False
        
        while not self._stopped.is_set():
            try:
                endpoint = await self._api.async_get_websocket_endpoint()
                # The endpoint URL carries the access token: log the host only.
                _LOGGER.debug("Connecting SmartHQ WS -> %s", safe_host(endpoint))

                async with self._session.ws_connect(endpoint, heartbeat=PING_IDLE_SECONDS) as ws:
                    self._ws = ws
                    _LOGGER.debug("SmartHQ WS connected")
                    if notified_failure:
                        ir.async_delete_issue(self.hass, "sourdough_sidekick", _CONNECTION_ISSUE)
                    backoff = 1
                    consecutive_failures = 0  # Reset on successful connection
                    notified_failure = False

                    await self._subscribe_all(ws)

                    loop = asyncio.get_event_loop()
                    last_activity = loop.time()
                    last_subscribe = last_activity

                    async for msg in ws:
                        now = loop.time()
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            last_activity = now
                            try:
                                payload = json.loads(msg.data)

                                _LOGGER.debug("[WS_RECV_RAW] %s", json.dumps(payload, indent=2))
                                await self._on_message(payload)
                            except Exception as e:
                                _LOGGER.debug("WS message handling error: %s", describe_error(e))
                        elif msg.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED):
                            raise aiohttp.ClientError(str(msg))

                        if now - last_activity > PING_IDLE_SECONDS:
                            with contextlib.suppress(Exception):
                                await ws.send_json({"kind": "websocket#ping", "action": "ping"})
                            last_activity = now

                        if now - last_subscribe > RESUBSCRIBE_SECONDS:
                            with contextlib.suppress(Exception):
                                await self._subscribe_all(ws)
                            last_subscribe = now

            except asyncio.CancelledError:
                break
            except Exception as e:
                consecutive_failures += 1

                if consecutive_failures >= max_retries and not notified_failure:
                    _LOGGER.error(
                        "SmartHQ WS: %d consecutive failures. Will keep retrying in the "
                        "background. Last error: %s",
                        consecutive_failures, describe_error(e)
                    )
                    # A repair issue (once per outage), removed on reconnect.
                    ir.async_create_issue(
                        self.hass,
                        "sourdough_sidekick",
                        _CONNECTION_ISSUE,
                        is_fixable=False,
                        severity=ir.IssueSeverity.WARNING,
                        translation_key=_CONNECTION_ISSUE,
                        translation_placeholders={
                            "failures": str(consecutive_failures),
                            "error": describe_error(e),
                        },
                    )
                    notified_failure = True

                _LOGGER.warning(
                    "WS error (attempt %d): %s; reconnect in %s sec",
                    consecutive_failures, describe_error(e), backoff
                )
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)
            finally:
                self._ws = None

    async def _subscribe_all(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        """Subscribe to pubsub for account and all devices (strictly follow documentation)."""
        # Global subscription (page 2 Account Pubsub structure in docs)
        global_sub = {
            "kind": "websocket#pubsub",
            "action": "pubsub",
            "pubsub": True,
            "services": True,
            "presence": False,
            "alerts": True
        }
        _LOGGER.debug("[SUBSCRIBE] Sending global subscription (FIXED): %s", json.dumps(global_sub, indent=2))
        await ws.send_json(global_sub)
        await asyncio.sleep(0.5)  # Wait for server response (increased)
        
        # Device-specific subscription (page 2 Device Pubsub structure in docs)
        for idx, did in enumerate(self._device_ids, 1):
            device_sub = {
                "kind": "websocket#pubsub",
                "action": "pubsub",
                "deviceId": did,
                "services": True,
                "presence": False,
                "alerts": True
            }
            _LOGGER.debug(
                "[SUBSCRIBE] Sending device subscription %d/%d (FIXED): deviceId=%s",
                idx,
                len(self._device_ids),
                did[:8]
            )
            _LOGGER.debug("[SUBSCRIBE] Device sub payload: %s", json.dumps(device_sub, indent=2))
            await ws.send_json(device_sub)
            await asyncio.sleep(0.5)  # Wait for server response (increased)
        
        _LOGGER.debug("[SUBSCRIBE] ✓ All subscriptions sent (%d devices), waiting for ACKs...", len(self._device_ids))

    
    def _check_device_ready_for_commands(self, device_id: str, service_type: str = "") -> Tuple[bool, str]:
        """The Sidekick accepts setting changes whenever it is online."""
        presence = (self._store.get(device_id, {}).get("presence") or {}).get("presence", "UNKNOWN")
        if presence != "ONLINE":
            return False, f"Device is {presence}"
        return True, ""

    async def async_send_service_command(
        self,
        device_id: str,
        service: dict,
        command_type: str,
        command_params: dict | None = None,
    ) -> None:
        """Send a generic service command via the REST API.

        Args:
            device_id:      The target appliance's device ID.
            service:        The full service object from coordinator data
                            (must contain serviceType, domainType, serviceDeviceType).
            command_type:   The commandType string (e.g. "cloud.smarthq.command.toggle.set").
            command_params: Additional command parameters merged into the command body.
        """
        service_type = service.get("serviceType", "")
        domain_type = service.get("domainType", "")
        service_device_type = service.get("serviceDeviceType", "")

        if not service_type:
            raise ValueError("service must contain a non-empty 'serviceType'")
        if not service_device_type:
            raise ValueError("service must contain a non-empty 'serviceDeviceType'")

        _LOGGER.debug(
            "[SERVICE_CMD] device=%s serviceType=%s domain=%s commandType=%s params=%s",
            device_id[:8],
            service_type,
            domain_type,
            command_type,
            command_params,
        )

        command: dict = {"commandType": command_type, **(command_params or {})}

        try:
            await self._api.async_send_command(
                device_id=device_id,
                service_type=service_type,
                domain_type=domain_type,
                service_device_type=service_device_type,
                command=command,
            )
            _LOGGER.debug("[SERVICE_CMD] ✓ Command sent successfully")
        except Exception as err:
            _LOGGER.error("[SERVICE_CMD] ✗ Failed: %s", err, exc_info=True)
            raise


    async def async_set_mode(self, device_id: str, service_id: str, mode_token: str) -> None:
        """Send mode change command via REST API."""
        _LOGGER.debug("[MODE_CMD] device=%s service=%s -> mode=%s", device_id[:8], service_id[:8], mode_token)
        
        # Get service metadata first to determine type
        service_meta = self._get_service_metadata(device_id, service_id)
        service_type = service_meta.get("serviceType", "cloud.smarthq.service.mode")
        domain_type = service_meta.get("domainType", "")
        service_device_type = service_meta.get("serviceDeviceType", "")
        
        # Check device state with service type context
        is_ready, reason = self._check_device_ready_for_commands(device_id, service_type)
        if not is_ready:
            _LOGGER.error("[MODE_CMD] Device not ready: %s - aborting command", reason)
            raise RuntimeError(f"Device not ready: {reason}")
        
        presence_info = self._store.get(device_id, {}).get("presence", {})
        
        # Validate metadata - critical fields must not be empty
        if not service_type:
            _LOGGER.error("[MODE_CMD] CRITICAL: serviceType is empty! metadata: serviceType=%s, serviceDeviceType=%s, domainType=%s", service_type, service_device_type, domain_type)
            raise ValueError("serviceType cannot be empty")
        if not service_device_type:
            _LOGGER.error("[MODE_CMD] CRITICAL: serviceDeviceType is empty! metadata: serviceType=%s, serviceDeviceType=%s, domainType=%s", service_type, service_device_type, domain_type)
            raise ValueError("serviceDeviceType cannot be empty")
        
        _LOGGER.debug(
            "[MODE_CMD_STATE] Sending command with device state:\n"
            "  ServiceType: %s\n"
            "  ServiceDeviceType: %s\n"
            "  DomainType: %s\n"
            "  Presence: %s",
            service_type,
            service_device_type,
            domain_type,
            presence_info.get("presence", "UNKNOWN"),
        )
        
        # Build command dict
        command = {
            "commandType": "cloud.smarthq.command.mode.set",
            "mode": mode_token
        }
        
        try:
            # Send via REST API
            await self._api.async_send_command(
                device_id=device_id,
                service_type=service_type,
                domain_type=domain_type,
                service_device_type=service_device_type,
                command=command,
            )
            
            # Optimistic update
            snap = self._store.get(device_id, {}).get("snapshot", {})
            services = snap.get("services", {})
            if service_id in services:
                services[service_id]["mode"] = mode_token
                # Update on state based on mode
                mode_str = str(mode_token).lower()
                services[service_id]["on"] = mode_str.endswith(".on") or "on" in mode_str
                _LOGGER.debug(
                    "[MODE_CMD] Optimistic update: service %s mode=%s",
                    service_id[:8],
                    mode_token,
                )
            
            _LOGGER.debug("[MODE_CMD] ✓ Command sent successfully")
            
        except Exception as e:
            _LOGGER.error("[MODE_CMD] ✗ Failed: %s", e, exc_info=True)
            raise


    def _get_service_metadata(self, device_id: str, service_id: str) -> Dict[str, Any]:
        """Extract service metadata from store for command construction."""
        dev_data = self._store.get(device_id, {})
        snap = dev_data.get("snapshot", {})
        info = dev_data.get("info", {})
        
        # 1. First, search directly in services array of raw data (most accurate)
        raw_item = snap.get("raw", {})
        if isinstance(raw_item, dict):
            # raw_item itself could be a service update
            if raw_item.get("serviceId") == service_id:
                result = {
                    "serviceType": raw_item.get("serviceType", ""),
                    "domainType": raw_item.get("domainType", ""),
                    "serviceDeviceType": raw_item.get("serviceDeviceType", info.get("deviceType", "")),
                }
                _LOGGER.debug(
                    "[METADATA] Found via raw_item direct match (case 1): %s",
                    json.dumps(result, indent=2)
                )
                return result
            
            # Search services array
            if "services" in raw_item:
                for svc in raw_item.get("services", []):
                    if svc.get("serviceId") == service_id:
                        result = {
                            "serviceType": svc.get("serviceType", ""),
                            "domainType": svc.get("domainType", ""),
                            "serviceDeviceType": svc.get("serviceDeviceType", info.get("deviceType", "")),
                        }
                        _LOGGER.debug(
                            "[METADATA] Found via raw services array (case 1b): %s",
                            json.dumps(result, indent=2)
                        )
                        return result
        
        # 2. Check metadata in services dictionary (meta saved during update)
        services = snap.get("services", {})
        if service_id in services:
            svc_state = services[service_id]
            if "serviceType" in svc_state or "domainType" in svc_state:
                result = {
                    "serviceType": svc_state.get("serviceType", ""),
                    "domainType": svc_state.get("domainType", ""),
                    "serviceDeviceType": svc_state.get("serviceDeviceType", info.get("deviceType", "")),
                }
                _LOGGER.debug(
                    "[METADATA] Found via services dict (case 2): %s",
                    json.dumps(result, indent=2)
                )
                return result
        
        # 3. Reverse infer from index
        index = snap.get("index", {})
        for (stype, dtype), sid in index.items():
            if sid == service_id:
                # serviceDeviceType must be fetched directly from services!
                svc_state = services.get(service_id, {})
                service_device_type = svc_state.get("serviceDeviceType", "")
                
                parent_device_type = info.get("deviceType", "")
                
                # Fallback: use parent deviceType if serviceDeviceType is missing
                if not service_device_type:
                    _LOGGER.warning(
                        "[METADATA] serviceDeviceType missing, using parent deviceType: %s",
                        parent_device_type
                    )
                    service_device_type = parent_device_type
                
                result = {
                    "serviceType": stype,
                    "domainType": dtype,
                    "serviceDeviceType": service_device_type,
                }
                _LOGGER.debug(
                    "[METADATA] Found via index (case 3): %s",
                    json.dumps(result, indent=2)
                )
                return result
        
        # 4. Final fallback
        _LOGGER.warning(
            "[METADATA] No metadata found for service %s/%s, returning empty fallback",
            device_id[:8],
            service_id[:8]
        )
        return {
            "serviceType": "",
            "domainType": "",
            "serviceDeviceType": info.get("deviceType", ""),
        }


    async def _on_message(self, payload: Dict[str, Any]) -> None:
        """Apply events to store and notify entities."""
        kind = str(payload.get("kind") or "")

        # ===== Log kind of all messages =====
        _LOGGER.debug("[WS_RECV] kind=%s, keys=%s", kind, list(payload.keys()))
        # ==================================
        
        # Handle subscription confirmation (ACK) - websocket#pubsub with success
        if kind == "websocket#pubsub" and "success" in payload:
            success = payload.get("success", False)
            device_id = payload.get("deviceId")
            
            if device_id:
                _LOGGER.debug(
                    "[SUBSCRIBE_ACK] ✓ Device subscription confirmed: deviceId=%s, success=%s",
                    device_id[:8] if device_id else "N/A",
                    success
                )
            else:
                _LOGGER.debug("[SUBSCRIBE_ACK] ✓ Global subscription confirmed: success=%s", success)
            
            return
        
        # Command API response (websocket#api)
        if kind == "websocket#api":
            cmd_id = payload.get("id")
            code = payload.get("code")
            body = payload.get("body", {})
            
            # Handle error responses
            if code >= 400:
                error_kind = body.get("kind", "")
                error_msg = body.get("message", "")
                error_reason = body.get("reason", "")
                
                _LOGGER.error(
                    "[COMMAND_ERROR] id=%s, code=%s, kind=%s, message=%s, reason=%s",
                    cmd_id,
                    code,
                    error_kind,
                    error_msg,
                    error_reason
                )
                return
            
            success = body.get("success", False)
            outcome = body.get("outcome", "")
            
            _LOGGER.debug(
                "[COMMAND_RESPONSE] id=%s, code=%s, success=%s, outcome=%s",
                cmd_id,
                code,
                success,
                outcome
            )
            
            return
        
        # Handle general ACK (websocket#ack)
        if kind == "websocket#ack" or "ack" in kind.lower():
            msg_id = payload.get("id") or payload.get("messageId")
            success = payload.get("success", True)
            action = payload.get("action")
            
            _LOGGER.debug("[WS_ACK] Command acknowledged: id=%s, action=%s, success=%s", msg_id, action, success)
            
            return
        
        # Handle error
        if "error" in kind.lower() or "error" in payload:
            error_msg = payload.get("error") or payload.get("message") or payload
            _LOGGER.error("[WS_ERROR] Server error: %s", json.dumps(error_msg, indent=2))
            return
        
        # Handle ACK
        if kind == "websocket#ack" or "ack" in kind.lower():
            _LOGGER.debug("[WS_ACK] Command acknowledged: %s", payload.get("id"))
            return
        
        # Extract device ID
        did = (
            payload.get("deviceId") 
            or payload.get("device_id")
            or (payload.get("item") or {}).get("deviceId")
            or (payload.get("body") or {}).get("deviceId")
        )
        
        if did:
            did = str(did)
            if did not in self._device_ids:
                self._device_ids.add(did)
                _LOGGER.debug("Learned new deviceId: %s", did)

        # Handle command outcome (timeout detection)
        if kind == "pubsub#command" and "outcome" in payload:
            outcome = payload.get("outcome", "")
            correlation_id = payload.get("correlationId", "N/A")
            command_type = payload.get("command", {}).get("commandType", "unknown")
            service_type = payload.get("serviceType", "")
            domain_type = payload.get("domainType", "")
            
            if "timeout" in outcome.lower():
                # Timeout occurred - log device state
                _LOGGER.error(
                    "[COMMAND_TIMEOUT] Command failed after 20s\n"
                    "  Device: %s\n"
                    "  Command: %s\n"
                    "  Service: %s\n"
                    "  Domain: %s\n"
                    "  CorrelationId: %s",
                    did[:8] if did else "N/A",
                    command_type,
                    service_type,
                    domain_type,
                    correlation_id
                )
                
                # Additional logging of device state info
                if did:
                    presence = (self._store.get(did, {}).get("presence") or {}).get("presence", "UNKNOWN")
                    _LOGGER.error("[COMMAND_TIMEOUT_STATE] Device presence when timeout occurred: %s", presence)
            else:
                _LOGGER.debug(
                    "[COMMAND_OUTCOME] Command completed: %s (correlation=%s)",
                    outcome,
                    correlation_id[:8] if len(correlation_id) > 8 else correlation_id
                )
            return
        
        # Handle alert
        if kind.startswith("publish#alert") or "alert" in kind.lower():
            body = payload.get("body") or payload.get("item") or payload
            alert_type = body.get("alertType") or body.get("type")
            
            if did and isinstance(alert_type, str) and alert_type.startswith("cloud.smarthq.alert."):
                dev = self._store.setdefault(did, {})
                alerts = dev.setdefault("alerts", {})
                
                is_clear = "clear" in kind.lower() or body.get("cleared") is True
                
                alerts[alert_type] = {
                    "last_ts": body.get("timestamp") or payload.get("timestamp"),
                    "message": body.get("message") or body.get("title") or "",
                    "raw": body,
                    "active": not is_clear,
                }
                
                _LOGGER.debug("[ALERT] %s: %s (active=%s)", did[:8], alert_type, not is_clear)
                async_dispatcher_send(self.hass, SIGNAL_DEVICE_UPDATED.format(device_id=did))

                # Publish to HA Event Bus so automations can react
                self.hass.bus.async_fire(
                    "sourdough_sidekick_alert",
                    {
                        "device_id": did,
                        "alert_type": alert_type,
                        "active": not is_clear,
                        "data": body,
                    },
                )
                return

        # Handle presence
        if "presence" in payload and did:
            dev = self._store.setdefault(did, {})
            pres = payload.get("presence")
            dev["presence"] = pres if isinstance(pres, dict) else {"status": pres}
            _LOGGER.debug("[PRESENCE] %s: %s", did[:8], dev["presence"])
            async_dispatcher_send(self.hass, SIGNAL_DEVICE_UPDATED.format(device_id=did))
            return

        # Handle settings update
        if kind == "device#setting" or "setting" in kind.lower():
            _LOGGER.debug("[SETTING_RECV] kind=%s, payload=%s", kind, json.dumps(payload, indent=2))
            body = payload.get("body") or payload.get("item") or payload
            setting_id = body.get("id") or body.get("ruleId") or body.get("settingId")
            
            if did and setting_id:
                dev = self._store.setdefault(did, {})
                settings = dev.setdefault("settings", [])
                
                # Find and update the setting
                updated = False
                for s in settings:
                    if s.get("id") == setting_id:
                        # Update current value
                        if "current" in body:
                            s["current"] = body["current"]
                            updated = True
                        elif "enabled" in body:
                            s["current"] = body["enabled"]
                            updated = True
                        elif "value" in body:
                            s["current"] = body["value"]
                            updated = True
                        elif "ruleEnabled" in body:
                            s["current"] = body["ruleEnabled"]
                            updated = True
                        break
                
                if updated:
                    _LOGGER.debug("[SETTING_UPDATE] %s: setting %s = %s", did[:8], setting_id[:8], body.get("current", body.get("enabled", body.get("value", body.get("ruleEnabled")))))
                    async_dispatcher_send(self.hass, SIGNAL_DEVICE_UPDATED.format(device_id=did))
                else:
                    _LOGGER.debug("[SETTING_UPDATE] %s: setting %s not found in store", did[:8], setting_id)
                return

        # Handle service update
        changed = False
        svc_states: Dict[str, Dict[str, Any]] = {}
        index: Dict[tuple, str] = {}

        # When multiple services come at once
        if "services" in payload:
            for item in _iter_service_items(payload.get("services")):
                tup = _extract_service_tuple(item)
                if not tup:
                    continue
                sid, stype, dom, state = tup
                
                # Preserve metadata in state (used when sending commands)
                state["serviceType"] = stype
                state["domainType"] = dom
                if "serviceDeviceType" in item:
                    state["serviceDeviceType"] = item["serviceDeviceType"]
                # Anchor for cycle timers: when this reading was valid. Only
                # re-anchor when the push carries the reading itself, so a
                # partial update cannot shift an older secondsRemaining.
                if item.get("lastStateTime"):
                    state[STATE_TIME_KEY] = item["lastStateTime"]
                elif "secondsRemaining" in state:
                    state[STATE_TIME_KEY] = dt_util.utcnow().isoformat()
                
                svc_states[sid] = state
                if stype and dom:
                    index[(stype, dom)] = sid
                changed = True

        # Single service update
        if not changed and ("serviceId" in payload or kind == "publish#service-state"):
            item = payload.get("item") or payload
            tup = _extract_service_tuple(item)
            if tup:
                sid, stype, dom, state = tup
                
                # Preserve metadata in state
                state["serviceType"] = stype
                state["domainType"] = dom
                if "serviceDeviceType" in item:
                    state["serviceDeviceType"] = item["serviceDeviceType"]
                # Anchor for cycle timers: when this reading was valid. Only
                # re-anchor when the push carries the reading itself, so a
                # partial update cannot shift an older secondsRemaining.
                if item.get("lastStateTime"):
                    state[STATE_TIME_KEY] = item["lastStateTime"]
                elif "secondsRemaining" in state:
                    state[STATE_TIME_KEY] = dt_util.utcnow().isoformat()
                
                svc_states[sid] = state
                if stype and dom:
                    index[(stype, dom)] = sid
                changed = True
                if not did:
                    did = item.get("deviceId")

        # Update store and send signal
        if changed and did:
            dev = self._store.setdefault(did, {})
            snap = dev.setdefault("snapshot", {"raw": {}, "services": {}, "index": {}})
            
            # Save raw data (preserve metadata)
            snap["raw"] = payload
            
            # Normalize state
            for sid, st in list(svc_states.items()):
                if not isinstance(st, dict):
                    continue
                
                # Convert enabled → on
                if "enabled" in st:
                    st["on"] = bool(st["enabled"])
                
                # Infer on state from mode value
                if "mode" in st:
                    m = str(st["mode"]).lower()
                    st["on"] = st.get("on", m.endswith(".on") or m in ("on", "enabled", "1", "true"))

            # Update existing service state (merge)
            cur_services = snap.setdefault("services", {})
            for sid, st in svc_states.items():
                base = dict(cur_services.get(sid) or {})
                base.update(st)
                cur_services[sid] = base
            
            # Update index
            cur_index = snap.setdefault("index", {})
            cur_index.update(index)
            
            _LOGGER.debug("[SERVICE_UPDATE] %s: %d services updated", did[:8], len(svc_states))
            async_dispatcher_send(self.hass, SIGNAL_DEVICE_UPDATED.format(device_id=did))
            return

        # Log other messages
        if kind and did:
            _LOGGER.debug("[WS_MESSAGE] %s kind=%s", did[:8], kind)