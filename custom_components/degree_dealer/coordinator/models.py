"""What the coordinator reads (a snapshot of the rooms and the plant) and the data it publishes."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ..const import CONTROL_RETURN
from ..model import Advice, HeatLossFit, ReturnTariff, SetbackInputs, SetbackOption


def _round(value: float | None, digits: int = 1) -> float | None:
    return None if value is None else round(value, digits)


@dataclass
class RoomReading:
    """The current states of one area."""

    name: str
    temperature: float | None = None
    setpoint: float | None = None
    demand: float | None = None
    window_open: bool = False
    # the window is open only from a contact that stopped answering (openings.py): held at the lowest
    # temperature or the mould limit rather than the frost setpoint
    window_held: bool = False
    # a window or door contact on now, also one not yet open for OPENING_MIN_OPEN
    opening_on: bool = False
    # since when the first of the contacts that are on is on (open_window.py)
    opened_at: datetime | None = None
    # the sensors the temperature came from (RoomLearner.detect_drop)
    temperature_sources: list[str] = field(default_factory=list)
    # the highest minus the lowest of the room's own temperature sensors that answer (K), None with fewer than two
    # (the thermostats standing in for none are left out: a sensor is what the suggestion asks to remove)
    temperature_spread: float | None = None
    last_motion: datetime | None = None
    humidity: float | None = None
    # every thermostat that answers is off: the room is not heated, so not set back
    heating_off: bool = False
    # the highest setpoint of the thermostats that heat (one of two may heat while the other is at
    # frost: the mean is the room's setpoint, this whether the house is heated)
    setpoint_max: float | None = None
    # the least and most open of the room's valves, None unless every one of them is known (the least only
    # from valve positions: a thermostat that says "heating" does not say how open it is), what each
    # thermostat reads, and whether Degree Dealer controls the room
    valve_min: float | None = None
    valve_max: float | None = None
    thermostats: dict[str, float] = field(default_factory=dict)
    controlled: bool = False
    # the room's extra heat source gives heat now (heater_control.heater_running), whoever switched it on
    heater_on: bool = False
    # the weekly plan's day temperature in this room now, while Degree Dealer controls it (savings.py)
    day_temperature: float | None = None


@dataclass(frozen=True, slots=True)
class HumidRoom:
    """A room the coming night is judged with for mould."""

    status: RoomStatus
    vapour: float  # Pa
    day_temperature: float  # °C
    day_outdoor: float | None  # °C over the day, with a mean
    setpoint: float | None  # None: its thermostat does not answer now


@dataclass
class Snapshot:
    """Everything read at one moment."""

    outdoor: float | None
    supply: float | None
    return_temperature: float | None
    meter_kwh: float | None
    rooms: list[tuple[dict[str, Any], RoomReading]]
    # heat used per day (ISO date -> kWh) from a per-day meter sensor
    meter_days: dict[str, float] = field(default_factory=dict)
    # the sun now: W/m² (irradiance, also worked out from the weather's cloud cover) or W (solar
    # power), 0 with the sun down, None while the source has no value; where it comes from
    # (_sun_source), whether the sun is up, and the clear-sky W/m² now and summed over today's
    # samples (HouseLearner._day_sun)
    sun: float | None = None
    sun_source: str | None = None
    daylight: bool = False
    clear: float = 0.0
    clear_day: float = 0.0


@dataclass
class RoomStatus:
    area_id: str
    name: str
    temperature: float | None
    setpoint: float | None
    demand: float | None
    cold_minutes: float
    exclude: bool
    time_constant: float | None
    heat_up_rate: float | None
    window_open: bool = False
    # open by a fall of the room temperature, not by a contact (RoomLearner.detect_drop)
    window_drop: bool = False
    # how much warmer than its setpoint the room is kept (RoomLearner.setpoint_offset)
    setpoint_offset: float | None = None
    # how warm a room without a thermostat or kept unheated usually is (RoomLearner.typical_level),
    # and the hourly samples it has of the OFFSET_DAYS (None: the room counts from its setpoint)
    typical_level: float | None = None
    level_samples: int | None = None
    occupied: bool | None = None
    last_motion: datetime | None = None
    humidity: float | None = None
    fast_drop: float | None = None
    fast_time_constant: float | None = None
    slow_time_constant: float | None = None
    # mould (mould.py): % at the coldest surface now and over about a day, the day's risk, and the
    # lowest room temperature that keeps the surface below the limit in the coming night
    surface_humidity: float | None = None
    surface_humidity_mean: float | None = None
    mould_risk: str | None = None
    mould_min_temperature: float | None = None
    # health.py: what the learning measures or waits for, a stove or shower heating the room, whether
    # airing dries it now
    learning: str | None = None
    extra_heat: bool = False
    airing: dict[str, Any] | None = None
    # a window is open and has been long enough (open_window.py)
    aired: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "area_id": self.area_id,
            "name": self.name,
            "temperature": _round(self.temperature, 2),
            "setpoint": _round(self.setpoint),
            "demand": _round(self.demand),
            "cold_minutes": round(self.cold_minutes),
            "exclude_from_supply": self.exclude,
            "window_open": self.window_open,
            "window_drop": self.window_drop,
            "setpoint_offset": _round(self.setpoint_offset, 2),
            "typical_level": _round(self.typical_level, 2),
            "level_samples": self.level_samples,
            "occupied": self.occupied,
            "last_motion": self.last_motion.isoformat() if self.last_motion else None,
            "humidity": _round(self.humidity),
            "time_constant": _round(self.time_constant),
            "heat_up_rate": _round(self.heat_up_rate, 2),
            "fast_drop": _round(self.fast_drop, 2),
            "fast_time_constant": _round(self.fast_time_constant, 2),
            "slow_time_constant": _round(self.slow_time_constant),
            "surface_humidity": self.surface_humidity,
            "surface_humidity_mean": self.surface_humidity_mean,
            "mould_risk": self.mould_risk,
            "mould_min_temperature": _round(self.mould_min_temperature),
            "learning": self.learning,
            "extra_heat": self.extra_heat,
        }


@dataclass
class DegreeDealerData:
    indoor: float | None = None
    # the mean setpoint of the rooms with thermostats: the target of a controlled room, else the thermostat's setpoint
    setpoint: float | None = None
    outdoor: float | None = None
    # the outdoor temperature the night setback is worked out with: the forecast mean for the
    # night ("forecast") or, without a usable forecast, the current one ("current")
    night_outdoor: float | None = None
    night_outdoor_source: str | None = None
    supply: float | None = None
    return_temperature: float | None = None
    control_mode: str = CONTROL_RETURN
    # current value of what is controlled (reference/limit entity, else the measured value)
    advice_base: float | None = None
    rooms: list[RoomStatus] = field(default_factory=list)
    advice: Advice | None = None
    return_target: float | None = None
    return_target_source: str | None = None
    # return above target: "annual" (the year's return minus the tariff's penalty temperature)
    # or "measured" (the measured return now minus the target)
    return_excess: float | None = None
    return_excess_basis: str | None = None
    # the utility's tariff and the heat used so far in the calendar year it is settled on
    tariff: ReturnTariff | None = None
    year_kwh: float | None = None
    year_kwh_until: str | None = None  # ISO date of the newest meter day in year_kwh
    # the year's cost so far (heat, return tariff charge; a negative tariff charge is a bonus), the
    # heat of the whole year projected from last year's weather (kWh), its cost, and the aconto
    # settlement (money paid so far, the aconto of the year, and what it leaves: + back, - to pay)
    year_heat_cost: float | None = None
    year_tariff_cost: float | None = None
    year_projected_kwh: float | None = None
    year_projected_cost: float | None = None
    aconto_paid: float | None = None
    aconto_year: float | None = None
    settlement: float | None = None
    # the plant's return by month (model.return_by_month), oldest first
    return_months: list[dict[str, Any]] = field(default_factory=list)
    # the heat per degree day by month (model.heat_by_month)
    degree_months: list[dict[str, Any]] = field(default_factory=list)
    # what is wrong with the heating (health.py): {kind, area_id, room, entity_id, percent}, and the changes
    # by hand the weekly plan could make
    problems: list[dict[str, Any]] = field(default_factory=list)
    suggestions: list[dict[str, Any]] = field(default_factory=list)
    # what the user could do better, only when the data shows it (suggestions.py): {kind, ...}, the sensor Suggestions
    improvements: list[dict[str, Any]] = field(default_factory=list)
    unchecked: list[str] = field(default_factory=list)
    heat_loss: HeatLossFit | None = None
    # the fit with the sun (model.fit_heat_loss_sun) and whether the heat loss coefficient is its
    # own: only once the energy check shows it predicted the meter's days better
    heat_loss_sun: HeatLossFit | None = None
    sun_in_use: bool = False
    # what the sun of the fit is: "cloud" (worked out), "irradiance" or "power" (a sensor)
    sun_kind: str | None = None
    ua: float | None = None
    ua_source: str | None = None
    time_constant: float | None = None
    # the heat-up rate for the coming night (at its outdoor temperature), whether it was learnt,
    # and what it came from: the learnt rate, the mean outdoor temperature of its nights, the
    # change per K outdoor and where that came from (nights.heat_up_rate_at), the dead time
    heat_up_rate: float | None = None
    heat_up_rate_learnt: bool = False
    heat_up_base: float | None = None
    heat_up_outdoor: float | None = None
    heat_up_slope: float | None = None
    heat_up_slope_source: str | None = None
    # what held tonight's rate back from the slope (HeatUpTonight.limit)
    heat_up_limit: str | None = None
    dead_time: float | None = None
    fast_drop: float | None = None
    fast_time_constant: float | None = None
    slow_time_constant: float | None = None
    # mould: the worst room's day risk and surface humidity, the lowest room temperature for the
    # coming night of the room with the least to spare (its own temperature) and that room, and
    # the lowest room temperature the setback uses (house terms): the configured one, raised for
    # mould
    mould_risk: str | None = None
    mould_surface: float | None = None
    mould_room: str | None = None
    mould_min_temperature: float | None = None
    mould_min_room: str | None = None
    mould_min_area: str | None = None
    min_room_temperature: float | None = None
    mould_raised: bool = False
    # raised to comfort: rooms with a humidity but no outdoor temperature for the night
    mould_no_outdoor: bool = False
    comfort: float | None = None
    window: tuple[datetime, datetime] | None = None
    setback: SetbackOption | None = None
    setback_options: list[SetbackOption] = field(default_factory=list)
    # the model of cooling the plan uses (single: the time constant, two_stage: the fast drop and
    # the slow time constant, once the model check showed it predicts better), and the other
    # model's options, worked out alongside so the model check can compare them
    cooling_model: str = "single"
    two_stage_learnt: bool = False
    setback_shadow: list[SetbackOption] = field(default_factory=list)
    setback_missing: list[str] = field(default_factory=list)
    # the inputs the plan's model is worked out with (the night's curve is simulated from them)
    setback_inputs: SetbackInputs | None = None
    # the depth fixed for the coming night (nights/), what the model alone would pick, the
    # deepest setback allowed, the valid nights per test depth and the return rise learnt
    night_plan: dict[str, Any] | None = None
    # what the plan would be if it were fixed now (before the night only)
    night_preview: dict[str, Any] | None = None
    # the nights after the coming one within the outlook, as they would be planned now (_later_nights)
    later_nights: list[dict[str, Any]] = field(default_factory=list)
    # the plan of the night that has ended while its heat-up after it (no preheat) runs, until its warm_at
    heat_after: dict[str, Any] | None = None
    model_best: float | None = None
    depth_cap: float | None = None
    # during a cold spell (cold.py): the deepest setback it allows, else None
    cold_setback: float | None = None
    test_counts: dict[float, int] = field(default_factory=dict)
    return_rise: float | None = None
    return_rise_learnt: bool = False
    exploring: bool = False
    last_night: dict[str, Any] | None = None
    # every night kept (learning.nights, oldest first): the sensor shows the last few
    nights: list[dict[str, Any]] = field(default_factory=list)
    # shadow mode: what the plans predicted against what the nights measured (nights.model_check),
    # and the heat loss fit against the meter's days it had not seen (model.energy_check)
    model_check: dict[str, Any] | None = None
    energy_check: dict[str, Any] | None = None
    night_running: bool = False
    # what the heat would have cost without the lower temperatures (savings.summary)
    savings: dict[str, Any] | None = None
    learning_days: int = 0
    # comfort per room and for the house, and the prediction check (comfort.summary); None until calculated
    room_comfort: dict[str, Any] | None = None
    history: dict[str, Any] = field(default_factory=dict)

    @property
    def key_demand(self) -> float | None:
        """Valve demand of the most demanding room, also when there is no advice (control mode none)."""
        if self.advice:
            return self.advice.key_demand
        demands = [room.demand for room in self.rooms if not room.exclude and room.demand is not None]
        return round(max(demands), 1) if demands else None
