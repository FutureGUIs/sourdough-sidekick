# /config/custom_components/sourdough_sidekick/config_flow.py
from __future__ import annotations

import logging
from typing import Any, Dict

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.config_entries import SOURCE_REAUTH
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import config_entry_oauth2_flow

from .const import (
    DOMAIN,
    DEFAULT_OPTIONS,
    OPTION_SHOW_ALT_TEMPS,
)

_LOGGER = logging.getLogger(__name__)


class OAuth2FlowHandler(
    config_entry_oauth2_flow.AbstractOAuth2FlowHandler, domain=DOMAIN
):
    """Handle SmartHQ OAuth2 flow via Application Credentials."""

    DOMAIN = DOMAIN
    VERSION = 1

    @property
    def logger(self) -> logging.Logger:
        """Logger required by AbstractOAuth2FlowHandler."""
        return _LOGGER

    @staticmethod
    @config_entries.callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> "SmartHQOptionsFlowHandler":
        """Return the options flow handler."""
        return SmartHQOptionsFlowHandler(config_entry)

    async def async_step_reauth(
        self, entry_data: dict[str, Any]
    ) -> FlowResult:
        """Trigger re-authentication when the token is invalid or expired."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Show confirmation dialog before re-launching the OAuth flow."""
        if user_input is None:
            return self.async_show_form(step_id="reauth_confirm")
        return await self.async_step_user()

    async def async_oauth_create_entry(self, data: dict) -> FlowResult:
        """Create or update the config entry after OAuth finishes."""
        if self.source == SOURCE_REAUTH:
            # Update the existing entry with the new tokens and reload.
            return self.async_update_reload_and_abort(
                self._get_reauth_entry(),
                data_updates=data,
            )
        return self.async_create_entry(title="Sourdough Sidekick", data=data, options=DEFAULT_OPTIONS)


class SmartHQOptionsFlowHandler(config_entries.OptionsFlow):
    """Options for SmartHQ integration."""

    def __init__(self, entry: config_entries.ConfigEntry) -> None:
        self.entry = entry

    async def async_step_init(self, user_input: Dict[str, Any] | None = None) -> FlowResult:
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        opts = {**DEFAULT_OPTIONS, **(self.entry.options or {})}
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema({
                vol.Optional(OPTION_SHOW_ALT_TEMPS, default=opts[OPTION_SHOW_ALT_TEMPS]): bool,
            }),
        )
