"""Shared runtime-data access and device info for the Sidekick platforms."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .const import DEFAULT_NAME, DOMAIN, MANUFACTURER

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.device_registry import DeviceInfo


def bucket(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    """Per-entry runtime data: api, coordinator, client (WebSocket) and store."""
    data = getattr(entry, "runtime_data", None)
    return data if isinstance(data, dict) else {}


def store(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    """Live device store, keyed by device id (the shared dict, never a copy)."""
    data = bucket(hass, entry).get("store")
    return data if isinstance(data, dict) else {}


def dev_payload(hass: HomeAssistant, entry: ConfigEntry, device_id: str) -> dict[str, Any]:
    return store(hass, entry).get(device_id) or {}


def snapshot_for(hass: HomeAssistant, entry: ConfigEntry, device_id: str) -> dict[str, Any]:
    return dev_payload(hass, entry, device_id).get("snapshot") or {}


def coordinator_item(hass: HomeAssistant, entry: ConfigEntry, device_id: str) -> dict[str, Any]:
    """The device item loaded at setup (services, alertTypes, ...)."""
    coordinator = bucket(hass, entry).get("coordinator")
    data = (coordinator.data if coordinator else None) or {}
    return (data.get(device_id) or {}).get("item") or {}


def device_name(info: dict[str, Any]) -> str:
    return info.get("nickname") or info.get("name") or DEFAULT_NAME


def device_info_for(hass: HomeAssistant, entry: ConfigEntry, device_id: str) -> DeviceInfo:
    """One device-info shape for every platform, so the device name is stable."""
    info = dev_payload(hass, entry, device_id).get("info") or {}
    device: DeviceInfo = {
        "identifiers": {(DOMAIN, device_id)},
        "manufacturer": MANUFACTURER,
        "name": device_name(info),
    }
    if info.get("model"):
        device["model"] = info["model"]
    if info.get("firmwareRevision"):
        device["sw_version"] = info["firmwareRevision"]
    return device
