"""The house mode (automatic, home, away or holiday), and the settings that are a choice."""
from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import DegreeDealerConfigEntry
from .const import CONF_CONTROL_MODE, CONF_PRESENCE, CONF_RECOVERY_MODE, CONTROL_MODES, ROOM_AREA, ROOM_SCHEDULE
from .control import HOUSE_MODES, RECOVERY_MODES
from .controller import controlled_rooms, has_thermostats
from .entity import DegreeDealerEntity, DegreeDealerRoomSettingEntity, DegreeDealerSettingEntity

PARALLEL_UPDATES = 0

NONE = "none"


async def async_setup_entry(
    hass: HomeAssistant, entry: DegreeDealerConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    async_add_entities([SettingSelect(coordinator, CONF_CONTROL_MODE, CONTROL_MODES)])
    if has_thermostats(coordinator.options):
        async_add_entities(
            [
                HouseModeSelect(coordinator),
                SettingSelect(coordinator, CONF_RECOVERY_MODE, RECOVERY_MODES),
                PresenceSelect(coordinator, CONF_PRESENCE),
                *(ScheduleSelect(coordinator, room[ROOM_AREA], ROOM_SCHEDULE) for room in controlled_rooms(coordinator.options)),
            ]
        )


class HouseModeSelect(DegreeDealerEntity, SelectEntity):
    _attr_options = list(HOUSE_MODES)

    def __init__(self, coordinator) -> None:  # type: ignore[no-untyped-def]
        super().__init__(coordinator, "house_mode")

    @property
    def current_option(self) -> str:
        return self.coordinator.control.mode

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.control.async_set_mode(option)


class SettingSelect(DegreeDealerSettingEntity, SelectEntity):
    def __init__(self, coordinator, key: str, options: tuple[str, ...]) -> None:  # type: ignore[no-untyped-def]
        super().__init__(coordinator, key)
        self._attr_options = list(options)

    @property
    def current_option(self) -> str:
        return self.setting

    async def async_select_option(self, option: str) -> None:
        await self._async_set_setting(option)


class _EntityChoice(SelectEntity):
    """Choose one of the entities there are, or none. The options are entity ids: names need not be unique."""

    _domains: tuple[str, ...]

    @property
    def options(self) -> list[str]:
        found = set(self.hass.states.async_entity_ids(self._domains))
        if self.setting:  # type: ignore[attr-defined]
            found.add(self.setting)  # type: ignore[attr-defined]
        return [NONE, *sorted(found)]

    @property
    def current_option(self) -> str:
        return self.setting or NONE  # type: ignore[attr-defined]

    async def async_select_option(self, option: str) -> None:
        await self._async_set_setting(None if option == NONE else option)  # type: ignore[attr-defined]


class PresenceSelect(DegreeDealerSettingEntity, _EntityChoice):
    # binary sensors and helpers can be chosen under Configure: here they would hide the persons
    _domains = ("person", "group", "zone")


class ScheduleSelect(DegreeDealerRoomSettingEntity, _EntityChoice):
    _domains = ("schedule",)
