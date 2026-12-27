"""When the holiday ends: the house is warm again by then."""
from __future__ import annotations

from datetime import datetime

from homeassistant.components.datetime import DateTimeEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import DegreeDealerConfigEntry
from .controller import has_thermostats
from .entity import DegreeDealerEntity

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: DegreeDealerConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    if has_thermostats(entry.runtime_data.options):
        async_add_entities([HolidayEnd(entry.runtime_data)])


class HolidayEnd(DegreeDealerEntity, DateTimeEntity):
    def __init__(self, coordinator) -> None:  # type: ignore[no-untyped-def]
        super().__init__(coordinator, "holiday_end")

    @property
    def native_value(self) -> datetime | None:
        return self.coordinator.control.holiday_end

    async def async_set_value(self, value: datetime) -> None:
        await self.coordinator.control.async_set_holiday_end(value)
