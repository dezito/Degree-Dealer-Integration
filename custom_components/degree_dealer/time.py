"""When the night starts and ends, for each weekday."""
from __future__ import annotations

from datetime import time

from homeassistant.components.time import TimeEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import DegreeDealerConfigEntry
from .const import NIGHT_KEYS, WEEKDAYS, night_times
from .entity import DegreeDealerSettingEntity

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: DegreeDealerConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    async_add_entities(SettingTime(entry.runtime_data, key) for key in NIGHT_KEYS)


class SettingTime(DegreeDealerSettingEntity, TimeEntity):
    @property
    def native_value(self) -> time:
        starts, ends = night_times(self.coordinator.options)
        key, _, day = self._attr_translation_key.rpartition("_")  # night_start_monday
        return (starts if key == "night_start" else ends)[WEEKDAYS.index(day)]

    async def async_set_value(self, value: time) -> None:
        await self._async_set_setting(value.strftime("%H:%M:%S"))
