"""Switches: control the thermostats, the room regulation, let the night setback try depths, and the rooms' settings."""
from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import DegreeDealerConfigEntry
from .const import CONF_REGULATION, CONF_ROOMS, ROOM_AREA, ROOM_CLIMATES, ROOM_CONTROL, ROOM_EXCLUDE
from .controller import has_thermostats
from .entity import DegreeDealerAdminEntity, DegreeDealerRoomSettingEntity, DegreeDealerSettingEntity

# the entities read the coordinator's data and change only the integration's own settings
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: DegreeDealerConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    async_add_entities([ExploreSetbackSwitch(coordinator)])
    async_add_entities(
        RoomSettingSwitch(coordinator, room[ROOM_AREA], key, default)
        for room in coordinator.options[CONF_ROOMS]
        for key, default in ((ROOM_CONTROL, True), (ROOM_EXCLUDE, False))
        if key == ROOM_EXCLUDE or room.get(ROOM_CLIMATES)
    )
    if has_thermostats(coordinator.options):
        async_add_entities([ControlThermostatsSwitch(coordinator), RegulationSwitch(coordinator)])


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


class ControlThermostatsSwitch(DegreeDealerAdminEntity, SwitchEntity):
    """Off until the owner turns it on: nothing is written to a thermostat before."""

    def __init__(self, coordinator) -> None:  # type: ignore[no-untyped-def]
        super().__init__(coordinator, "control_thermostats")

    @property
    def is_on(self) -> bool:
        return self.coordinator.control.enabled

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_require_admin()
        await self.coordinator.control.async_set_enabled(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_require_admin()
        await self.coordinator.control.async_set_enabled(False)


class RegulationSwitch(DegreeDealerSettingEntity, SwitchEntity):
    """Move the thermostats' setpoint so the room's own sensor reaches the target."""

    def __init__(self, coordinator) -> None:  # type: ignore[no-untyped-def]
        super().__init__(coordinator, CONF_REGULATION)

    @property
    def is_on(self) -> bool:
        return bool(self.setting)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_set_setting(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_set_setting(False)


class RoomSettingSwitch(DegreeDealerRoomSettingEntity, SwitchEntity):
    """Whether the room's thermostats are controlled, and whether the room is kept out of the advice."""

    def __init__(self, coordinator, area_id: str, key: str, default: bool) -> None:  # type: ignore[no-untyped-def]
        super().__init__(coordinator, area_id, key)
        if key == ROOM_CONTROL:
            self._attr_translation_key = "room_control"  # the house's own switch has the other
        self._default = default

    @property
    def is_on(self) -> bool:
        value = self.setting
        return self._default if value is None else bool(value)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_set_setting(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_set_setting(False)
