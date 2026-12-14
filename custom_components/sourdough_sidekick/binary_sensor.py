"""Binary sensors: the Sidekick's alerts (crock full, crock removed, ...) and crock presence."""
from __future__ import annotations

import logging
from typing import Any, Dict, Iterable, List

from homeassistant.components.binary_sensor import (
    BinarySensorEntity,
    BinarySensorDeviceClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.entity import EntityCategory

from .const import DOMAIN
from .entity import bucket, coordinator_item, device_info_for, snapshot_for, store
from .sourdough import is_crock_presence, crock_present
from .sidekick import is_sidekick
from .dispatcher import SIGNAL_DEVICE_UPDATED
from .service_registry import (
    COMMON_ALERTS,
    make_unique_id,
)

_LOGGER = logging.getLogger(__name__)


def _known_devices(hass: HomeAssistant, entry: ConfigEntry) -> List[str]:
    return list(store(hass, entry).keys())


def _preregistered_alerts(hass: HomeAssistant, entry: ConfigEntry, did: str) -> Iterable[str]:
    """Alerts to create before any is received: the types the Sidekick advertises."""
    item = coordinator_item(hass, entry, did)
    if not is_sidekick(item):
        return []
    return [t for t in item.get("alertTypes") or [] if isinstance(t, str) and t.startswith("cloud.smarthq.alert.")]


def alert_name(token: str) -> str:
    """cloud.smarthq.alert.crock.full -> Crock Full (no duplicate 'Disabled' names)."""
    tail = token.removeprefix("cloud.smarthq.alert.")
    return " ".join(part.replace("_", " ").title() for part in tail.split("."))


def _remove_foreign_alerts(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove pre-registered appliance alerts a Sidekick never advertises."""
    from homeassistant.helpers import entity_registry as er

    registry = er.async_get(hass)
    foreign: set[str] = set()
    for did in _known_devices(hass, entry):
        item = coordinator_item(hass, entry, did)
        if not is_sidekick(item):
            continue
        keep = set(_preregistered_alerts(hass, entry, did)) | set(_iter_alert_tokens(hass, entry, did))
        foreign.update(f"{DOMAIN}:{did}:alert:{t}" for t in COMMON_ALERTS if t not in keep)
    for reg_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
        if reg_entry.domain == "binary_sensor" and reg_entry.unique_id in foreign:
            _LOGGER.info("Removing non-Sidekick alert entity %s", reg_entry.entity_id)
            registry.async_remove(reg_entry.entity_id)


def _iter_alert_tokens(hass: HomeAssistant, entry: ConfigEntry, did: str) -> Iterable[str]:
    alerts = (store(hass, entry).get(did) or {}).get("alerts") or {}
    for token in alerts.keys():
        if isinstance(token, str) and token.startswith("cloud.smarthq.alert."):
            yield token


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up the Sidekick's alert sensors and crock presence.

    Alerts: one entity per alert type the Sidekick advertises, plus any other
    alert that arrives over the WebSocket later.
    """
    if not store(hass, entry):
        return

    created: set[str] = set()
    entities: List[BinarySensorEntity] = []

    def _new_alerts(did: str, tokens: Iterable[str]) -> List[BinarySensorEntity]:
        out: List[BinarySensorEntity] = []
        for token in tokens:
            uid = f"{DOMAIN}:{did}:alert:{token}"
            if uid not in created:
                created.add(uid)
                out.append(SmartHQAlertBinarySensor(hass, entry, did, token))
        return out

    for did in _known_devices(hass, entry):
        entities += _new_alerts(did, _preregistered_alerts(hass, entry, did))
        entities += _new_alerts(did, _iter_alert_tokens(hass, entry, did))
    _remove_foreign_alerts(hass, entry)

    coordinator = bucket(hass, entry).get("coordinator")
    for device_id, device_item in ((coordinator.data or {}) if coordinator else {}).items():
        item = device_item.get("item") or {}
        if not is_sidekick(item):
            continue
        for svc in item.get("services") or []:
            if isinstance(svc, dict) and is_crock_presence(svc):
                service_id = svc.get("id") or svc.get("serviceId") or ""
                uid = make_unique_id(device_id, service_id, "crock_presence")
                if uid not in created:
                    created.add(uid)
                    entities.append(SmartHQCrockPresenceSensor(
                        hass, entry, device_id, service_id, "Crock Present", uid,
                    ))

    if entities:
        async_add_entities(entities)

    @callback
    def _on_device_update(device_id: str) -> None:
        """Add entities for alert types first seen at runtime."""
        new_list = _new_alerts(device_id, _iter_alert_tokens(hass, entry, device_id))
        if new_list:
            _LOGGER.debug("[ALERT_ENTITIES] add %d for %s", len(new_list), device_id[:8])
            async_add_entities(new_list)

    def _listener(device_id: str):
        # A @callback runs in the event loop; a plain function or lambda
        # would be run in a worker thread by the dispatcher.
        @callback
        def _updated() -> None:
            _on_device_update(device_id)

        return _updated

    for device_id in _known_devices(hass, entry):
        entry.async_on_unload(
            async_dispatcher_connect(
                hass, SIGNAL_DEVICE_UPDATED.format(device_id=device_id), _listener(device_id)
            )
        )


_PROBLEM_ALERT_WORDS = ("error", "fault", "fail", "critical", "leak", "power", "removed", "disabled")


class SmartHQAlertBinarySensor(BinarySensorEntity):
    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def device_class(self):
        # "Crock Full" / "Mode Complete" are events, not problems.
        token = self._token.lower()
        return BinarySensorDeviceClass.PROBLEM if any(w in token for w in _PROBLEM_ALERT_WORDS) else None

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, device_id: str, token: str) -> None:
        self.hass = hass
        self._entry = entry
        self._device_id = device_id
        self._token = token
        self._attr_name = f"Alert: {alert_name(token)}"
        self._attr_unique_id = f"{DOMAIN}:{device_id}:alert:{token}"

    def _get_alert(self) -> dict:
        return (
            (store(self.hass, self._entry).get(self._device_id) or {})
            .get("alerts", {})
            .get(self._token)
        ) or {}

    @property
    def is_on(self) -> bool:
        a = self._get_alert()
        if "active" in a:
            return bool(a["active"])
        return bool(a)  # False when no alert data (pre-registered, not yet received)

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        a = self._get_alert()
        return {
            "token": self._token,
            "last_ts": a.get("last_ts"),
            "message": a.get("message"),
        }

    @property
    def device_info(self):
        return device_info_for(self.hass, self._entry, self._device_id)

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_DEVICE_UPDATED.format(device_id=self._device_id),
                self._signal_update,
            )
        )

    @callback
    def _signal_update(self) -> None:
        """Handle device update signal."""
        self.async_write_ha_state()


class SmartHQCrockPresenceSensor(BinarySensorEntity):
    """Read-only crock presence; missing data stays unavailable."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_icon = "mdi:pot"

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        device_id: str,
        service_id: str,
        label: str,
        unique_id: str,
    ) -> None:
        self.hass = hass
        self._entry = entry
        self._device_id = device_id
        self._service_id = service_id
        self._attr_name = label
        self._attr_unique_id = unique_id

    def _get_state(self) -> dict:
        services = snapshot_for(self.hass, self._entry, self._device_id).get("services") or {}
        return services.get(self._service_id) or {}

    @property
    def device_info(self):
        return device_info_for(self.hass, self._entry, self._device_id)

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_DEVICE_UPDATED.format(device_id=self._device_id),
                self._signal_update,
            )
        )

    @callback
    def _signal_update(self) -> None:
        self.async_write_ha_state()

    @property
    def extra_state_attributes(self):
        return {"sidekick_device_id": self._device_id, "sidekick_role": "crock_present"}

    @property
    def is_on(self) -> bool | None:
        return crock_present(self._get_state())

    @property
    def available(self) -> bool:
        return self.is_on is not None
