"""The config flow."""
from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_NAME
from homeassistant.core import callback

from ..const import (
    CONF_HEAT_SOURCE,
    CONF_NIGHT_MODE,
    NIGHT_ECONOMY,
    SOURCE_HEAT_PUMP,
    DEFAULT_NAME,
    DOMAIN,
    default_options,
)
from .pages import PAGES, _HeatingSteps
from .options import DegreeDealerOptionsFlow


class DegreeDealerConfigFlow(_HeatingSteps, ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._options = default_options()
        self._pages = list(PAGES[1:])
        self._room_queue = []
        self._rooms = []
        self._title = DEFAULT_NAME

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return DegreeDealerOptionsFlow()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            self._title = user_input[CONF_NAME]
            return await self.async_step_plant()  # then every other page (PAGES)
        schema = vol.Schema({vol.Required(CONF_NAME, default=DEFAULT_NAME): str})
        return self.async_show_form(step_id="user", data_schema=schema)

    async def _async_finish(self) -> ConfigFlowResult:
        if self._options[CONF_HEAT_SOURCE] == SOURCE_HEAT_PUMP:
            # a deep setback seldom pays with a heat pump: only as deep as it does
            self._options[CONF_NIGHT_MODE] = NIGHT_ECONOMY
        return self.async_create_entry(title=self._title, data={}, options=self._options)
