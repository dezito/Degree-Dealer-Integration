"""Switch that lets the night setback try depths (applied by the owner's automation)."""
from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import DegreeDealerConfigEntry
from .entity import DegreeDealerAdminEntity

# the entities read the coordinator's data and change only the integration's own settings
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: DegreeDealerConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    async_add_entities([ExploreSetbackSwitch(entry.runtime_data)])


class ExploreSetbackSwitch(DegreeDealerAdminEntity, SwitchEntity):
    """Try setbacks of 1, 2 and 3 K, a few nights each, before the model picks the depth."""

    def __init__(self, coordinator) -> None:  # type: ignore[no-untyped-def]
        super().__init__(coordinator, "explore_setback")

    @property
    def is_on(self) -> bool:
        return self.coordinator.learner.exploring

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_require_admin()
        await self.coordinator.async_set_exploring(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_require_admin()
        await self.coordinator.async_set_exploring(False)
