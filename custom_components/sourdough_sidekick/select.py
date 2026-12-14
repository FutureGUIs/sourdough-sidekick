"""Select platform: the Sidekick's display brightness, tone volume,
temperature units and temperature offset.

Entities come from the device's advertised services; live state is read from
the WebSocket snapshot store.
"""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from .errors import SmartHQError
from .dispatcher import SIGNAL_DEVICE_UPDATED
from .entity import bucket, dev_payload, device_info_for, snapshot_for
from .service_registry import (
    CMD_MODE_SET,
    CMD_TEMPERATURE_SET,
    MODE_SERVICE,
    TEMPERATURE_SERVICE,
    make_unique_id,
)
from .sidekick import (
    is_sidekick,
    mode_setting_command,
    offset_to_display,
    offset_to_fahrenheit,
    setting_label,
)

_LOGGER = logging.getLogger(__name__)


def _pretty(tok: str) -> str:
    """Convert a SmartHQ token tail to a human-readable name."""
    return tok.split(".")[-1].replace("_", " ").replace("-", " ").title()


def _mode_tokens(cfg: dict[str, Any]) -> list[str]:
    tokens = []
    for mode in cfg.get("supportedModes") or []:
        if isinstance(mode, str):
            tokens.append(mode)
        elif isinstance(mode, dict) and "token" in mode:
            tokens.append(str(mode["token"]))
    return tokens


def device_uses_fahrenheit(hass, entry, device_id: str) -> bool:
    """The Sidekick's own temperature-unit setting (defaults to Fahrenheit)."""
    services = (snapshot_for(hass, entry, device_id).get("services") or {}).values()
    for state in services:
        if isinstance(state, dict) and "temperatureunits" in str(state.get("domainType") or "").lower():
            return "celsius" not in str(state.get("mode") or "").lower()
    return True


async def async_setup_entry(hass, entry, async_add_entities):
    """Set up the Sidekick's setting selects (brightness, volume, units) and temperature offset."""
    data = bucket(hass, entry)
    coordinator = data.get("coordinator")
    client = data.get("client")
    entities: list[SelectEntity] = []
    for device_id, device_item in ((coordinator.data or {}) if coordinator else {}).items():
        item = device_item.get("item") or {}
        if not is_sidekick(item):
            continue
        for svc in item.get("services") or []:
            if not isinstance(svc, dict):
                continue
            stype = svc.get("serviceType") or ""
            dom = svc.get("domainType") or ""
            service_id = svc.get("id") or svc.get("serviceId") or ""
            cmds = svc.get("supportedCommands") or []
            cfg = svc.get("config") or {}

            if stype == TEMPERATURE_SERVICE and CMD_TEMPERATURE_SET in cmds and dom.endswith(".offset"):
                min_f = float(cfg.get("fahrenheitMinimum") or cfg.get("fahrenheitMin") or -10)
                max_f = float(cfg.get("fahrenheitMaximum") or cfg.get("fahrenheitMax") or 10)
                entities.append(SmartHQTemperatureSetpointSelect(
                    hass, entry, client, device_id, service_id, min_f, max_f,
                    make_unique_id(device_id, service_id, "temp_setpoint_select"),
                ))
            elif stype == MODE_SERVICE and CMD_MODE_SET in cmds:
                label_info = setting_label(dom, cfg)
                if not label_info or not _mode_tokens(cfg):
                    continue
                entities.append(SmartHQSidekickSettingSelect(
                    hass, entry, device_id, service_id, cfg, label_info,
                    make_unique_id(device_id, service_id, "mode_select"),
                ))
    async_add_entities(entities)


class _SidekickSelect(SelectEntity):
    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, hass, entry, device_id: str, service_id: str, unique_id: str) -> None:
        self.hass = hass
        self._entry = entry
        self._device_id = device_id
        self._service_id = service_id
        self._attr_unique_id = unique_id

    def _state(self) -> dict[str, Any]:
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


class SmartHQSidekickSettingSelect(_SidekickSelect):
    """Brightness, tone volume or temperature unit: only device-advertised options."""

    def __init__(self, hass, entry, device_id, service_id, cfg, label_info, unique_id) -> None:
        super().__init__(hass, entry, device_id, service_id, unique_id)
        self._attr_name, self._role, self._attr_icon = label_info
        self._tokens = _mode_tokens(cfg)

    def _current_tokens(self) -> list[str]:
        # A pushed config (if any) overrides the one loaded at setup.
        return _mode_tokens(self._state().get("config") or {}) or self._tokens

    @property
    def options(self) -> list[str]:
        return [_pretty(t) for t in self._current_tokens()]

    @property
    def current_option(self) -> str | None:
        token = self._state().get("mode")
        return _pretty(str(token)) if token is not None else None

    @property
    def available(self) -> bool:
        if self._state().get("disabled"):
            return False
        presence = dev_payload(self.hass, self._entry, self._device_id).get("presence") or {}
        return presence.get("presence") == "ONLINE"

    @property
    def extra_state_attributes(self):
        return {"sidekick_device_id": self._device_id, "sidekick_role": self._role}

    async def async_select_option(self, option: str) -> None:
        token = next((t for t in self._current_tokens() if _pretty(t) == option), None)
        if token is None:
            raise HomeAssistantError("Select an option advertised by the device.")
        api = bucket(self.hass, self._entry).get("api")
        if not api:
            raise HomeAssistantError("SmartHQ cloud client is unavailable.")
        try:
            # Validate against the device's current state, not the cached copy.
            item = await api.async_get_device_item(self._device_id)
            svc = next(
                (s for s in item.get("services", [])
                 if (s.get("serviceId") or s.get("id")) == self._service_id),
                None,
            )
            command = mode_setting_command(svc, item, token)
            response = await api.async_send_command(
                device_id=self._device_id, service_type=svc["serviceType"],
                domain_type=svc["domainType"], service_device_type=svc["serviceDeviceType"],
                command=command,
            )
        except ValueError as err:
            raise HomeAssistantError(str(err)) from err
        except SmartHQError as err:
            raise HomeAssistantError(f"SmartHQ did not accept the setting change ({err.status or 'error'})") from err
        if isinstance(response, dict) and response.get("success") is False:
            raise HomeAssistantError("SmartHQ rejected the setting command.")
        # The new value is shown once the cloud confirms it (WebSocket push).


class SmartHQTemperatureSetpointSelect(_SidekickSelect):
    """Temperature offset as whole degrees, in the Sidekick's own unit.

    SmartHQ stores the offset in Fahrenheit degrees. It is a temperature
    difference, so Celsius is F x 5/9 (no 32-degree shift).
    """

    _attr_icon = "mdi:thermometer"
    _attr_name = "Temperature Offset"

    def __init__(self, hass, entry, client, device_id, service_id, min_f: float, max_f: float, unique_id) -> None:
        super().__init__(hass, entry, device_id, service_id, unique_id)
        self._client = client
        self._min_f = min_f
        self._max_f = max_f

    def _is_f(self) -> bool:
        return device_uses_fahrenheit(self.hass, self._entry, self._device_id)

    def _unit(self) -> str:
        return "°F" if self._is_f() else "°C"

    def _to_display(self, delta_f: float) -> int:
        return offset_to_display(delta_f, self._is_f())

    def _to_f(self, value: int) -> int:
        return offset_to_fahrenheit(value, self._is_f())

    @property
    def options(self) -> list[str]:
        lo, hi = sorted((self._to_display(self._min_f), self._to_display(self._max_f)))
        unit = self._unit()
        return [f"{v}{unit}" for v in range(lo, hi + 1)]

    @property
    def current_option(self) -> str | None:
        raw = self._state().get("fahrenheit")
        if raw is None:
            return None
        try:
            option = f"{self._to_display(float(raw))}{self._unit()}"
        except (TypeError, ValueError):
            return None
        return option if option in self.options else None

    @property
    def available(self) -> bool:
        st = self._state()
        return not st.get("disabled", False) and "fahrenheit" in st

    async def async_select_option(self, option: str) -> None:
        try:
            value = int(option.removesuffix(self._unit()).strip())
        except ValueError as err:
            raise HomeAssistantError(f"Unknown temperature offset option: {option}") from err
        if not self._client:
            raise HomeAssistantError("SmartHQ cloud client is unavailable.")
        try:
            await self._client.async_send_service_command(
                device_id=self._device_id,
                service=self._state(),
                command_type=CMD_TEMPERATURE_SET,
                command_params={"fahrenheit": self._to_f(value)},
            )
        except ValueError as err:
            raise HomeAssistantError(str(err)) from err
        except SmartHQError as err:
            raise HomeAssistantError(f"SmartHQ did not accept the offset change ({err.status or 'error'})") from err
