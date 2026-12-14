"""Initial load of the account's Sourdough Sidekicks."""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import SmartHQApi
from .errors import SmartHQError, describe_error, is_auth_error
from .const import DOMAIN
from .sidekick import SIDEKICK_DEVICE_TYPE, is_sidekick

_LOGGER = logging.getLogger(__name__)


class SmartHQCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Loads each Sidekick once at setup; the WebSocket keeps it live afterwards."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, api: SmartHQApi) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=None,
        )
        self.api = api

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            return await self._load()
        except SmartHQError as err:
            if is_auth_error(err):
                raise ConfigEntryAuthFailed("SmartHQ rejected the account credentials") from err
            raise UpdateFailed(f"SmartHQ request failed: {err}") from err

    async def _load(self) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for dev in await self.api.async_list_devices():
            did = str(dev.get("id") or dev.get("deviceId") or "")
            if not did:
                continue
            # Only the Sourdough Sidekick is supported; other SmartHQ
            # appliances on the account are ignored.
            listed_type = dev.get("deviceType")
            if listed_type and listed_type != SIDEKICK_DEVICE_TYPE:
                _LOGGER.debug("Skipping non-Sidekick SmartHQ device %s (%s)", did[:8], listed_type)
                continue

            item = await self.api.async_get_device_item(did)
            if not is_sidekick(item):
                _LOGGER.debug("Skipping non-Sidekick SmartHQ device %s", did[:8])
                continue
            settings = await self.api.get_device_settings(did)
            try:
                presence = await self.api.async_get_presence(did)
            except SmartHQError as err:
                _LOGGER.debug("Presence unavailable for %s: %s", did[:8], describe_error(err))
                presence = {}

            result[did] = {
                "info": {
                    "id": did,
                    "nickname": dev.get("nickname") or dev.get("name"),
                    "model": dev.get("model"),
                    "deviceType": dev.get("deviceType"),
                    "firmwareRevision": dev.get("firmwareRevision"),
                },
                "item": item,
                "settings": settings,
                "presence": presence,
            }
            _LOGGER.debug(
                "Loaded Sidekick %s: services=%d settings=%d",
                did[:8], len(item.get("services", [])), len(settings),
            )
        return result
