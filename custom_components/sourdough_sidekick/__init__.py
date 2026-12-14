"""The Sourdough Sidekick integration (SmartHQ cloud)."""
from __future__ import annotations

from datetime import timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval

from .api import SmartHQApi
from .errors import describe_error
from .const import DOMAIN
from .coordinator import SmartHQCoordinator
from .dispatcher import SIGNAL_DEVICE_UPDATED
from .sidekick import merge_service_states, service_state_from_item
from .ws_client import SmartHQWebsocket

_LOGGER = logging.getLogger(__name__)

PLATFORMS = ["update", "sensor", "switch", "binary_sensor", "select"]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

# The SmartHQ WebSocket pushes neither setting changes nor cycle-timer
# progress, so both are re-read over REST on this interval.
REFRESH_INTERVAL = timedelta(minutes=10)

_LLM_UNREGISTER = "llm_unregister"


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Set up the integration."""
    return True


def _device_entry(payload: dict[str, Any]) -> dict[str, Any]:
    """Store entry for one device from the coordinator's initial load."""
    item = payload.get("item") or {}
    services: dict[str, Any] = {}
    index: dict[tuple[str, str], str] = {}
    for svc in item.get("services") or []:
        if not isinstance(svc, dict):
            continue
        sid = str(svc.get("serviceId") or "")
        if not sid:
            continue
        services[sid] = service_state_from_item(svc)
        stype, dtype = str(svc.get("serviceType") or ""), str(svc.get("domainType") or "")
        if stype and dtype:
            index[(stype, dtype)] = sid
    return {
        "info": payload.get("info") or {},
        "presence": payload.get("presence") or {},
        "settings": payload.get("settings") or [],
        "snapshot": {
            "raw": item,
            "services": services,
            "index": index,
            "deviceType": item.get("deviceType"),
        },
    }


def _settings_changed(old: list[dict[str, Any]], new: list[dict[str, Any]]) -> bool:
    def values(settings):
        return {s.get("id"): s.get("current") for s in settings if isinstance(s, dict)}

    return values(old) != values(new)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Load the account's Sidekicks, then keep them live over the WebSocket."""
    # Rename only the old default title; preserve user-assigned entry names.
    if entry.title == "SmartHQ":
        hass.config_entries.async_update_entry(entry, title="Sourdough Sidekick")

    api = SmartHQApi(hass, entry)
    coordinator = SmartHQCoordinator(hass, entry, api)
    await coordinator.async_config_entry_first_refresh()

    store: dict[str, Any] = {
        did: _device_entry(payload) for did, payload in (coordinator.data or {}).items()
    }
    for did, dev in store.items():
        _LOGGER.debug(
            "Device %s: settings=%d services=%d",
            did[:8], len(dev["settings"]), len(dev["snapshot"]["services"]),
        )

    ws = SmartHQWebsocket(hass, entry=entry, api=api, store=store, device_ids=list(store))
    entry.runtime_data = {
        "api": api,
        "coordinator": coordinator,
        "store": store,
        "client": ws,
    }
    await ws.start()
    entry.async_on_unload(ws.stop)

    async def _refresh_device(device_id: str) -> None:
        dev = store.get(device_id)
        if dev is None:
            return
        changed = False
        settings = await api.get_device_settings(device_id)
        if settings and _settings_changed(dev.get("settings") or [], settings):
            dev["settings"] = settings
            changed = True
        item = await api.async_get_device_item(device_id)
        services = dev.setdefault("snapshot", {}).setdefault("services", {})
        for svc in (item or {}).get("services") or []:
            sid = str(svc.get("serviceId") or "") if isinstance(svc, dict) else ""
            if not sid:
                continue
            fresh = service_state_from_item(svc)
            if fresh.get("serviceType", "").startswith("cloud.smarthq.service.sourdoughstarter"):
                _LOGGER.debug(
                    "[REFRESH] %s starter: lastStateTime=%r starterMass=%r state=%r",
                    device_id[:8], svc.get("lastStateTime"), fresh.get("starterMass"), fresh.get("state"),
                )
            changed |= merge_service_states(services, sid, fresh)
        if item.get("presence"):
            presence = {"presence": item["presence"]}
            if dev.get("presence") != presence:
                dev["presence"] = presence
                changed = True
        if changed:
            async_dispatcher_send(hass, SIGNAL_DEVICE_UPDATED.format(device_id=device_id))

    async def _refresh(_now=None) -> None:
        for device_id in list(store):
            try:
                await _refresh_device(device_id)
            except Exception as err:  # noqa: BLE001 - retried on the next interval
                _LOGGER.debug("[REFRESH] Failed for %s: %s", device_id[:8], describe_error(err))

    entry.async_on_unload(async_track_time_interval(
        hass, _refresh, REFRESH_INTERVAL, name="sourdough_sidekick refresh", cancel_on_shutdown=True,
    ))

    # One LLM API per Home Assistant instance, shared by all entries.
    root = hass.data.setdefault(DOMAIN, {})
    if not root.get(_LLM_UNREGISTER):
        from homeassistant.helpers import llm
        from .llm_api import SmartHQLLMAPI

        root[_LLM_UNREGISTER] = llm.async_register_api(hass, SmartHQLLMAPI(hass))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload platforms; the WebSocket and refresh stop via async_on_unload."""
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    others = [
        e for e in hass.config_entries.async_loaded_entries(DOMAIN) if e.entry_id != entry.entry_id
    ]
    if not others:
        unregister = hass.data.get(DOMAIN, {}).pop(_LLM_UNREGISTER, None)
        if callable(unregister):
            unregister()
    return True
