"""One climate entity per room under control: the room's target, whatever its thermostats are told."""
from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import Any

from homeassistant.components.climate import ClimateEntity, ClimateEntityFeature, HVACAction, HVACMode
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from . import DegreeDealerConfigEntry
from .const import DOMAIN, ROOM_AREA
from .control import TARGET_MAX, TARGET_MIN
from .controller import controlled_rooms
from .entity import DegreeDealerRoomEntity

PARALLEL_UPDATES = 0

PRESET_PLAN = "plan"
PRESET_MANUAL = "manual"
HOLD_MAX = timedelta(days=7)


async def async_setup_entry(
    hass: HomeAssistant, entry: DegreeDealerConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(RoomClimate(coordinator, room[ROOM_AREA]) for room in controlled_rooms(coordinator.options))


class RoomClimate(DegreeDealerRoomEntity, ClimateEntity):
    """The room's target. A change here holds until the plan's next change (preset manual)."""

    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_hvac_modes = [HVACMode.HEAT, HVACMode.OFF]
    _attr_preset_modes = [PRESET_PLAN, PRESET_MANUAL]
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.PRESET_MODE
        | ClimateEntityFeature.TURN_ON
        | ClimateEntityFeature.TURN_OFF
    )
    _attr_target_temperature_step = 0.5
    _attr_min_temp = TARGET_MIN
    _attr_max_temp = TARGET_MAX

    def __init__(self, coordinator, area_id: str) -> None:  # type: ignore[no-untyped-def]
        super().__init__(coordinator, area_id, "room")

    @property
    def _status(self) -> Any:
        rooms = self.coordinator.data.rooms if self.coordinator.data else []
        return next((room for room in rooms if room.area_id == self.area_id), None)

    @property
    def native_current_temperature(self) -> float | None:
        return self._status.temperature if self._status else None

    @property
    def native_target_temperature(self) -> float | None:
        return self.room.target

    @property
    def hvac_mode(self) -> HVACMode:
        return HVACMode.HEAT if self.room.enabled else HVACMode.OFF

    @property
    def hvac_action(self) -> HVACAction | None:
        if not self.room.enabled:
            return HVACAction.OFF
        demand = self._status.demand if self._status else None
        if demand is None:
            return None
        return HVACAction.HEATING if demand > 5 else HVACAction.IDLE

    @property
    def preset_mode(self) -> str:
        return PRESET_MANUAL if self.room.override is not None else PRESET_PLAN

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        plan = self.controller.plans.get(self.area_id)
        return {
            # false: only what Degree Dealer would do. The history replay reads it (coordinator._room)
            "controlling": self.area_id in self.controller.targets(),
            "reason": plan.reason if plan else None,
            # °C: what the plan gives it outside the night and an absence (savings.py, also from the history)
            "day_temperature": self.room.usual,
            "offset": round(self.room.integral, 2),
            # the end of a temperature set with hold_temperature
            "held_until": self.room.override_until if self.room.override is not None else None,
            "sent": {entity_id: item.sent for entity_id, item in self.room.thermostats.items()},
        }

    def _require_control(self) -> None:
        if not self.controller.enabled:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="control_off")

    async def async_set_temperature(self, **kwargs: Any) -> None:
        self._require_control()
        if (mode := kwargs.get("hvac_mode")) is not None:
            await self.async_set_hvac_mode(mode)
        if (temperature := kwargs.get(ATTR_TEMPERATURE)) is not None:
            await self.controller.async_set_target(self.area_id, float(temperature))

    async def async_hold_temperature(self, temperature: float, until: time | None = None, duration: timedelta | None = None) -> None:
        """The action hold_temperature: a temperature in Home Assistant's unit with an end of its own."""
        self._require_control()
        if not self.room.enabled:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="room_off")
        if (until is None) == (duration is None) or (duration is not None and not timedelta() < duration <= HOLD_MAX):
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="hold_end")
        target = TemperatureConverter.convert(temperature, self.hass.config.units.temperature_unit, UnitOfTemperature.CELSIUS)
        if not TARGET_MIN - 0.01 <= target <= TARGET_MAX + 0.01:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="hold_temperature")
        now = dt_util.now()
        if duration is not None:
            end = now.astimezone(dt_util.UTC) + duration
        else:
            assert until is not None
            # the next time the clock shows it
            end = datetime.combine(now.date(), until, tzinfo=now.tzinfo)
            if end.astimezone(dt_util.UTC) <= now.astimezone(dt_util.UTC):
                end = datetime.combine(now.date() + timedelta(days=1), until, tzinfo=now.tzinfo)
        await self.controller.async_set_target(self.area_id, target, end)

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        self._require_control()
        if preset_mode == PRESET_PLAN:
            await self.controller.async_resume_plan(self.area_id)
        elif self.room.target is not None:
            await self.controller.async_set_target(self.area_id, self.room.target)

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        self._require_control()
        await self.controller.async_set_room_enabled(self.area_id, hvac_mode != HVACMode.OFF)

    async def async_turn_on(self) -> None:
        await self.async_set_hvac_mode(HVACMode.HEAT)

    async def async_turn_off(self) -> None:
        await self.async_set_hvac_mode(HVACMode.OFF)
