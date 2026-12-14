# /config/custom_components/sourdough_sidekick/__init__.py
from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
import voluptuous as vol
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_entry_oauth2_flow
from homeassistant.helpers import config_validation as cv

from .const import DOMAIN
from .coordinator import SmartHQCoordinator
from .sidekick import STATE_TIME_KEY, is_sidekick, service_state_from_item

_LOGGER = logging.getLogger(__name__)

PLATFORMS = ["update", "sensor", "number", "switch", "binary_sensor", "select", "button", "climate", "water_heater", "light", "text"]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

async def _maybe_await(x):
    """Await if x is a coroutine, else return as-is."""
    if asyncio.iscoroutine(x):
        return await x
    return x

async def _ws_start(ws) -> None:
    """Safely start ws regardless of start API."""
    if hasattr(ws, "async_start"):
        await ws.async_start()
        return
    if hasattr(ws, "start"):
        await _maybe_await(ws.start())
        return
    # Some implementations may use connect/use or other names
    if hasattr(ws, "connect"):
        await _maybe_await(ws.connect())
        return
    raise AttributeError("SmartHQWebsocket has no start/async_start/connect")

async def _ws_close(ws) -> None:
    """Safely close ws regardless of close API."""
    if hasattr(ws, "async_close"):
        await ws.async_close()
        return
    if hasattr(ws, "stop"):
        await _maybe_await(ws.stop())
        return
    if hasattr(ws, "close"):
        await _maybe_await(ws.close())
        return

async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Register integration-wide actions once (not per config entry)."""

    async def _async_set_cavity_light_mode(call):
        """Set cavity light brightness mode."""
        device_id = call.data["device_id"]
        service_id = call.data["service_id"]
        mode = call.data["mode"]
        for bucket in (hass.data.get(DOMAIN) or {}).values():
            if not isinstance(bucket, dict) or device_id not in (bucket.get("store") or {}):
                continue
            client = bucket.get("client") or bucket.get("ws")
            if client:
                await client.async_set_mode(device_id, service_id, mode)
                return
        raise HomeAssistantError(f"Unknown or disconnected device {device_id[:8]}")

    hass.services.async_register(
        DOMAIN,
        "set_cavity_light_mode",
        _async_set_cavity_light_mode,
        schema=vol.Schema({
            vol.Required("device_id"): cv.string,
            vol.Required("service_id"): cv.string,
            vol.Required("mode"): cv.string,
        }),
    )
    return True

async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """SmartHQ: One-time bootstrap + WebSocket real-time updates."""
    # Rename only the old default title; preserve user-assigned entry names.
    if entry.title == "SmartHQ":
        hass.config_entries.async_update_entry(entry, title="Sourdough Sidekick")

    # Shared bucket
    hass.data.setdefault(DOMAIN, {})
    bucket: Dict[str, Any] = {}
    hass.data[DOMAIN][entry.entry_id] = bucket

    # API
    from .api import SmartHQApi  # Lazy import
    api = SmartHQApi(hass, entry)
    bucket["api"] = api

    # Coordinator (no polling; one-time load at boot)
    coord = SmartHQCoordinator(hass, api)
    bucket["coord"] = coord
    bucket["coordinator"] = coord  # For compatibility with number.py, switch.py

    # Real-time reference store
    store: Dict[str, Any] = {}
    bucket["store"] = store

    # First load (devices/settings/snapshot)
    await coord.async_config_entry_first_refresh()

    # Reflect coordinator data to store
    for did, payload in (coord.data or {}).items():
        info = payload.get("info") or {}
        settings_list = payload.get("settings") or []
        
        # Extract services from GET /v2/device/{did} response
        item = payload.get("item") or {}
        services_raw = item.get("services") or []
        
        # Convert services array to {serviceId: state} map
        services_map = {}
        index_map = {}
        for svc in services_raw:
            sid = str(svc.get("serviceId") or "")
            stype = str(svc.get("serviceType") or "")
            dtype = str(svc.get("domainType") or "")
            state = svc.get("state") or {}
            
            if sid:
                # Same structure as ws_client.py, plus lastStateTime for timers.
                services_map[sid] = service_state_from_item(svc)
            if stype and dtype and sid:
                index_map[(stype, dtype)] = sid
        
        snapshot = {
            "raw": item,
            "services": services_map,
            "index": index_map,
            "deviceType": item.get("deviceType"),  # Add deviceType for switch.py
        }
        
        store[did] = {
            "info": info,
            "presence": payload.get("presence") or {},
            "settings": settings_list,
            "metrics": payload.get("metrics") or {"instant": {}},
            "snapshot": snapshot,
        }
        
        _LOGGER.debug(
            "Device %s: info=%s settings=%d services=%d",
            did, info.get("nickname"), len(settings_list), len(services_map)
        )

    # WebSocket connection
    from .ws_client import SmartHQWebsocket  # Lazy import
    ws = SmartHQWebsocket(
        hass=hass,
        api=api,
        store=store,
        device_ids=list(store.keys()),
    )
    await _ws_start(ws)

    # Store with key expected by entities (switch.py looks up 'client')
    bucket["client"] = ws
    # Optional: provide 'ws' alias for legacy code compatibility
    bucket["ws"] = ws
    
    # Settings polling task
    # Interval: 10 minutes. The SmartHQ WebSocket does not push device#setting
    # events, so REST polling is required to catch changes made via the mobile
    # app. 10 min is sufficient for low-frequency notification/alert toggles
    # and reduces API traffic by ~95 % compared to the previous 30-second cadence.
    _SETTINGS_POLL_INTERVAL = 600  # seconds

    async def _refresh_sidekick_services(device_id: str) -> None:
        """Re-read Sidekick service state over REST.

        The WebSocket does not push cycle-timer progress, so without this the
        feed/full/complete timers keep whatever was loaded at startup.
        """
        from .dispatcher import SIGNAL_DEVICE_UPDATED
        from homeassistant.helpers.dispatcher import async_dispatcher_send

        dev = store.get(device_id) or {}
        snap = dev.get("snapshot") or {}
        if not is_sidekick(snap.get("raw") or {}) and snap.get("deviceType") != "cloud.smarthq.device.sourdoughstarter":
            return
        item = await api.async_get_device_item(device_id)
        services = snap.setdefault("services", {})
        changed = False
        for svc in (item or {}).get("services") or []:
            sid = str(svc.get("serviceId") or "") if isinstance(svc, dict) else ""
            if not sid:
                continue
            fresh = service_state_from_item(svc)
            if fresh.get("serviceType", "").startswith("cloud.smarthq.service.sourdoughstarter"):
                _LOGGER.debug(
                    "[SERVICE_POLL] %s starter: lastStateTime=%r starterMass=%r state=%r",
                    device_id[:8], svc.get("lastStateTime"), fresh.get("starterMass"), fresh.get("state"),
                )
            merged = dict(services.get(sid) or {})
            merged.update(fresh)
            if STATE_TIME_KEY not in fresh:
                # Never pair a new reading with an old anchor.
                merged.pop(STATE_TIME_KEY, None)
            if merged != services.get(sid):
                services[sid] = merged
                changed = True
        if changed:
            _LOGGER.debug("[SERVICE_POLL] Refreshed Sidekick services for %s", device_id[:8])
            async_dispatcher_send(hass, SIGNAL_DEVICE_UPDATED.format(device_id=device_id))

    async def _poll_settings():
        """Poll device settings periodically since WebSocket doesn't push them."""
        from .dispatcher import SIGNAL_DEVICE_UPDATED
        from homeassistant.helpers.dispatcher import async_dispatcher_send

        while True:
            await asyncio.sleep(_SETTINGS_POLL_INTERVAL)
            try:
                for device_id in list(store.keys()):
                    try:
                        settings = await api.get_device_settings(device_id)
                        if settings:
                            old_settings = store.get(device_id, {}).get("settings", [])
                            # Detect changes
                            changed = False
                            if len(settings) != len(old_settings):
                                changed = True
                            else:
                                for new_s, old_s in zip(settings, old_settings):
                                    if new_s.get("current") != old_s.get("current"):
                                        changed = True
                                        break
                            
                            if changed:
                                store[device_id]["settings"] = settings
                                _LOGGER.debug("[SETTINGS_POLL] Updated settings for %s", device_id[:8])
                                async_dispatcher_send(hass, SIGNAL_DEVICE_UPDATED.format(device_id=device_id))
                    except Exception as e:
                        _LOGGER.debug("[SETTINGS_POLL] Failed for %s: %s", device_id[:8], e)
                    try:
                        await _refresh_sidekick_services(device_id)
                    except Exception as e:  # noqa: BLE001
                        _LOGGER.debug("[SERVICE_POLL] Failed for %s: %s", device_id[:8], e)
            except Exception as e:
                _LOGGER.error("[SETTINGS_POLL] Error: %s", e)
    
    polling_task = entry.async_create_background_task(
        hass, _poll_settings(), "sourdough_sidekick_settings_poll"
    )
    bucket["settings_polling_task"] = polling_task

    # Register the SmartHQ LLM API once per HA instance (shared across entries).
    root = hass.data.setdefault(DOMAIN, {})
    if not root.get("_llm_unregister"):
        try:
            from homeassistant.helpers import llm  # Lazy import
            from .llm_api import SmartHQLLMAPI  # Lazy import

            root["_llm_unregister"] = llm.async_register_api(
                hass, SmartHQLLMAPI(hass)
            )
            _LOGGER.debug("[INIT] Registered SmartHQ LLM API")
        except Exception as err:  # noqa: BLE001 - LLM API is optional
            _LOGGER.warning("[INIT] SmartHQ LLM API registration skipped: %s", err)

    # Load platforms
    _LOGGER.debug("[INIT] Loading platforms: %s", PLATFORMS)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    _LOGGER.debug("[INIT] Platforms loaded successfully")

    # Reload this entry only when its user-facing options actually change.
    #
    # Update listeners fire on ANY config-entry update, including when HA's
    # OAuth2Session persists a freshly refreshed access token into entry.data
    # (~hourly). Reloading on those token refreshes tore down and rebuilt every
    # platform, briefly marking all entities `unavailable`. Capture the current
    # options in a closure and skip the reload when they're unchanged (i.e. the
    # update was a silent token refresh, not an options edit). The closure is
    # scoped to this async_setup_entry call, so after a reload the new setup
    # naturally starts with fresh options — no stale state possible.
    _last_options: dict = dict(entry.options)

    async def _async_options_updated(
        hass: HomeAssistant, entry: ConfigEntry
    ) -> None:
        nonlocal _last_options
        if dict(entry.options) == _last_options:
            _LOGGER.debug(
                "SmartHQ entry updated without an options change "
                "(likely a token refresh); skipping reload"
            )
            return
        _last_options = dict(entry.options)
        await hass.config_entries.async_reload(entry.entry_id)

    entry.async_on_unload(entry.add_update_listener(_async_options_updated))

    _LOGGER.debug("SmartHQ setup complete (devices=%d)", len(store))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload entry and clean up resources."""
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    data = hass.data.get(DOMAIN, {}).pop(entry.entry_id, {})
    
    # Cancel settings polling task
    polling_task = data.get("settings_polling_task")
    if polling_task and not polling_task.done():
        polling_task.cancel()
        try:
            await polling_task
        except asyncio.CancelledError:
            pass
    
    # Close WebSocket
    try:
        ws = data.get("client") or data.get("ws")
        if ws:
            await _ws_close(ws)
    except Exception as e:
        _LOGGER.debug("WebSocket close error: %s", e)

    # Unregister the LLM API once the last SmartHQ entry is removed.
    root = hass.data.get(DOMAIN, {})
    remaining_entries = [
        v for v in root.values() if isinstance(v, dict) and "store" in v
    ]
    if not remaining_entries:
        unregister = root.pop("_llm_unregister", None)
        if callable(unregister):
            try:
                unregister()
                _LOGGER.debug("[UNLOAD] Unregistered SmartHQ LLM API")
            except Exception as e:  # noqa: BLE001
                _LOGGER.debug("LLM API unregister error: %s", e)
        root.pop("_llm_confirmations", None)

    return ok
