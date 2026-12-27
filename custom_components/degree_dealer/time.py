"""When the night starts and ends."""
from __future__ import annotations

from datetime import time

from homeassistant.components.time import TimeEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import DegreeDealerConfigEntry
from .const import CONF_NIGHT_END, CONF_NIGHT_START
from .entity import DegreeDealerSettingEntity

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: DegreeDealerConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    async_add_entities(SettingTime(entry.runtime_data, key) for key in (CONF_NIGHT_START, CONF_NIGHT_END))


class SettingTime(DegreeDealerSettingEntity, TimeEntity):
    @property
    def native_value(self) -> time:
        return time.fromisoformat(self.setting)

    async def async_set_value(self, value: time) -> None:
        await self._async_set_setting(value.strftime("%H:%M:%S"))
