"""The options flow."""
from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigFlowResult, OptionsFlow

from ..const import (
    CONF_HEATERS,
    CONF_ROOMS,
    ROOM_AREA,
    ROOM_CONTROL,
    ROOM_ENTITY_KEYS,
    ROOM_EXCLUDE,
    ROOM_HEATER,
    default_options,
)
from .pages import PAGES, _HeatingSteps


def _merge_rooms(before: list[dict[str, Any]], chosen: list[dict[str, Any]], current: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The rooms chosen, with each setting not changed in the flow as it is now."""
    defaults = {ROOM_CONTROL: True, ROOM_EXCLUDE: False, **{key: [] for key in ROOM_ENTITY_KEYS}}

    def value(room: dict[str, Any], key: str) -> Any:
        return room.get(key, defaults.get(key))

    old, now = ({room[ROOM_AREA]: room for room in rooms} for rooms in (before, current))
    merged = []
    for room in chosen:
        area_id = room[ROOM_AREA]
        if area_id in old and area_id in now:
            keys = room.keys() | old[area_id].keys() | now[area_id].keys()
            room = {key: value(now[area_id] if value(room, key) == value(old[area_id], key) else room, key) for key in keys}
            room = {key: item for key, item in room.items() if item is not None}
        merged.append(room)
    return merged


class DegreeDealerOptionsFlow(_HeatingSteps, OptionsFlow):
    """A menu of the pages: the one chosen (and what a change on it needs) is shown and saved."""

    def __init__(self) -> None:
        self._pages = []
        self._room_queue = []
        self._rooms = []

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        self._options = {**default_options(), **self.config_entry.options}
        self._before = dict(self._options)
        # a menu option is the step of its page, "all" goes through every page as when the entry was added
        return self.async_show_menu(step_id="init", menu_options=[*PAGES, "all"])

    async def async_step_all(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        self._pages = list(PAGES)
        return await self._async_next_page()

    async def _async_finish(self) -> ConfigFlowResult:
        # only what was changed here: a setting changed on the dashboard meanwhile stays
        data = {**default_options(), **self.config_entry.options}
        for key in self._before.keys() | self._options.keys():
            if self._options.get(key) == self._before.get(key):
                continue
            if key == CONF_ROOMS:
                data[key] = _merge_rooms(self._before.get(key, []), self._options[key], data.get(key, []))
            elif key in self._options:
                data[key] = self._options[key]
            else:
                data.pop(key, None)
        if not any(room.get(ROOM_HEATER) for room in data[CONF_ROOMS]):
            data[CONF_HEATERS] = False  # one chosen later is not switched on before that is turned on again
        return self.async_create_entry(data=data)
