"""SmartHQ WebSocket client: live service, alert, presence and setting pushes."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from typing import TYPE_CHECKING, Any, Iterable

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util

from .errors import describe_error, is_auth_error, safe_host
from .const import DOMAIN
from .dispatcher import SIGNAL_DEVICE_UPDATED
from .sidekick import STATE_TIME_KEY

if TYPE_CHECKING:
    from .api import SmartHQApi

_LOGGER = logging.getLogger(__name__)

HEARTBEAT_SECONDS = 60
RESUBSCRIBE_SECONDS = 300
MAX_BACKOFF_SECONDS = 60
# Consecutive failed connections before a repair issue is raised.
ISSUE_AFTER_FAILURES = 3
CONNECTION_ISSUE = "websocket_unavailable"
ALERT_EVENT = f"{DOMAIN}_alert"
_ALERT_PREFIX = "cloud.smarthq.alert."
# Body fields a device#setting push may carry the new value in.
_SETTING_VALUE_KEYS = ("current", "enabled", "value", "ruleEnabled")


def _iter_service_items(container: Any) -> Iterable[dict[str, Any]]:
    """Service items from a push's `services` field (a list, or a dict of lists)."""
    if isinstance(container, list):
        yield from (x for x in container if isinstance(x, dict))
        return
    if isinstance(container, dict):
        for key in ("update", "updates", "changed", "delta", "items", "services", "add"):
            val = container.get(key)
            if isinstance(val, list):
                yield from (x for x in val if isinstance(x, dict))


def service_state_from_push(item: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """(service id, store state) for one pushed service item, or None."""
    sid = str(item.get("serviceId") or "")
    if not sid:
        return None
    state = item.get("state")
    state = dict(state) if isinstance(state, dict) else {}
    # Metadata used to send commands and to recognise the service later.
    state["serviceType"] = str(item.get("serviceType") or "")
    state["domainType"] = str(item.get("domainType") or "")
    if "serviceDeviceType" in item:
        state["serviceDeviceType"] = item["serviceDeviceType"]
    # Anchor for cycle timers: when this reading was valid. Only re-anchor
    # when the push carries the reading itself, so a partial update cannot
    # shift an older secondsRemaining.
    if item.get("lastStateTime"):
        state[STATE_TIME_KEY] = item["lastStateTime"]
    elif "secondsRemaining" in state:
        state[STATE_TIME_KEY] = dt_util.utcnow().isoformat()
    return sid, state


class SmartHQWebsocket:
    """Keeps the store live for the Sidekicks loaded at setup.

    Pushes for any other device on the account are ignored: the account-wide
    subscription also delivers other SmartHQ appliances.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        entry: ConfigEntry,
        api: SmartHQApi,
        store: dict[str, Any],
        device_ids: list[str],
    ) -> None:
        self.hass = hass
        self._entry = entry
        self._api = api
        self._store = store
        self._device_ids = frozenset(device_ids)
        self._session: aiohttp.ClientSession | None = None
        self._task: asyncio.Task | None = None
        self._stopped = asyncio.Event()

    async def start(self) -> None:
        """Start the connection on Home Assistant's shared HTTP session."""
        self._session = async_get_clientsession(self.hass)
        self._task = self._entry.async_create_background_task(
            self.hass, self._runner(), f"{DOMAIN}_websocket"
        )

    async def stop(self) -> None:
        """Stop the connection. The shared session belongs to Home Assistant."""
        self._stopped.set()
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        self._session = None

    def _notify(self, device_id: str) -> None:
        async_dispatcher_send(self.hass, SIGNAL_DEVICE_UPDATED.format(device_id=device_id))

    async def _runner(self) -> None:
        """Connect, listen and reconnect with backoff until stopped."""
        backoff = 1
        failures = 0
        issue_raised = False

        while not self._stopped.is_set():
            try:
                endpoint = await self._api.async_get_websocket_endpoint()
                # The endpoint URL carries the access token: log the host only.
                _LOGGER.debug("Connecting SmartHQ WS -> %s", safe_host(endpoint))
                async with self._session.ws_connect(endpoint, heartbeat=HEARTBEAT_SECONDS) as ws:
                    _LOGGER.debug("SmartHQ WS connected")
                    if issue_raised:
                        ir.async_delete_issue(self.hass, DOMAIN, CONNECTION_ISSUE)
                        issue_raised = False
                    backoff = 1
                    failures = 0
                    await self._listen(ws)
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - reconnect on any failure
                if is_auth_error(err):
                    # Retrying cannot fix rejected credentials: ask for sign-in.
                    _LOGGER.warning("SmartHQ rejected the account credentials; re-authentication needed")
                    self._entry.async_start_reauth(self.hass)
                    return
                failures += 1
                if failures >= ISSUE_AFTER_FAILURES and not issue_raised:
                    _LOGGER.error(
                        "SmartHQ WS: %d consecutive failures; still retrying. Last error: %s",
                        failures, describe_error(err),
                    )
                    ir.async_create_issue(
                        self.hass,
                        DOMAIN,
                        CONNECTION_ISSUE,
                        is_fixable=False,
                        severity=ir.IssueSeverity.WARNING,
                        translation_key=CONNECTION_ISSUE,
                        translation_placeholders={
                            "failures": str(failures),
                            "error": describe_error(err),
                        },
                    )
                    issue_raised = True
                _LOGGER.debug(
                    "SmartHQ WS error (attempt %d): %s; reconnecting in %s s",
                    failures, describe_error(err), backoff,
                )
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, MAX_BACKOFF_SECONDS)

    async def _listen(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        loop = asyncio.get_running_loop()
        await self._subscribe_all(ws)
        last_subscribe = loop.time()
        async for msg in ws:
            if msg.type == aiohttp.WSMsgType.TEXT:
                try:
                    payload = json.loads(msg.data)
                except ValueError:
                    _LOGGER.debug("Ignoring non-JSON WS message")
                    continue
                if isinstance(payload, dict):
                    self._on_message(payload)
            elif msg.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED):
                raise aiohttp.ClientError(f"WebSocket closed ({msg.type.name})")
            # Subscriptions lapse server-side; refresh them while traffic flows.
            if loop.time() - last_subscribe > RESUBSCRIBE_SECONDS:
                await self._subscribe_all(ws)
                last_subscribe = loop.time()
        raise aiohttp.ClientError("WebSocket closed by server")

    async def _subscribe_all(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        """Account-wide pubsub, plus one per Sidekick (per the SmartHQ docs)."""
        await ws.send_json({
            "kind": "websocket#pubsub",
            "action": "pubsub",
            "pubsub": True,
            "services": True,
            "presence": False,
            "alerts": True,
        })
        for did in self._device_ids:
            await ws.send_json({
                "kind": "websocket#pubsub",
                "action": "pubsub",
                "deviceId": did,
                "services": True,
                "presence": False,
                "alerts": True,
            })
        _LOGGER.debug("[SUBSCRIBE] Sent subscriptions for %d Sidekick(s)", len(self._device_ids))

    async def async_send_service_command(
        self,
        device_id: str,
        service: dict,
        command_type: str,
        command_params: dict | None = None,
    ) -> None:
        """Send a command for one of the device's services via the REST API."""
        service_type = service.get("serviceType", "")
        service_device_type = service.get("serviceDeviceType", "")
        if not service_type or not service_device_type:
            raise ValueError("Service metadata is incomplete; cannot send the command")
        await self._api.async_send_command(
            device_id=device_id,
            service_type=service_type,
            domain_type=service.get("domainType", ""),
            service_device_type=service_device_type,
            command={"commandType": command_type, **(command_params or {})},
        )

    # ------------------------------------------------------------------
    # Message handling
    # ------------------------------------------------------------------

    @staticmethod
    def _device_id_of(payload: dict[str, Any]) -> str | None:
        did = (
            payload.get("deviceId")
            or payload.get("device_id")
            or (payload.get("item") or {}).get("deviceId")
            or (payload.get("body") or {}).get("deviceId")
        )
        return str(did) if did else None

    def _on_message(self, payload: dict[str, Any]) -> None:
        """Apply one push to the store and notify that device's entities."""
        kind = str(payload.get("kind") or "")
        if _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug("[WS_RECV] kind=%s keys=%s", kind, sorted(payload))

        if kind in ("websocket#pubsub", "websocket#api") or "ack" in kind.lower():
            if kind == "websocket#api" and isinstance(payload.get("code"), int) and payload["code"] >= 400:
                body = payload.get("body") or {}
                _LOGGER.warning(
                    "SmartHQ command error: code=%s kind=%s reason=%s",
                    payload["code"], body.get("kind"), body.get("reason"),
                )
            return
        if "error" in kind.lower():
            _LOGGER.warning("SmartHQ WS error message: kind=%s", kind)
            return

        did = self._device_id_of(payload)
        if did is None or did not in self._device_ids:
            return  # Another appliance on the account (or not device-specific).
        dev = self._store.setdefault(did, {})

        if kind == "pubsub#command":
            outcome = str(payload.get("outcome") or "")
            if "timeout" in outcome.lower():
                _LOGGER.warning(
                    "Sidekick %s did not confirm command %s (outcome %s)",
                    did[:8], (payload.get("command") or {}).get("commandType", "unknown"), outcome,
                )
            return

        if "alert" in kind.lower():
            self._on_alert(did, dev, kind, payload)
            return

        if "presence" in payload:
            presence = payload["presence"]
            dev["presence"] = presence if isinstance(presence, dict) else {"presence": presence}
            self._notify(did)
            return

        if "setting" in kind.lower():
            self._on_setting(did, dev, payload)
            return

        self._on_services(did, dev, kind, payload)

    def _on_alert(self, did: str, dev: dict[str, Any], kind: str, payload: dict[str, Any]) -> None:
        body = payload.get("body") or payload.get("item") or payload
        alert_type = body.get("alertType") or body.get("type")
        if not (isinstance(alert_type, str) and alert_type.startswith(_ALERT_PREFIX)):
            return
        active = not ("clear" in kind.lower() or body.get("cleared") is True)
        dev.setdefault("alerts", {})[alert_type] = {
            "last_ts": body.get("timestamp") or payload.get("timestamp"),
            "message": body.get("message") or body.get("title") or "",
            "raw": body,
            "active": active,
        }
        _LOGGER.debug("[ALERT] %s: %s (active=%s)", did[:8], alert_type, active)
        self._notify(did)
        self.hass.bus.async_fire(
            ALERT_EVENT,
            {"device_id": did, "alert_type": alert_type, "active": active, "data": body},
        )

    def _on_setting(self, did: str, dev: dict[str, Any], payload: dict[str, Any]) -> None:
        body = payload.get("body") or payload.get("item") or payload
        setting_id = body.get("id") or body.get("ruleId") or body.get("settingId")
        key = next((k for k in _SETTING_VALUE_KEYS if k in body), None)
        if not setting_id or key is None:
            return
        for setting in dev.get("settings") or []:
            if setting.get("id") == setting_id:
                setting["current"] = body[key]
                _LOGGER.debug("[SETTING_UPDATE] %s: %s = %s", did[:8], setting_id, body[key])
                self._notify(did)
                return

    def _on_services(self, did: str, dev: dict[str, Any], kind: str, payload: dict[str, Any]) -> None:
        if "services" in payload:
            items = list(_iter_service_items(payload["services"]))
        elif "serviceId" in payload or kind == "publish#service-state":
            items = [payload.get("item") or payload]
        else:
            return
        updates = [u for u in (service_state_from_push(i) for i in items) if u]
        if not updates:
            return
        snap = dev.setdefault("snapshot", {"raw": {}, "services": {}, "index": {}})
        services = snap.setdefault("services", {})
        index = snap.setdefault("index", {})
        for sid, state in updates:
            services[sid] = {**(services.get(sid) or {}), **state}
            if state["serviceType"] and state["domainType"]:
                index[(state["serviceType"], state["domainType"])] = sid
        _LOGGER.debug("[SERVICE_UPDATE] %s: %d service(s) updated", did[:8], len(updates))
        self._notify(did)
