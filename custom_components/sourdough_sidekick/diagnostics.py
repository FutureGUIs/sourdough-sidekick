"""Diagnostics for Sourdough Sidekick (Settings > Devices & services > Download diagnostics).

Replaces the old dump/diagnose debug actions, which wrote the full device
store to the log and to notifications. Account, adapter and device
identifiers are redacted; credentials are never part of the store.
"""
from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import DOMAIN

TO_REDACT = {
    "access_token",
    "refresh_token",
    "token",
    "userId",
    "adapterId",
    "gatewayId",
    "deviceId",
    "updId",
    "id",
    "serial",
    "serialNumber",
    "macAddress",
    "sensorMacAddress",
    "nickname",
    "ruleId",
}


def _device_summary(dev: dict[str, Any]) -> dict[str, Any]:
    snapshot = dev.get("snapshot") or {}
    return {
        "info": dev.get("info") or {},
        "presence": dev.get("presence") or {},
        "settings": dev.get("settings") or [],
        "alerts": {
            alert: {k: v for k, v in (body or {}).items() if k != "raw"}
            for alert, body in (dev.get("alerts") or {}).items()
        },
        # A list: two services can share a type and domain (e.g. firmware).
        "services": list((snapshot.get("services") or {}).values()),
        "last_feed": dev.get("last_feed"),
        "previous_feed": dev.get("previous_feed"),
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return redacted diagnostics for a config entry."""
    bucket = (hass.data.get(DOMAIN) or {}).get(entry.entry_id) or {}
    store = bucket.get("store") or {}
    devices = [
        _device_summary(dev) for dev in store.values() if isinstance(dev, dict)
    ]
    return {
        "entry": {"title": entry.title, "options": dict(entry.options)},
        "devices": async_redact_data(devices, TO_REDACT),
    }
