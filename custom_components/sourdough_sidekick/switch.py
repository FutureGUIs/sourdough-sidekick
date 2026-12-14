"""Switch platform: the Sidekick's SmartHQ notification settings (crock full, crock removed, ...)."""
from __future__ import annotations

import logging

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import EntityCategory

from .errors import SmartHQError
from .dispatcher import SIGNAL_DEVICE_UPDATED
from .entity import bucket, device_info_for, device_name, store
from .service_registry import make_unique_id
from .sidekick import is_sidekick

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass, entry, async_add_entities):
    """Set up the Sidekick's SmartHQ notification-setting switches."""
    data = bucket(hass, entry)
    coordinator = data.get("coordinator")
    api = data.get("api")
    entities: list[SwitchEntity] = []
    for device_id, device_item in ((coordinator.data or {}) if coordinator else {}).items():
        if not is_sidekick(device_item.get("item") or {}):
            continue
        dev_name = device_name(device_item.get("info") or {})
        for setting in device_item.get("settings") or []:
            if not isinstance(setting, dict) or setting.get("type") != "BOOLEAN":
                continue
            rule_id = setting.get("id") or ""
            if not rule_id:
                continue
            title = setting.get("title") or setting.get("name") or rule_id
            if title.lower().startswith(dev_name.lower() + " "):
                title = title[len(dev_name) + 1:]
            if title == title.upper():
                title = title.title()
            entities.append(SmartHQSettingSwitch(
                hass=hass, entry=entry, api=api,
                device_id=device_id, rule_id=rule_id, title=title,
                description=setting.get("description") or "",
                initial_value=bool(setting.get("current", False)),
                unique_id=make_unique_id(device_id, rule_id, "setting"),
            ))
    async_add_entities(entities)


def _icon_for_setting(title: str) -> str:
    t = title.lower()
    if "crock" in t:
        return "mdi:pot"
    if "complete" in t or "ready" in t or "goal" in t:
        return "mdi:check-circle-outline"
    if "feed" in t:
        return "mdi:bread-slice-outline"
    if "software" in t or "update" in t:
        return "mdi:update"
    return "mdi:bell-outline"


class SmartHQSettingSwitch(SwitchEntity):
    """A SmartHQ notification setting (BOOLEAN rule) for the Sidekick.

    State comes from the store's settings list, refreshed every 10 minutes
    and by WebSocket setting pushes. Changes go to the SmartHQ REST API,
    which currently rejects them server-side (see api.async_set_setting).
    """

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self, hass, entry, api,
        device_id: str, rule_id: str, title: str, description: str,
        initial_value: bool, unique_id: str,
    ):
        self.hass = hass
        self._entry = entry
        self._api = api
        self._device_id = device_id
        self._rule_id = rule_id
        self._title = title
        self._attr_name = f"{title} notification"
        self._attr_unique_id = unique_id
        self._attr_icon = _icon_for_setting(title)
        self._attr_extra_state_attributes = {"description": description} if description else {}
        self._current: bool = initial_value

    def _setting(self) -> dict | None:
        settings = (store(self.hass, self._entry).get(self._device_id) or {}).get("settings") or []
        return next(
            (s for s in settings if isinstance(s, dict) and s.get("id") == self._rule_id), None
        )

    @property
    def is_on(self) -> bool:
        setting = self._setting()
        return bool(setting.get("current", self._current)) if setting else self._current

    @property
    def device_info(self):
        return device_info_for(self.hass, self._entry, self._device_id)

    async def async_added_to_hass(self):
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_DEVICE_UPDATED.format(device_id=self._device_id),
                self._signal_update,
            )
        )

    @callback
    def _signal_update(self):
        self.async_write_ha_state()

    async def async_turn_on(self, **kwargs):
        await self._async_set(True)

    async def async_turn_off(self, **kwargs):
        await self._async_set(False)

    async def _async_set(self, value: bool) -> None:
        try:
            await self._api.async_set_setting(self._device_id, self._rule_id, value)
        except SmartHQError as err:
            if err.status is not None and err.status >= 500:
                raise HomeAssistantError(
                    "SmartHQ's cloud currently can't change notification settings; "
                    "use the SmartHQ app to change this one."
                ) from err
            detail = f" (HTTP {err.status})" if err.status else ""
            raise HomeAssistantError(
                f"SmartHQ did not accept the {self._title} notification change{detail}"
            ) from err
        self._current = value
        setting = self._setting()
        if setting is not None:
            setting["current"] = value
        self.async_write_ha_state()
