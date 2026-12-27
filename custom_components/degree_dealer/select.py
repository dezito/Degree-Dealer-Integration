"""The house mode (automatic, home, away or holiday), and the settings that are a choice."""
from __future__ import annotations

from typing import Any

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import DegreeDealerConfigEntry
from .const import (
    CONF_CONTROL_MODE,
    CONF_HEAT_SOURCE,
    CONF_DAY_OFF_PLAN,
    CONF_DISTANCE,
    CONF_NIGHT_MODE,
    CONF_NOTIFY,
    CONF_OVERRIDE_MODE,
    CONF_RECOVERY_MODE,
    CONF_WORKDAY,
    CONF_BOILER,
    CONF_BOILER_FALLBACK,
    CONF_FUEL_PRICE,
    CONF_HEAT_PER_UNIT,
    CONF_RETURN,
    CONF_SUPPLY,
    CONTROL_MODES,
    CONTROL_RETURN,
    DOMAIN,
    SOURCE_DISTRICT,
    FALLBACKS,
    HEAT_SOURCES,
    DAY_OFF_PLANS,
    NIGHT_MODES,
)
from .control import HOUSE_MODES, OVERRIDE_MODES, RECOVERY_MODES
from .controller import has_thermostats
from .entity import DegreeDealerEntity, DegreeDealerSettingEntity
from .notifier import notify_targets

PARALLEL_UPDATES = 0

NONE = "none"


async def async_setup_entry(
    hass: HomeAssistant, entry: DegreeDealerConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    async_add_entities([HeatSourceSelect(coordinator, CONF_HEAT_SOURCE, HEAT_SOURCES), ControlModeSelect(coordinator, CONF_CONTROL_MODE, CONTROL_MODES), NotifySelect(coordinator, CONF_NOTIFY)])
    if coordinator.options.get(CONF_BOILER):
        async_add_entities([SettingSelect(coordinator, CONF_BOILER_FALLBACK, FALLBACKS)])
    if has_thermostats(coordinator.options):
        async_add_entities(
            [
                HouseModeSelect(coordinator),
                SettingSelect(coordinator, CONF_RECOVERY_MODE, RECOVERY_MODES),
                SettingSelect(coordinator, CONF_NIGHT_MODE, NIGHT_MODES),
                SettingSelect(coordinator, CONF_OVERRIDE_MODE, OVERRIDE_MODES),
                SettingSelect(coordinator, CONF_DAY_OFF_PLAN, DAY_OFF_PLANS),
                DistanceSelect(coordinator, CONF_DISTANCE),
                WorkdaySelect(coordinator, CONF_WORKDAY),
            ]
        )


class HouseModeSelect(DegreeDealerEntity, SelectEntity):
    _attr_options = list(HOUSE_MODES)
    # says when the house is empty: not in the recorder
    _unrecorded_attributes = frozenset({"expected_return", "heating_for_return"})

    def __init__(self, coordinator) -> None:  # type: ignore[no-untyped-def]
        super().__init__(coordinator, "house_mode")

    @property
    def current_option(self) -> str:
        return self.coordinator.control.mode

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        control = self.coordinator.control
        return {
            "expected_return": control.expected_return.isoformat() if control.expected_return else None,
            "heating_for_return": control.heating_for_return,
        }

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


class HeatSourceSelect(SettingSelect):
    async def async_select_option(self, option: str) -> None:
        """The price and the heat of a unit belong to the source before: they are to be entered again."""
        await self._async_require_admin()
        options, entry = self.coordinator.options, self.coordinator.entry
        if option == options[CONF_HEAT_SOURCE]:
            return
        if option == SOURCE_DISTRICT and not (options.get(CONF_SUPPLY) and options.get(CONF_RETURN)):
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="plant_sensors_required")
        kept = {key: value for key, value in entry.options.items() if key not in (CONF_FUEL_PRICE, CONF_HEAT_PER_UNIT)}
        self.hass.config_entries.async_update_entry(entry, options={**kept, CONF_HEAT_SOURCE: option})


class ControlModeSelect(SettingSelect):
    @property
    def options(self) -> list[str]:
        """Only district heating is controlled by a return limit."""
        district = self.coordinator.options[CONF_HEAT_SOURCE] == SOURCE_DISTRICT
        return [mode for mode in CONTROL_MODES if district or mode != CONTROL_RETURN]


class _EntityChoice(DegreeDealerSettingEntity, SelectEntity):
    """Choose one of the entities there are, or none. The options are entity ids: names need not be unique."""

    def _found(self) -> set[str]:
        raise NotImplementedError

    @property
    def options(self) -> list[str]:
        found = self._found()
        if self.setting:
            found.add(self.setting)
        return [NONE, *sorted(found)]

    @property
    def current_option(self) -> str:
        return self.setting or NONE

    async def async_select_option(self, option: str) -> None:
        await self._async_set_setting(None if option == NONE else option)


class DistanceSelect(_EntityChoice):
    def _found(self) -> set[str]:
        """The distance sensors, such as the Proximity integration's nearest distance to the home zone."""
        return {state.entity_id for state in self.hass.states.async_all("sensor") if state.attributes.get("device_class") == "distance"}


class WorkdaySelect(_EntityChoice):
    def _found(self) -> set[str]:
        return {
            item.entity_id
            for item in er.async_get(self.hass).entities.values()
            if item.platform == "workday" and item.domain == "binary_sensor" and item.disabled_by is None
        }


class NotifySelect(_EntityChoice):
    def _found(self) -> set[str]:
        return notify_targets(self.hass)
