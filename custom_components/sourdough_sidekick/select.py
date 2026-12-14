"""Select platform: the Sidekick's display brightness, tone volume,
temperature units and temperature offset.

Entities come from the device's advertised services; live state is read from
the WebSocket snapshot store.
"""
from __future__ import annotations

import logging
from typing import Dict, List, Optional

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.core import callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send

from .sidekick import setting_label, is_sidekick, mode_setting_command
from homeassistant.exceptions import HomeAssistantError
from .const import DOMAIN, MANUFACTURER, DEFAULT_NAME
from .dispatcher import SIGNAL_DEVICE_UPDATED
from .service_registry import (
    MODE_SERVICE,
    TEMPERATURE_SERVICE,
    CMD_TEMPERATURE_SET,
    CMD_MODE_SET,
    make_unique_id,
)

_LOGGER = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Store helpers
# ---------------------------------------------------------------------------

def _bucket(hass, entry):
    return hass.data.get(DOMAIN, {}).get(entry.entry_id) or {}

def _store(hass, entry):
    return _bucket(hass, entry).get("store") or {}


def _dev_payload(hass, entry, device_id):
    return _store(hass, entry).get(device_id) or {}

def _snapshot_for(hass, entry, device_id):
    return _dev_payload(hass, entry, device_id).get("snapshot") or {}

def _device_info_for(hass, entry, device_id):
    info = _dev_payload(hass, entry, device_id).get("info") or {}
    name = info.get("nickname") or info.get("name") or DEFAULT_NAME
    model = info.get("model") or info.get("deviceType") or ""
    sw_version = info.get("firmwareRevision") or ""
    return {
        "identifiers": {(DOMAIN, device_id)},
        "manufacturer": MANUFACTURER,
        "name": name,
        "model": model,
        "sw_version": sw_version,
    }


def _pretty(tok: str) -> str:
    """Convert a SmartHQ token tail to a human-readable name."""
    return tok.split(".")[-1].replace("_", " ").replace("-", " ").title()


# ---------------------------------------------------------------------------
# Platform setup
# ---------------------------------------------------------------------------

async def async_setup_entry(hass, entry, async_add_entities):
    """Set up the Sidekick's setting selects (brightness, volume, units) and temperature offset."""
    bucket = _bucket(hass, entry)
    coordinator = bucket.get("coordinator")
    client = bucket.get("client")

    if not coordinator or not coordinator.data:
        _LOGGER.warning("[SELECT] Coordinator data not available yet")
        return

    entities: List[SelectEntity] = []
    for device_id, device_item in coordinator.data.items():
        item = device_item.get("item") or {}
        if not is_sidekick(item):
            continue
        info = device_item.get("info") or {}
        dev_name = info.get("nickname") or info.get("name") or DEFAULT_NAME

        for svc in item.get("services") or []:
            if not isinstance(svc, dict):
                continue
            stype = svc.get("serviceType") or ""
            dom = svc.get("domainType") or ""
            service_id = svc.get("id") or svc.get("serviceId") or ""
            cmds = svc.get("supportedCommands") or []
            cfg = svc.get("config") or {}

            # Temperature offset: a small stepped range, so a select.
            if stype == TEMPERATURE_SERVICE and CMD_TEMPERATURE_SET in cmds and dom.endswith(".offset"):
                min_f = float(cfg.get("fahrenheitMinimum") or cfg.get("fahrenheitMin") or -10)
                max_f = float(cfg.get("fahrenheitMaximum") or cfg.get("fahrenheitMax") or 10)
                entities.append(SmartHQTemperatureSetpointSelect(
                    hass=hass, entry=entry, client=client,
                    device_id=device_id, service_id=service_id,
                    dev_name=dev_name, label="Temperature Offset",
                    min_f=min_f, max_f=max_f,
                    unique_id=make_unique_id(device_id, service_id, "temp_setpoint_select"),
                ))

            # Display brightness, tone volume and temperature units.
            elif stype == MODE_SERVICE and CMD_MODE_SET in cmds:
                sidekick_setting = setting_label(dom, cfg)
                if not sidekick_setting:
                    continue
                entity = SmartHQSidekickSettingSelect(
                    hass, entry, client, device_id, service_id, dev_name, dom, cfg,
                    make_unique_id(device_id, service_id, "mode_select"),
                    service=svc, label_info=sidekick_setting,
                )
                if entity.options:
                    entities.append(entity)

    _LOGGER.debug("[SELECT] Registering %d select entities", len(entities))
    if entities:
        async_add_entities(entities, update_before_add=False)


# ---------------------------------------------------------------------------
# Entity classes
# ---------------------------------------------------------------------------

class SmartHQModeSelect(SelectEntity):
    """Select entity for a standard mode service."""

    _attr_should_poll = False
    _attr_has_entity_name = True

    def __init__(self, hass, entry, client, device_id, service_id,
                 dev_name, dom, cfg, unique_id, sdev: str = "",
                 disabled_by_default: bool = False):
        self.hass = hass
        self._entry = entry
        self._client = client
        self._device_id = device_id
        self._service_id = service_id
        self._attr_unique_id = unique_id
        self._dom = dom  # store for temperatureunits detection

        self._attr_name = dom.split(".")[-1].replace("_", " ").title() if dom else "Mode"
        self._attr_icon = None

        if disabled_by_default:
            self._attr_entity_registry_enabled_default = False
            self._attr_entity_category = EntityCategory.DIAGNOSTIC

        self._sidekick_setting = setting_label(dom, cfg) if "sourdoughstarter" in sdev else None
        if self._sidekick_setting:
            self._attr_name, _, self._attr_icon = self._sidekick_setting
            self._attr_entity_category = EntityCategory.CONFIG

        # Build initial options from coordinator config
        self._token_to_name: Dict[str, str] = {}
        self._name_to_token: Dict[str, str] = {}
        self._build_options_from_cfg(cfg)

    def _build_options_from_cfg(self, cfg: dict) -> None:
        modes = cfg.get("supportedModes") or []
        tokens = []
        for m in modes:
            if isinstance(m, str):
                tokens.append(m)
            elif isinstance(m, dict) and "token" in m:
                tokens.append(str(m["token"]))
        self._token_to_name = {t: _pretty(t) for t in tokens}
        self._name_to_token = {v: k for k, v in self._token_to_name.items()}
        self._attr_options = list(self._name_to_token.keys())

    def _refresh_options_from_snapshot(self) -> None:
        """Update options from live WS snapshot (overrides coordinator config)."""
        snap = _snapshot_for(self.hass, self._entry, self._device_id)
        svc = (snap.get("services") or {}).get(self._service_id) or {}
        cfg = svc.get("config") or {}
        modes = cfg.get("supportedModes") or []
        if not modes:
            return
        tokens = []
        for m in modes:
            if isinstance(m, str):
                tokens.append(m)
            elif isinstance(m, dict) and "token" in m:
                tokens.append(str(m["token"]))
        self._token_to_name = {t: _pretty(t) for t in tokens}
        self._name_to_token = {v: k for k, v in self._token_to_name.items()}
        self._attr_options = list(self._name_to_token.keys())

    @property
    def current_option(self) -> Optional[str]:
        snap = _snapshot_for(self.hass, self._entry, self._device_id)
        svc = (snap.get("services") or {}).get(self._service_id) or {}
        token = svc.get("mode")
        if token is None:
            return None
        return self._token_to_name.get(str(token)) or _pretty(str(token))

    @property
    def available(self) -> bool:
        snap = _snapshot_for(self.hass, self._entry, self._device_id)
        svc = (snap.get("services") or {}).get(self._service_id) or {}
        if svc.get("disabled"):
            return False
        dev_data = _dev_payload(self.hass, self._entry, self._device_id)
        return (dev_data.get("presence") or {}).get("presence") == "ONLINE"

    @property
    def device_info(self):
        return _device_info_for(self.hass, self._entry, self._device_id)

    async def async_select_option(self, option: str) -> None:
        token = self._name_to_token.get(option) or (option if "." in option else None)
        if self._client and token:
            await self._client.async_set_mode(self._device_id, self._service_id, token)
        # If this is the temperatureunits select, update the temp_unit_cache
        # immediately so all temperature entities re-render with the new unit
        # without waiting for the WS confirmation round-trip.
        if "temperatureunits" in (self._dom or "").lower():
            # Must access hass.data directly (not via `or {}`) to actually persist
            domain_data = self.hass.data.setdefault(DOMAIN, {})
            entry_data = domain_data.setdefault(self._entry.entry_id, {})
            cache = entry_data.setdefault("temp_unit_cache", {})
            cache[self._device_id] = "fahrenheit" in (token or "").lower()
            async_dispatcher_send(
                self.hass,
                SIGNAL_DEVICE_UPDATED.format(device_id=self._device_id),
            )
        self.schedule_update_ha_state()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_DEVICE_UPDATED.format(device_id=self._device_id),
                self._signal_update,
            )
        )
        self._signal_update()

    @callback
    def _signal_update(self) -> None:
        self._refresh_options_from_snapshot()
        self.async_write_ha_state()


# ---------------------------------------------------------------------------
class SmartHQSidekickSettingSelect(SmartHQModeSelect):
    """Sound/brightness/units control with no invented options or command tokens."""

    def __init__(self, *args, service, label_info):
        super().__init__(*args)
        self._service = service
        self._label_info = label_info
        self._attr_name, _, self._attr_icon = label_info
        self._attr_entity_category = EntityCategory.CONFIG

    @property
    def extra_state_attributes(self):
        return {"sidekick_device_id": self._device_id, "sidekick_role": self._label_info[1]}

    async def async_select_option(self, option):
        self._refresh_options_from_snapshot()
        if option not in self._name_to_token:
            raise HomeAssistantError("Select an option advertised by the device.")
        bucket = _bucket(self.hass, self._entry)
        api = bucket.get("api")
        if not api:
            raise HomeAssistantError("SmartHQ cloud client is unavailable.")
        item = await api.async_get_device_item(self._device_id)
        svc = next((s for s in item.get("services", []) if (s.get("serviceId") or s.get("id")) == self._service_id), None)
        token = self._name_to_token[option]
        try:
            command = mode_setting_command(svc, item, token)
        except ValueError as err:
            raise HomeAssistantError(str(err)) from err
        response = await api.async_send_command(
            device_id=self._device_id, service_type=svc["serviceType"],
            domain_type=svc["domainType"], service_device_type=svc["serviceDeviceType"],
            command=command,
        )
        if isinstance(response, dict) and response.get("success") is False:
            raise HomeAssistantError("SmartHQ rejected the setting command.")
        # Wait for confirmed cloud state; do not optimistically display success.


# ---------------------------------------------------------------------------
# Temperature offset select (small stepped range)
# ---------------------------------------------------------------------------

class SmartHQTemperatureSetpointSelect(SelectEntity):
    """Select entity for writable temperature services with a small integer range.

    Instead of a free-form number input, this entity exposes every integer
    degree (°F or °C depending on the device's temperatureunits setting) as a
    selectable option.  The API always receives/stores Fahrenheit.

    Reads state from WS snapshot first, then coordinator.data (for devices
    with no real-time WS updates such as Refrigerators).
    """

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_icon = "mdi:thermometer"

    def __init__(self, hass, entry, client, device_id, service_id,
                 dev_name, label, min_f: float, max_f: float, unique_id):
        self.hass = hass
        self._entry = entry
        self._client = client
        self._device_id = device_id
        self._service_id = service_id
        self._min_f = min_f
        self._max_f = max_f
        self._attr_unique_id = unique_id
        self._attr_name = f"{label}"
        self._attr_entity_category = EntityCategory.CONFIG

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _is_f(self) -> bool:
        from .sensor import _device_temp_is_f
        return _device_temp_is_f(self.hass, self._entry, self._device_id)

    def _f_to_display(self, f: float) -> int:
        if self._is_f():
            return round(f)
        return round((f - 32) * 5 / 9)

    def _display_to_f(self, v: int) -> int:
        # Always send a whole-degree Fahrenheit value — the API/appliance
        # firmware expects an integer (e.g. 150), not a converted decimal
        # (e.g. 134.6), which the device silently ignores.
        if self._is_f():
            return v
        return round(v * 9 / 5 + 32)

    def _display_min(self) -> int:
        return self._f_to_display(self._min_f)

    def _display_max(self) -> int:
        return self._f_to_display(self._max_f)

    def _get_state(self) -> dict:
        """WS snapshot first, then coordinator.data fallback."""
        snap = _snapshot_for(self.hass, self._entry, self._device_id)
        ws_st = (snap.get("services") or {}).get(self._service_id) or {}
        if ws_st and "fahrenheit" in ws_st:
            return ws_st
        # coordinator.data fallback (e.g. Refrigerator has no WS updates)
        bucket = _bucket(self.hass, self._entry)
        coordinator = bucket.get("coordinator")
        if coordinator and coordinator.data:
            dev_data = coordinator.data.get(self._device_id) or {}
            for svc in (dev_data.get("item") or {}).get("services") or []:
                if isinstance(svc, dict):
                    sid = svc.get("id") or svc.get("serviceId") or ""
                    if sid == self._service_id:
                        return svc.get("state") or {}
        return ws_st

    # ------------------------------------------------------------------
    # SelectEntity properties
    # ------------------------------------------------------------------
    @property
    def options(self) -> list[str]:
        lo, hi = self._display_min(), self._display_max()
        unit = "°F" if self._is_f() else "°C"
        step = 1 if lo <= hi else -1
        return [f"{v}{unit}" for v in range(lo, hi + step, step)]

    @property
    def current_option(self) -> Optional[str]:
        st = self._get_state()
        raw = st.get("fahrenheit")
        if raw is None:
            return None
        display = self._f_to_display(float(raw))
        unit = "°F" if self._is_f() else "°C"
        opt = f"{display}{unit}"
        return opt if opt in self.options else None

    @property
    def available(self) -> bool:
        st = self._get_state()
        if st.get("disabled", False):
            return False
        return "fahrenheit" in st

    @property
    def device_info(self):
        return _device_info_for(self.hass, self._entry, self._device_id)

    async def async_select_option(self, option: str) -> None:
        unit = "°F" if self._is_f() else "°C"
        try:
            v = int(option.replace(unit, "").strip())
        except ValueError:
            return
        f_val = self._display_to_f(v)
        if self._client:
            snap = _snapshot_for(self.hass, self._entry, self._device_id)
            svc_dict = (snap.get("services") or {}).get(self._service_id) or {}
            await self._client.async_send_service_command(
                device_id=self._device_id,
                service=svc_dict,
                command_type=CMD_TEMPERATURE_SET,
                command_params={"fahrenheit": f_val},
            )
        self.schedule_update_ha_state()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_DEVICE_UPDATED.format(device_id=self._device_id),
                self._signal_update,
            )
        )
        self._signal_update()

    @callback
    def _signal_update(self) -> None:
        self.async_write_ha_state()
