"""Sensors with what Degree Dealer measures, learns and advises."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorEntityDescription, SensorStateClass
from homeassistant.const import UnitOfTemperature, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.typing import StateType
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from . import DegreeDealerConfigEntry
from .const import (
    CONF_CONTROL_MODE,
    CONF_MIN_ROOM_TEMP,
    CONF_SURFACE_FACTOR,
    CONTROL_RETURN,
    CONTROL_SUPPLY,
    DOMAIN,
    ROOM_AREA,
    WEEK_KEYS,
    night_times,
)
from .coordinator import DegreeDealerCoordinator, DegreeDealerData
from .entity import DegreeDealerAdminEntity, DegreeDealerEntity, DegreeDealerRoomEntity
from .heat_source import REASONS
from .heater_control import heater_rooms
from .model import in_window, night_times_error
from .mould import MOULD_LIMIT, MOULD_WATCH
from .nights import TEST_NIGHTS
from .weekly import house_plan, level_at, parse_week, show_week

# the entities read the coordinator's data and change only the integration's own settings
PARALLEL_UPDATES = 0


def _round(value: float | None, digits: int = 1) -> float | None:
    return None if value is None else round(value, digits)


def _difference(first: float | None, second: float | None) -> float | None:
    return None if first is None or second is None else round(first - second, 1)


def _rooms(data: DegreeDealerData) -> dict[str, Any]:
    return {"rooms": [room.as_dict() for room in data.rooms]}


def _comfort_house(data: DegreeDealerData, span: int) -> dict[str, Any]:
    return ((data.room_comfort or {}).get("house") or {}).get(str(span)) or {}


def _comfort_value(data: DegreeDealerData) -> float | None:
    # the share of the house's counted time the rooms held their target, the last 7 days (None: too little counted)
    return _comfort_house(data, 7).get("ok")


def _comfort_attrs(data: DegreeDealerData) -> dict[str, Any]:
    measure = data.room_comfort or {}
    # the shares over 7 and 30 days, the rooms' shares and the prediction check (comfort.summary); large ones are unrecorded
    return {"house": measure.get("house") or {}, "rooms": measure.get("rooms") or [], "predictions": measure.get("predictions") or {}}


# the dashboard's table and chart of the nights, and of the energy check's days (both recorded
# nowhere: the lists are rewritten on every update)
NIGHTS_SHOWN = 14
ENERGY_DAYS_SHOWN = 30


def _night_row(night: dict[str, Any]) -> dict[str, Any]:
    """A finished night (nights.finish_night) for the table: missing values stay None."""
    predicted = night.get("predicted")
    comfort_reached = night.get("comfort_reached")
    valid = night.get("valid")
    return {
        "date": night.get("date"),
        "start": night.get("start"),
        "end": night.get("end"),
        "depth": night.get("depth"),
        # the depth the model predicted for the plan (the plan's own depth), None without a prediction
        "planned": predicted.get("depth") if isinstance(predicted, dict) else None,
        "mode": night.get("plan"),
        "lowest": night.get("lowest"),
        "outdoor": night.get("outdoor"),
        "recovery_start": night.get("recovery_start"),
        "comfort_at": night.get("comfort_at"),
        "comfort_reached": comfort_reached if isinstance(comfort_reached, bool) else None,
        "return_rise": night.get("return_rise"),
        "valid": valid if isinstance(valid, bool) else None,
        # the reason a night was left out of the learning (nights.finish_night), else None
        "invalid": night.get("reason") or None,
    }


def _nights(data: DegreeDealerData) -> list[dict[str, Any]]:
    """The last finished nights, newest first (learning.nights keeps them oldest first)."""
    return [_night_row(night) for night in reversed(data.nights[-NIGHTS_SHOWN:])]


def _energy_days(data: DegreeDealerData) -> list[dict[str, Any]] | None:
    """The days of the heat loss energy check, oldest first: with the sun once it is in use
    (data.sun_in_use), else the learnt plain fit's predictions without it (with a manual coefficient
    too: the rows are the learnt plain fit's, not the manual one's). None without a check."""
    check = data.energy_check
    if not check:
        return None
    daily = check.get("sun_daily") if data.sun_in_use else check.get("daily")
    if daily is None:
        return None
    return [dict(row) for row in daily[-ENERGY_DAYS_SHOWN:]]


def _check_summary(check: dict[str, Any] | None) -> dict[str, Any] | None:
    """The energy check without its per-day lists (energy_days carries them)."""
    if check is None:
        return None
    return {key: value for key, value in check.items() if key not in ("daily", "sun_daily")}


def _advice(data: DegreeDealerData) -> dict[str, Any]:
    advice = data.advice
    return {
        "action": advice.action if advice else None,
        "delta": advice.delta if advice else None,
        "reason": advice.reason if advice else None,
        "key_room": advice.key_room if advice else None,
        "key_demand": advice.key_demand if advice else None,
        "control_mode": data.control_mode,
        "current": data.advice_base,
        "cold_rooms": [room.name for room in data.rooms if room.cold_minutes > 0],
    }


def _return(data: DegreeDealerData) -> dict[str, Any]:
    return {
        "target": data.return_target,
        "target_source": data.return_target_source,
        "basis": data.return_excess_basis,
        "annual_return": data.tariff.annual_return if data.tariff else None,
        "penalty_temperature": data.tariff.penalty_temperature if data.tariff else None,
        "year_kwh": _round(data.year_kwh, 0),
        # the year's cost so far: the heat at the heat price, the return tariff's charge (negative: a
        # bonus), both None without the tariff in use (coordinator._year_costs)
        "year_heat_cost": data.year_heat_cost,
        "year_tariff_cost": data.year_tariff_cost,
        # the year's heat projected to its end from last year's weather, and its cost with the
        # tariff's charge at the current annual return and the fixed charges
        "year_projected_kwh": data.year_projected_kwh,
        "year_projected_cost": data.year_projected_cost,
        # the aconto: paid so far (the months begun), the year's aconto, and the settlement (+ money
        # back, - to pay): the aconto minus the projected cost; None without an aconto
        "aconto_paid": data.aconto_paid,
        "aconto_year": data.aconto_year,
        "settlement": data.settlement,
        # the return by month, measured on the plant's return sensor: [{month, return, year_return, kwh}]
        "months": data.return_months,
    }


def _time_constant(data: DegreeDealerData) -> dict[str, Any]:
    return {
        "fast_drop": _round(data.fast_drop, 2),
        "fast_time_constant": _round(data.fast_time_constant, 2),
        "slow_time_constant": _round(data.slow_time_constant),
    }


def _heat_loss(data: DegreeDealerData) -> dict[str, Any]:
    fit = data.heat_loss
    return {
        "source": data.ua_source,
        "learnt_value": _round(fit.ua) if fit else None,
        "base_load_kwh_per_day": _round(fit.base_kwh_per_day, 2) if fit else None,
        "days_used": fit.days if fit else 0,
        "days_rejected": fit.rejected if fit else 0,
        "r2": _round(fit.r2, 3) if fit else None,
        # the fit against the meter's days it had not seen (model.energy_check)
        "energy_check": _check_summary(data.energy_check),
        # the same check day by day, from the fit in use: [{date, measured, predicted}] in kWh
        "energy_days": _energy_days(data),
        # the heat per degree day of the coefficient in use (kWh per K·day); None without one
        "kwh_per_degree_day": _round(data.ua * 24 / 1000, 2) if data.ua else None,
        # by month: [{month, days, kwh, degree_days, per_degree_day, change (% against the same month last year)}]
        "degree_months": data.degree_months,
        # the fit with the sun (model.fit_heat_loss_sun), in shadow mode until in_use; sun_gain is
        # the window facing the sun in m² (sun_kind cloud or irradiance), or kWh of heat per kWh the
        # solar panels produce (power)
        "sun": {
            "learnt_value": _round(sun.ua),
            "sun_gain": _round(sun.sun_area, 2),
            "sun_kind": data.sun_kind,
            "base_load_kwh_per_day": _round(sun.base_kwh_per_day, 2),
            "days_used": sun.days,
            "days_rejected": sun.rejected,
            "r2": _round(sun.r2, 3),
            "in_use": data.sun_in_use,
        }
        if (sun := data.heat_loss_sun)
        else None,
    }


def _night(data: DegreeDealerData) -> dict[str, Any] | None:
    """The plan fixed for the coming night, else what it would be if fixed now.

    During a night without a plan there is none, so the automation keeps its own value rather
    than following a number that moves in the night. None also while the model is learnt.
    """
    return data.night_plan or data.night_preview


def _setback_depth(data: DegreeDealerData) -> float | None:
    night = _night(data)
    return night["depth"] if night else None


def _setback(data: DegreeDealerData) -> dict[str, Any]:
    best = data.setback
    window = data.window
    plan = data.night_plan
    night = _night(data)
    return {
        # test: a depth being tried, advice: the model's pick, preview: not fixed yet, None: a
        # night without a fixed setback (or nothing to show yet)
        "mode": plan["mode"] if plan else ("preview" if data.night_preview else None),
        "preview_mode": data.night_preview["mode"] if data.night_preview else None,
        "worth_it": best is not None,
        "window_start": window[0].isoformat() if window else None,
        "window_end": window[1].isoformat() if window else None,
        "comfort_temperature": _round(data.comfort),
        # what the night is worked out with: the forecast mean for the night, else the current one
        "outdoor_temperature": data.night_outdoor,
        "outdoor_source": data.night_outdoor_source,
        # back to the day setpoint: early enough for a room that cooled to the night setpoint to be warm when the
        # night ends, or without preheat when it ends (heat_after); warm_at: when such a room is warm again
        "recovery_start": night["recovery_start"] if night else None,
        "heat_after": bool(night.get("heat_after")) if night else None,
        "warm_at": night.get("warm_at") if night else None,
        "decided_at": plan["decided_at"] if plan else None,
        "model_best": data.model_best,
        "depth_cap": data.depth_cap,
        # the cold spell that held the depth back (cold.py): its reason and the deepest setback it allows
        "cap_reason": night.get("cap_reason") if night else None,
        "cold_setback": night.get("cold_setback") if night else None,
        "exploring": data.exploring,
        "test_nights": {f"{depth:g}": count for depth, count in data.test_counts.items()},
        "test_nights_wanted": TEST_NIGHTS,
        "return_rise": data.return_rise,
        "return_rise_learnt": data.return_rise_learnt,
        "last_night": {key: value for key, value in data.last_night.items() if key != "curve"} if data.last_night else data.last_night,
        "nights": _nights(data),
        # what the plans predicted against what the nights measured (nights.model_check)
        "model_check": data.model_check,
        # how the plan lets the house cool: single (the time constant) or two_stage (fast drop and
        # slow time constant, once the model check showed they predict better)
        "cooling_model": data.cooling_model,
        "two_stage_learnt": data.two_stage_learnt,
        **({f"best_{key}": value for key, value in asdict(best).items()} if best else {}),
        "best_net": round(best.net, 2) if best else None,
        "options": [{**asdict(option), "net": round(option.net, 2)} for option in data.setback_options],
        "missing": data.setback_missing,
        "heat_up_rate_learnt": data.heat_up_rate_learnt,
        # the lowest room temperature the setback keeps: the configured one, raised for mould
        "min_room_temperature": _round(data.min_room_temperature),
        "mould_min_temperature": data.mould_min_temperature,
        "mould_room": data.mould_min_room,
        "mould_raised": data.mould_raised,
        "mould_no_outdoor": data.mould_no_outdoor,
        # the room temperature tonight's depth is predicted to follow: [[time with offset, °C]] (the
        # fixed plan, else the preview), and the same of the last finished night (None if it had none)
        "plan_curve": night.get("curve") if night else None,
        "last_night_curve": data.last_night.get("curve") if data.last_night else None,
    }


def _mould(coordinator: DegreeDealerCoordinator) -> dict[str, Any]:
    data = coordinator.data
    options = coordinator.options
    return {
        # the room with the most humid coldest surface over the day, and its risk
        "level": data.mould_risk,
        "room": data.mould_room,
        "limit": MOULD_LIMIT,
        "watch": MOULD_WATCH,
        "surface_factor": float(options[CONF_SURFACE_FACTOR]),
        # the coming night: the lowest room temperature of the room with the least to spare (its
        # own temperature, not comfort - setback), and that room
        "night_min_temperature": data.mould_min_temperature,
        "night_min_room": data.mould_min_room,
        "min_room_temperature": _round(data.min_room_temperature),
        "min_room_temperature_configured": float(options[CONF_MIN_ROOM_TEMP]),
    }


def _savings_year(data: DegreeDealerData, key: str) -> float | None:
    year = (data.savings or {}).get("year")
    return year[key] if year else None


@dataclass(frozen=True, kw_only=True)
class DegreeDealerSensorDescription(SensorEntityDescription):
    value_fn: Callable[[DegreeDealerData], StateType]
    attrs_fn: Callable[[DegreeDealerData], dict[str, Any]] | None = None
    # attributes that also need the options
    coordinator_attrs_fn: Callable[[DegreeDealerCoordinator], dict[str, Any]] | None = None
    # only created for these control modes (None = always)
    control_modes: tuple[str, ...] | None = None
    # in Home Assistant's currency
    money: bool = False


TEMPERATURE = {
    "device_class": SensorDeviceClass.TEMPERATURE,
    "native_unit_of_measurement": UnitOfTemperature.CELSIUS,
    "state_class": SensorStateClass.MEASUREMENT,
    "suggested_display_precision": 1,
}
# a difference of temperatures: K, shown in the unit Home Assistant converts it to (°F in a house
# in °F, DegreeDealerSensor; set by hand in the entity's settings too). The attributes
# stay in K
KELVIN = {
    "device_class": SensorDeviceClass.TEMPERATURE_DELTA,
    "native_unit_of_measurement": UnitOfTemperature.KELVIN,
    "state_class": SensorStateClass.MEASUREMENT,
    "suggested_display_precision": 1,
}

SENSORS: tuple[DegreeDealerSensorDescription, ...] = (
    DegreeDealerSensorDescription(
        key="indoor_temperature", value_fn=lambda data: data.indoor, attrs_fn=_rooms, **TEMPERATURE
    ),
    DegreeDealerSensorDescription(key="setpoint", value_fn=lambda data: data.setpoint, **TEMPERATURE),
    DegreeDealerSensorDescription(
        key="heat_demand",
        native_unit_of_measurement="%",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=lambda data: data.key_demand,
        attrs_fn=_rooms,
    ),
    DegreeDealerSensorDescription(
        key="supply_advice",
        value_fn=lambda data: data.advice.target if data.advice else None,
        attrs_fn=_advice,
        control_modes=(CONTROL_SUPPLY,),
        **TEMPERATURE,
    ),
    DegreeDealerSensorDescription(
        key="return_limit_advice",
        value_fn=lambda data: data.advice.target if data.advice else None,
        attrs_fn=_advice,
        control_modes=(CONTROL_RETURN,),
        **TEMPERATURE,
    ),
    DegreeDealerSensorDescription(
        key="supply_return_difference",
        value_fn=lambda data: _difference(data.supply, data.return_temperature),
        **KELVIN,
    ),
    DegreeDealerSensorDescription(
        key="return_excess",
        value_fn=lambda data: data.return_excess,
        attrs_fn=_return,
        **KELVIN,
    ),
    DegreeDealerSensorDescription(
        key="heat_loss_coefficient",
        native_unit_of_measurement="W/K",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=lambda data: _round(data.ua),
        attrs_fn=_heat_loss,
    ),
    DegreeDealerSensorDescription(
        key="time_constant",
        native_unit_of_measurement=UnitOfTime.HOURS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=lambda data: _round(data.time_constant),
        attrs_fn=_time_constant,
    ),
    DegreeDealerSensorDescription(
        key="heat_up_rate",
        native_unit_of_measurement="K/h",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        value_fn=lambda data: _round(data.heat_up_rate, 2),
        attrs_fn=lambda data: {
            "learnt": data.heat_up_rate_learnt,
            # the learnt rate, at the mean outdoor temperature of its nights; tonight's rate follows
            # the night's outdoor temperature by the slope (from the nights or the time constant)
            "learnt_rate": data.heat_up_base,
            "learnt_outdoor": data.heat_up_outdoor,
            "night_outdoor": data.night_outdoor,
            "slope": data.heat_up_slope,
            "slope_source": data.heat_up_slope_source,
            # what held tonight's rate back from the slope (nights.HeatUpTonight.limit)
            "limit": data.heat_up_limit,
            "dead_time": data.dead_time,
        },
    ),
    DegreeDealerSensorDescription(
        key="night_setback",
        value_fn=_setback_depth,
        attrs_fn=_setback,
        **KELVIN,
    ),
    # estimates that are worked out anew with what is learnt, so no state class: the past days can change too
    DegreeDealerSensorDescription(
        key="lowering_saved",
        money=True,
        device_class=SensorDeviceClass.MONETARY,
        suggested_display_precision=0,
        value_fn=lambda data: _savings_year(data, "saved_cost"),
        attrs_fn=lambda data: dict(data.savings or {"year": None, "total": None, "months": [], "history": []}),
    ),
    DegreeDealerSensorDescription(
        key="cost_without_lowering",
        money=True,
        device_class=SensorDeviceClass.MONETARY,
        suggested_display_precision=0,
        value_fn=lambda data: _savings_year(data, "cost_without"),
    ),
    DegreeDealerSensorDescription(
        key="mould_risk",
        device_class=SensorDeviceClass.HUMIDITY,
        native_unit_of_measurement="%",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=lambda data: data.mould_surface,
        coordinator_attrs_fn=_mould,
    ),
    DegreeDealerSensorDescription(
        key="problems",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: len(data.problems),
        attrs_fn=lambda data: {
            "problems": data.problems,
            "airing": [{"room": room.name, **room.airing} for room in data.rooms if room.airing],
            # rooms whose window has been open long enough
            "aired": [room.name for room in data.rooms if room.aired],
            "suggestions": data.suggestions,
            # rooms where a cold radiator or a valve that does not close cannot be found
            "unchecked": data.unchecked,
        },
    ),
    # what the user could do better (suggestions.py): how many, and each with its kind, room and numbers (unrecorded)
    DegreeDealerSensorDescription(
        key="suggestions",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: len(data.improvements),
        attrs_fn=lambda data: {"suggestions": data.improvements},
    ),
    DegreeDealerSensorDescription(
        key="comfort",
        native_unit_of_measurement="%",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=_comfort_value,
        attrs_fn=_comfort_attrs,
    ),
    DegreeDealerSensorDescription(
        key="learning_days",
        native_unit_of_measurement=UnitOfTime.DAYS,
        value_fn=lambda data: data.learning_days,
        attrs_fn=lambda data: {f"history_{key}": value for key, value in data.history.items()},
    ),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: DegreeDealerConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    mode = coordinator.options[CONF_CONTROL_MODE]
    async_add_entities(
        DegreeDealerSensor(coordinator, description)
        for description in SENSORS
        if description.control_modes is None or mode in description.control_modes
    )
    async_add_entities([WeeklyPlanSensor(coordinator)])
    async_add_entities(HeaterSensor(coordinator, room) for room in heater_rooms(coordinator.options))


class WeeklyPlanSensor(DegreeDealerAdminEntity, SensorEntity):
    """The house's weekly plan: what it gives now, and the plan itself, changed with the action set_weekly_plan."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["day", "night", "away"]
    _unrecorded_attributes = frozenset({"week", "next_days", "nobody_home", "applied"})

    def __init__(self, coordinator: DegreeDealerCoordinator) -> None:
        super().__init__(coordinator, "weekly_plan")

    @property
    def native_value(self) -> str:
        now, plan = dt_util.now(), house_plan(self.coordinator.options)
        if in_window(now, plan.starts, plan.ends):
            return "night"
        return "away" if level_at(plan, now, self.coordinator.control.special_days()).away else "day"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        units = self.hass.config.units
        control = self.coordinator.control
        ahead = control.ahead  # worked out with each update of the control, not at each state write
        return {
            "week": show_week(
                house_plan(self.coordinator.options), lambda value: round(units.temperature(value, UnitOfTemperature.CELSIUS), 1)
            ),
            # what the plan gives the house in the next 3 days, before each room's offset (outlook.py)
            "next_days": [
                {
                    "start": dt_util.as_local(row["start"]).isoformat(),
                    "end": dt_util.as_local(row["end"]).isoformat(),
                    "temperature": round(units.temperature(row["temperature"], UnitOfTemperature.CELSIUS), 1),
                    "reason": row["reason"],
                    "fixed": row["fixed"],
                }
                for row in ahead["rows"]
            ],
            "nobody_home": ahead["nobody_home"],
            # the thermostats are controlled: else the plan is not sent to them
            "applied": control.enabled,
        }

    async def async_set_weekly_plan(self, days: dict[str, Any]) -> None:
        await self._async_require_admin()
        unit, entry = self.hass.config.units.temperature_unit, self.coordinator.entry
        try:
            options = parse_week(
                self.coordinator.options, days, lambda value: TemperatureConverter.convert(value, unit, UnitOfTemperature.CELSIUS)
            )
        except (TypeError, ValueError) as err:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="week_invalid") from err
        if error := night_times_error(*night_times(options)):
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key=error)
        changed = {key: options[key] for key in WEEK_KEYS if key in options}
        self.hass.config_entries.async_update_entry(entry, options={**entry.options, **changed})


class HeaterSensor(DegreeDealerRoomEntity, SensorEntity):
    """What the room's extra heat source does and why, the prices behind it and what it has saved."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(REASONS)
    _unrecorded_attributes = frozenset({"next_start", "next_end", "next_price", "until", "limit"})

    def __init__(self, coordinator: DegreeDealerCoordinator, config: dict[str, Any]) -> None:
        super().__init__(coordinator, config[ROOM_AREA], "heater")
        self._config = config

    @property
    def native_value(self) -> str:
        state = self.controller.heaters.rooms.get(self.area_id)
        if not self.controller.enabled:
            return "control_off"
        return state.reason if state is not None and state.reason in REASONS else "no_temperature"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self.controller.heaters.view(self._config, dt_util.now())


class DegreeDealerSensor(DegreeDealerEntity, SensorEntity):
    entity_description: DegreeDealerSensorDescription

    # Large lists that are rewritten on every update and only read from the live state, so the
    # recorder need not store them for each state change. Named, not MATCH_ALL, so that
    # unit_of_measurement and state_class are still recorded for the statistics.
    _unrecorded_attributes = frozenset(
        {"problems", "airing", "aired", "suggestions", "unchecked", "degree_months", "rooms", "options", "last_night", "nights", "energy_days", "history", "total", "months", "plan_curve", "last_night_curve", "house", "predictions"}
    )

    def __init__(self, coordinator: DegreeDealerCoordinator, description: DegreeDealerSensorDescription) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_unit_of_measurement(self) -> str | None:
        return self.coordinator.hass.config.currency if self.entity_description.money else super().native_unit_of_measurement

    @property
    def suggested_unit_of_measurement(self) -> str | None:
        """A house in °F reads a difference of temperatures in °F (Home Assistant converts only a
        temperature by itself). Read each time: Home Assistant asks again when it updates the
        units of a changed unit system. A unit chosen by hand in the entity's settings comes first."""
        if (
            self.entity_description.device_class == SensorDeviceClass.TEMPERATURE_DELTA
            and self.coordinator.hass.config.units.temperature_unit == UnitOfTemperature.FAHRENHEIT
        ):
            return UnitOfTemperature.FAHRENHEIT
        return self.entity_description.suggested_unit_of_measurement

    @property
    def native_value(self) -> StateType:
        return self.entity_description.value_fn(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self.entity_description.coordinator_attrs_fn is not None:
            return self.entity_description.coordinator_attrs_fn(self.coordinator)
        if self.entity_description.attrs_fn is None:
            return None
        return self.entity_description.attrs_fn(self.coordinator.data)
