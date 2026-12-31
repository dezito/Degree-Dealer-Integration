"""Switches: control the thermostats, the room regulation, let the night setback try depths, and the rooms' settings."""
from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import DegreeDealerConfigEntry
from .const import (
    CONF_BOILER,
    CONF_BOILER_CONTROL,
    CONF_PLANT_CONTROL,
    CONF_COLD_SNAP,
    CONF_DROP_LOWERS,
    CONF_EARLY_STOP,
    CONF_EXERCISE,
    CONF_HEATER_HOLD,
    CONF_HEATERS,
    CONF_LEARN_RETURN,
    CONF_NOTIFY_PROBLEMS,
    CONF_PREHEAT,
    CONF_REGULATION,
    CONF_ROOMS,
    CONF_SUMMER_STOP,
    CONF_WEEKLY_REPORT,
    DOMAIN,
    ROOM_AREA,
    ROOM_CLIMATES,
    ROOM_CONTROL,
    ROOM_EXCLUDE,
    ROOM_VALVE_CONTROL,
)
from .controller import controlled_rooms, has_thermostats
from .heater_control import heater_rooms
from .plant_control import plant_entity
from .valves import room_valves
from .entity import DegreeDealerAdminEntity, DegreeDealerRoomEntity, DegreeDealerRoomSettingEntity, DegreeDealerSettingEntity

# the options that are on or off, for the control and for the messages
CONTROL_SWITCHES = (CONF_REGULATION, CONF_PREHEAT, CONF_EARLY_STOP, CONF_LEARN_RETURN, CONF_SUMMER_STOP, CONF_DROP_LOWERS, CONF_EXERCISE)
MESSAGE_SWITCHES = (CONF_NOTIFY_PROBLEMS, CONF_WEEKLY_REPORT)

# the entities read the coordinator's data and change only the integration's own settings
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: DegreeDealerConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    async_add_entities([ExploreSetbackSwitch(coordinator), SettingSwitch(coordinator, CONF_COLD_SNAP), *(SettingSwitch(coordinator, key) for key in MESSAGE_SWITCHES)])
    async_add_entities(
        RoomSettingSwitch(coordinator, room[ROOM_AREA], key, default)
        for room in coordinator.options[CONF_ROOMS]
        for key, default in ((ROOM_CONTROL, True), (ROOM_EXCLUDE, False))
        if key == ROOM_EXCLUDE or room.get(ROOM_CLIMATES)
    )
    if has_thermostats(coordinator.options):
        async_add_entities([ControlThermostatsSwitch(coordinator), *(SettingSwitch(coordinator, key) for key in CONTROL_SWITCHES)])
    if heater_rooms(coordinator.options):
        async_add_entities(SettingSwitch(coordinator, key) for key in (CONF_HEATERS, CONF_HEATER_HOLD))
    async_add_entities(
        BoostSwitch(coordinator, room[ROOM_AREA]) for room in controlled_rooms(coordinator.options)
    )
    if plant_entity(coordinator.options):
        async_add_entities([PlantControlSwitch(coordinator, CONF_PLANT_CONTROL)])
    if coordinator.options.get(CONF_BOILER):
        async_add_entities([BoilerControlSwitch(coordinator, CONF_BOILER_CONTROL)])
    async_add_entities(ValveControlSwitch(coordinator, room[ROOM_AREA]) for room in controlled_rooms(coordinator.options) if room_valves(room))


class ExploreSetbackSwitch(DegreeDealerAdminEntity, SwitchEntity):
    """Try setbacks of 1, 2 and 3 K, a few nights each, before the model picks the depth. Turned off by the coordinator
    when a night is recorded and nothing is left to try (coordinator._end_tests)."""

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


class SettingSwitch(DegreeDealerSettingEntity, SwitchEntity):
    """An option that is on or off."""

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


class ValveControlSwitch(RoomSettingSwitch):
    """Whether Degree Dealer sets the opening of the room's valves itself (valves.py). Off until an administrator turns it on."""

    def __init__(self, coordinator, area_id: str) -> None:  # type: ignore[no-untyped-def]
        super().__init__(coordinator, area_id, ROOM_VALVE_CONTROL, False)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        room, enabled = self.room, self.controller.enabled
        return {
            "active": enabled and room.valve_driven,
            "opening": room.valve_opening if enabled and room.valve_driven else None,
            "reason": room.valve_reason if enabled else "control_off",
        }


class BoostSwitch(DegreeDealerRoomEntity, SwitchEntity):
    """Extra heat for a while; it turns itself off."""

    def __init__(self, coordinator, area_id: str) -> None:  # type: ignore[no-untyped-def]
        super().__init__(coordinator, area_id, "boost")

    @property
    def is_on(self) -> bool:
        return self.room.boost is not None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"until": self.room.boost_until}

    async def async_turn_on(self, **kwargs: Any) -> None:
        if not self.controller.enabled:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="control_off")
        if not self.room.enabled:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="room_off")
        await self.controller.async_set_boost(self.area_id, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.controller.async_set_boost(self.area_id, False)


class PlantControlSwitch(SettingSwitch):
    """Whether the advice is written to the heating controller (plant_control.py). Off until an administrator turns it on."""

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        state = self.coordinator.control.plant.plant
        return {
            "active": bool(self.is_on and state.sent is not None),
            "sent": state.sent if self.is_on else None,
            "original": state.before if self.is_on else None,
            "reason": state.reason if self.is_on else "off",
            "paused_until": state.pause_until if self.is_on else None,
        }


class BoilerControlSwitch(SettingSwitch):
    """Whether the boiler's relay follows the rooms' need. Off until an administrator turns it on."""

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        state, names = self.coordinator.control.plant.boiler, ar.async_get(self.hass)
        rooms = [area.name if (area := names.async_get_area(area_id)) else area_id for area_id in state.rooms]
        return {"heating": state.on if self.is_on else None, "reason": state.reason if self.is_on else "off", "rooms": rooms if self.is_on else []}
