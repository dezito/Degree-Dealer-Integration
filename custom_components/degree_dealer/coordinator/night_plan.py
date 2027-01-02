"""Plans the nights: how deep the next night sets back, when it heats up, the later nights and the test nights."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
import logging
import math
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.util import dt as dt_util

from ..const import (
    CONF_COLD_SNAP,
    CONF_COLD_SNAP_SETBACK,
    CONF_COLD_SNAP_TEMPERATURE,
    CONF_HEAT_SOURCE,
    CONF_MAX_SETBACK,
    CONF_MIN_ROOM_TEMP,
    CONF_MIN_SAVING,
    CONF_NIGHT_MODE,
    CONF_PREHEAT,
    CONF_ROOMS,
    CONF_SETPOINT_MARGIN,
    RECOVERY_LOSS,
    heat_price,
    DEFAULT_HEAT_UP_RATE,
    DOMAIN,
    FORECAST_MAX_AGE,
    NIGHT_PLAN,
    ROOM_AREA,
    night_times,
)
from ..cold import cold_spell, coldest_forecast
from ..controller import controlled_rooms
from ..weekly import house_plan, level_at, next_change, night_base
from ..learning import HouseLearner, day_setpoint
from ..outlook import HOURS as OUTLOOK_HOURS
from ..mould import EVENING_MARGIN, night_min_temperature
from ..solar import sun_elevation
from ..model import HEAT_AFTER_MAX_HOURS, SetbackInputs, heat_up_hours, next_window, plan_setback, simulate_setback
from ..nights import (
    PLAN_LEAD,
    TEST_DEPTHS,
    choose_test_depth,
    comfort_cap,
    depth_cap,
    depth_counts,
    finished_tests,
    heat_up_rate_at,
    moved_night,
    cut_heat_up,
    night_prediction,
    recoverable_depth,
    recovery_start,
    warm_at,
)
from .models import DegreeDealerData, HumidRoom

_LOGGER = logging.getLogger(__name__)


def _heating_after(plan: dict[str, Any], now: datetime) -> bool:
    """The plan's night has ended and its heat-up after it (no preheat) runs until the plan's warm_at."""
    if not plan.get("heat_after") or not plan.get("depth") or not plan.get("recovery_start"):
        return False
    try:
        return datetime.fromisoformat(plan["end"]) <= now < datetime.fromisoformat(plan["warm_at"])
    except (KeyError, TypeError, ValueError):
        return False  # stored by another version


def _heats_after(learner: HouseLearner, now: datetime) -> bool:
    """A heat-up after the night runs: by its record, or by the stored plan when no record runs (one started late
    after a restart)."""
    return learner.heating_after(now) or (learner.heat_after_plan is not None and _heating_after(learner.heat_after_plan, now))


def _night_curve(inputs: SetbackInputs | None, window: tuple[datetime, datetime], depth: float) -> list[list[Any]] | None:
    """The room temperature the night at this depth is predicted to follow, for the plan: [[time
    with offset, °C]] at the window's start, every half hour and at its end, heated up after the night: until warm
    again (simulate_setback).
    Worked out in real time (UTC) and shown in local time. None without a depth or the model."""
    if not depth or inputs is None:
        return None
    points: list[tuple[float, float]] = []
    simulate_setback(inputs, depth, points)
    start = window[0].astimezone(dt_util.UTC)
    return [
        [dt_util.as_local(start + timedelta(hours=hours)).isoformat(), round(temperature, 2)]
        for hours, temperature in points
    ]


class CoordinatorNightPlan:
    """The plan of the coming nights and the test nights."""

    async def async_set_exploring(self, exploring: bool) -> None:
        """Switch trying setbacks on or off (from the coming night's plan on)."""
        self.learner.exploring = exploring
        if self.data is not None and self.data.window is not None:
            # only the plan is worked out again: a refresh would also take a learning sample
            self._plan_night(self.data, dt_util.now())
        await self.async_save()
        self.async_update_listeners()

    def _last_night_start(self) -> str | None:
        nights = self.learner.nights
        return nights[-1].get("start") if nights else None

    def _tests_done(self, data: DegreeDealerData, now: datetime) -> bool:
        """Nothing is left to try within what the owner set (nights.finished_tests): the largest setback, the lowest room
        temperature and, while Degree Dealer controls the thermostats, the weekly plan's night temperature, which caps every
        test (_night_choice). Both it and the comfort the night sets back from (the evening's day temperature, as
        _later_nights shifts it) differ per weekday and on special days: each night of the coming week gets its own cap,
        and the deepest counts, so a shallow night does not end the tests (a special day beyond the week is not seen).
        Without a comfort temperature it is not known."""
        if data.comfort is None:
            return False
        options = self.options
        low, largest = float(options[CONF_MIN_ROOM_TEMP]), float(options[CONF_MAX_SETBACK])
        window = next_window(now, *night_times(options))
        base = self._evening_day(window[0])  # the comfort now is the coming night's
        caps = []
        for _ in range(7):
            wished = self._wished_depth(window[0])
            if wished is None:  # the owner's own thermostats: no plan per night, the comfort now for every night
                caps.append(depth_cap(data.comfort, low, largest))
            else:
                caps.append(min(depth_cap(data.comfort + self._evening_day(window[0]) - base, low, largest), wished))
            window = next_window(window[1], *night_times(options))
        return finished_tests(self.learner.nights, max(caps))

    def _evening_day(self, start: datetime) -> float:
        """The weekly plan's day temperature the evening before a night starts."""
        return level_at(house_plan(self.options), start - timedelta(minutes=1), self.control.special_days()).day

    def _end_tests(self, data: DegreeDealerData) -> None:
        """Try setbacks off, once the night just recorded left nothing to try (checked only when a night is recorded, so
        the owner can switch it on again). The plan is not worked out again: a test fixed for tonight before the night was
        recorded (a short day between two nights) is kept, as when the owner switches off."""
        self.learner.exploring = data.exploring = False
        _LOGGER.info("Trying setbacks is done: switched off")
        self.entry.async_create_background_task(self.hass, self._async_tests_done(), "degree_dealer tests done")

    async def _async_tests_done(self) -> None:
        """Stored at once, as the switch is (a restart must not switch it on again), then the owner is told."""
        from ..dashboard import dashboard_language, load_texts

        await self.async_save()

        texts = await self.hass.async_add_executor_job(load_texts, dashboard_language(self.hass.config.language))
        persistent_notification.async_create(
            self.hass,
            texts["tests_done"],
            title=texts["tests_done_title"],
            notification_id=f"{DOMAIN}_{self.entry.entry_id}_tests_done",
        )

    def _mould_limit(
        self, data: DegreeDealerData, humid: list[HumidRoom], factor: float, now: datetime, ahead: bool = False
    ) -> None:
        """The lowest room temperature of the setback: the configured one, raised where mould would grow.

        Each heated room with a humidity reading (an unheated one is not set back) is kept warm
        enough in the coming night for its coldest surface to stay below the limits
        (mould.night_min_temperature), at the night's forecast outdoor temperature, else at the
        colder of the evening's and the day's mean less EVENING_MARGIN. The setback is the same for
        every room, so the room with the least to spare sets it: its own setpoint minus its limit
        is the setback it allows, in house terms comfort minus that (a thermostat that does not
        answer counts as at comfort). During the night the setpoints are the night's: the values
        of the fixed plan are kept. Without the night's outdoor temperature the corners are not
        known: no setback below comfort. Not rounded here: the cap is rounded down once.
        """
        configured = float(self.options[CONF_MIN_ROOM_TEMP])
        data.min_room_temperature = configured
        if data.window is None:
            return
        window_start, window_end = data.window
        hours = (window_end.astimezone(dt_util.UTC) - window_start.astimezone(dt_util.UTC)).total_seconds() / 3600
        if self._heat_after():
            # the rooms stay cool while they heat up after the night: as long as the deepest setback allowed needs
            hours += min(
                heat_up_hours(float(self.options[CONF_MAX_SETBACK]), data.heat_up_rate or DEFAULT_HEAT_UP_RATE, data.dead_time) or 0.0,
                HEAT_AFTER_MAX_HOURS,
            )
        limits: list[tuple[float, float, str, str]] = []
        evening_away = self._evening_comfort(window_start) is not None
        for room in humid:
            outdoor = data.night_outdoor
            if outdoor is None:
                continue
            if data.night_outdoor_source != "forecast":
                # the evening is warmer than the night: no forecast must not allow a deeper night
                outdoor = min(outdoor, room.day_outdoor if room.day_outdoor is not None else outdoor) - EVENING_MARGIN
            limit = night_min_temperature(room.vapour, room.day_temperature, outdoor, hours, factor)
            if not ahead:
                room.status.mould_min_temperature = round(limit, 1)  # the coming night's, on the Rooms page
            setpoint = room.setpoint if room.setpoint is not None else data.comfort
            if evening_away or self.control.room_is_away(room.status.area_id):
                setpoint = self.control.room(room.status.area_id).comfort or setpoint
            # from the comfort depth_cap rounds to 0.01 K: the rounding must not give a room more to spare
            house = limit if data.comfort is None or setpoint is None else round(data.comfort, 2) - (setpoint - limit)
            limits.append((house, limit, room.status.name, room.status.area_id))
        plan = self.learner.night_plan
        if now >= window_start and plan is not None and plan.get("start") == window_start.isoformat() and "mould" in plan:
            # the night's setpoints are not the day's: the values the plan was fixed with
            kept = plan["mould"]
            data.min_room_temperature = max(configured, float(kept["min_room_temperature"]))
            data.mould_min_temperature, data.mould_min_area = kept["mould_min_temperature"], kept["mould_min_area"]
            data.mould_min_room = next((status.name for status in data.rooms if status.area_id == data.mould_min_area), None)
            data.mould_raised, data.mould_no_outdoor = bool(kept["mould_raised"]), bool(kept["mould_no_outdoor"])
            return
        if data.night_outdoor is None and humid:
            if data.comfort is not None and data.comfort > configured:
                data.min_room_temperature, data.mould_raised, data.mould_no_outdoor = data.comfort, True, True
            return
        if limits:
            house, limit, name, area_id = max(limits)
            data.mould_min_temperature, data.mould_min_room, data.mould_min_area = round(limit, 1), name, area_id
            data.min_room_temperature = max(configured, house)
            data.mould_raised = house > configured

    def _night_comfort(self, window: tuple[datetime, datetime], now: datetime, day_values: list[float | None]) -> float | None:
        """The temperature the coming night sets back from: the one its plan was fixed with, once it
        is fixed; before, the mean day setpoint now (what the owner's automation lowers, `day -
        setback`; RoomLearner.day_value); in a night without a plan's, the one before it
        (HouseLearner.night_comfort). The learnt comfort only without any: it lags the setpoints by
        hours (an evening raised at 20:00 still read the afternoon's)."""
        learner = self.learner
        window_start = window[0]
        plan = learner.night_plan
        if plan is not None and plan.get("start") == window_start.isoformat() and isinstance(plan.get("comfort"), int | float):
            return float(plan["comfort"])
        if now >= window_start:
            return learner.night_comfort(window_start)
        if (planned := self._evening_comfort(window_start)) is not None:
            return planned
        if (current := day_setpoint(day_values)) is not None:
            return current
        return learner.comfort

    def _evening_comfort(self, start: datetime) -> float | None:
        """What a night after an away period sets back from: the rooms' day temperatures (controller.async_update),
        not the away temperature their thermostats have then. None in any other evening or without the control."""
        if not self.control.enabled or not controlled_rooms(self.options):
            return None
        if not level_at(house_plan(self.options), start - timedelta(minutes=1), self.control.special_days()).away:
            return None
        controlled = {room[ROOM_AREA] for room in controlled_rooms(self.options)}
        areas = [room[ROOM_AREA] for room in self.options[CONF_ROOMS]]
        return day_setpoint([self.control.room(area).comfort if area in controlled else self.learner.room(area).day_setpoint for area in areas])

    def _cold_snap(self, data: DegreeDealerData, now: datetime) -> None:
        """Whether a cold spell holds the night's setback and the away periods back (cold.py).

        The fresh hourly forecast's next 24 hours, else the outdoor temperature now; a stale forecast
        is not used. Off: nothing is held back, whatever the weather. Not known: not on.
        """
        options = self.options
        if not options[CONF_COLD_SNAP]:
            self._cold_on = False
            data.cold_setback = None
            return
        forecast = None
        if self._forecast_at is not None and now - self._forecast_at <= FORECAST_MAX_AGE:
            forecast = coldest_forecast(self._forecast, now)
        self._cold_on = cold_spell(self._cold_on, float(options[CONF_COLD_SNAP_TEMPERATURE]), (forecast, data.outdoor))
        data.cold_setback = float(options[CONF_COLD_SNAP_SETBACK]) if self._cold_on else None

    def _wished_depth(self, start: datetime) -> float | None:
        """How far the weekly plan lowers the coming night; None while the thermostats are the owner's own to set."""
        if not self.control.enabled or not controlled_rooms(self.options):
            return None
        house = house_plan(self.options)
        special = self.control.special_days()
        evening = level_at(house, start - timedelta(minutes=1), special)
        return max(round(evening.day - night_base(house, start, special), 2), 0.0)

    def _heat_after(self) -> bool:
        """While Degree Dealer controls the thermostats without preheat the night's heating starts when the night ends
        (its setback lasts until the rooms are warm again); with preheat, or for the owner's own automation, the rooms
        are warm again by then."""
        return self.control.enabled and not self.options[CONF_PREHEAT]

    def _morning(self, window_end: datetime) -> tuple[float, float]:
        """For a night heated up after its end: (hours after the end until the weekly plan gives something else, at
        most HEAT_AFTER_MAX_HOURS: the setback ends then; hours after the end until the sun is up, at most those: the
        saving counts only until then, as the sun and the day's own heat would lower the heating anyway)."""
        change = next_change(house_plan(self.options), window_end, self.control.special_days())
        until = HEAT_AFTER_MAX_HOURS
        if change is not None:
            until = min(until, max((change.at - window_end.astimezone(dt_util.UTC)).total_seconds() / 3600, 0.0))
        latitude, longitude = self.hass.config.latitude, self.hass.config.longitude
        if latitude is None or longitude is None:
            return until, 0.0  # not known when the sun is up: no saving after the night
        # stepped in real time (UTC)
        end, dark = window_end.astimezone(dt_util.UTC), 0.0
        while dark < until and sun_elevation(end + timedelta(hours=dark), latitude, longitude) <= 0.0:
            dark += 1 / 6
        return until, min(dark, until)

    def _away_morning(self, end: datetime) -> bool:
        return level_at(house_plan(self.options), end, self.control.special_days()).away

    def _night_inputs(
        self,
        data: DegreeDealerData,
        window: tuple[datetime, datetime],
        now: datetime,
        day_values: list[float | None],
        heat_up: Any,
        rated: list[dict[str, Any]],
        humid: list[HumidRoom],
        factor: float,
        ahead: bool = False,
        comfort: float | None = None,
    ) -> None:
        """What a night is worked out with: its window, comfort and outdoor temperature, the heat-up rate at it, the
        mould limit and what is missing. ahead: a later night (_later_nights), on a copy of the data: only a forecast
        gives its outdoor temperature (the one now is not that night's), and the rooms' own status is not touched.
        comfort: the night's own, when it is known (_later_nights), else _night_comfort."""
        data.window = window
        data.night_outdoor, data.night_outdoor_source = None, None
        data.comfort = comfort if comfort is not None else self._night_comfort(window, now, day_values)
        forecast = self.night_forecast(*window, now, data.outdoor)
        if forecast is not None:
            data.night_outdoor, data.night_outdoor_source = round(forecast, 1), "forecast"
        elif data.outdoor is not None and not ahead:
            data.night_outdoor, data.night_outdoor_source = data.outdoor, "current"
        if heat_up is not None:
            # the learnt heat-up at the night's outdoor temperature, after the learnt dead time
            # only a forecast may make it faster: the evening's temperature is warmer than the night's
            tonight = heat_up_rate_at(
                heat_up, rated, now, data.night_outdoor, data.time_constant, data.night_outdoor_source == "forecast"
            )
            data.heat_up_rate, data.dead_time = tonight.rate, heat_up.dead_time
            data.heat_up_base, data.heat_up_outdoor = heat_up.rate, heat_up.outdoor
            data.heat_up_slope, data.heat_up_slope_source = tonight.slope, tonight.source
            data.heat_up_limit = tonight.limit
        self._mould_limit(data, humid, factor, now, ahead=ahead)
        data.setback_missing = [
            key
            for key, value in (
                ("heat_loss_coefficient", data.ua),
                ("time_constant", data.time_constant),
                ("comfort_temperature", data.comfort),
                ("outdoor_temperature", data.night_outdoor),
            )
            if value is None
        ]

    def _night_economics(self, data: DegreeDealerData, tariff: Any, year_kwh: float | None, return_penalty: float, fast_drop_ratio: float | None) -> None:
        """The setback options of the night data was given (_night_inputs), with the model of cooling in use."""
        options = self.options
        ua, time_constant, comfort, outdoor = data.ua, data.time_constant, data.comfort, data.night_outdoor
        if not data.setback_missing and None not in (ua, time_constant, comfort, outdoor):
            # real time: a night with a clock change is an hour shorter or longer
            hours = (data.window[1].astimezone(dt_util.UTC) - data.window[0].astimezone(dt_util.UTC)).total_seconds() / 3600
            heat_after = self._heat_after()
            until, dark = self._morning(data.window[1]) if heat_after else (None, None)
            inputs = (
                SetbackInputs(
                    comfort=data.comfort,
                    outdoor=data.night_outdoor,
                    hours=hours,
                    ua=data.ua,
                    time_constant=data.time_constant,
                    heat_up_rate=data.heat_up_rate,
                    dead_time=data.dead_time,
                    heat_price=heat_price(options),
                    recovery_loss=RECOVERY_LOSS.get(options[CONF_HEAT_SOURCE], 0.0),
                    return_penalty=return_penalty,
                    recovery_return_rise=data.return_rise,
                    min_room_temperature=data.min_room_temperature,
                    tariff=tariff,
                    year_kwh=year_kwh,
                    heat_after=heat_after,
                    heat_after_until=until,
                    saving_after=dark,
                )
            )
            two_stage = (
                replace(
                    inputs,
                    # the fast drop scales with how far the house is above outdoor tonight
                    fast_drop=fast_drop_ratio * max(comfort - outdoor, 0.0),  # type: ignore[operator]
                    fast_time_constant=data.fast_time_constant,
                    slow_time_constant=data.slow_time_constant,
                )
                if data.two_stage_learnt
                else None
            )
            used, shadow = (two_stage, inputs) if data.cooling_model == "two_stage" else (inputs, two_stage)
            data.setback_inputs = used
            max_setback, min_saving = float(options[CONF_MAX_SETBACK]), float(options[CONF_MIN_SAVING])
            data.setback, data.setback_options = plan_setback(used, max_setback, min_saving)  # type: ignore[arg-type]
            if shadow is not None:
                data.setback_shadow = plan_setback(shadow, max_setback, min_saving)[1]

    def _night_caps(self, data: DegreeDealerData, nights: list[dict[str, Any]] | None = None) -> None:
        """The model's best depth and the deepest setback allowed for the night data has (_night_inputs). nights: the
        records to go by (the learner's, or those with the test nights planned before a later night, _later_nights)."""
        options = self.options
        learner = self.learner
        nights = learner.nights if nights is None else nights
        data.exploring = learner.exploring
        data.last_night = learner.nights[-1] if learner.nights else None
        data.test_counts = depth_counts(nights)
        if not data.setback_missing:
            data.model_best = data.setback.depth if data.setback else 0.0
        if data.comfort is not None:
            data.depth_cap = comfort_cap(
                nights,
                depth_cap(data.comfort, data.min_room_temperature, float(options[CONF_MAX_SETBACK])),
            )
            if not data.heat_up_rate_learnt:
                # the start time (or, heated up after the night, how long the morning is cool) rests on a guessed
                # heat-up rate: no deeper than the shallowest test, for a test night and the model's pick alike
                data.depth_cap = min(data.depth_cap, TEST_DEPTHS[0])

    def _night_choice(self, data: DegreeDealerData, now: datetime, nights: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
        """The plan the night data has would get if it were fixed now (no stored state changes): a test depth, the
        weekly plan's night temperature or the most profitable depth, within the caps (_night_caps; nights as there)."""
        options = self.options
        learner = self.learner
        nights = learner.nights if nights is None else nights
        assert data.window is not None
        window_start, window_end = data.window
        after = self._heat_after()
        choice = None
        wished = self._wished_depth(window_start)
        fixed = wished is not None and options[CONF_NIGHT_MODE] == NIGHT_PLAN
        # a cold spell (cold.py) is one more cap: named in the plan when it is the lowest of the caps
        cold = data.cold_setback
        cap_reason = None
        if cold is not None:
            others = [value for value in (data.depth_cap, wished) if value is not None]
            cap_reason = "cold_snap" if others and cold < min(others) - 1e-9 else None
            if wished is not None:
                wished = min(wished, cold)  # the owner's night temperature, held back in the cold spell
        if data.depth_cap is not None or fixed:
            cap = data.depth_cap or 0.0
            if wished is not None:
                cap = min(cap, wished)  # never below the weekly plan's night temperature
            if cold is not None:
                cap = min(cap, cold)
            mode, depth = None, None
            # a test depth must leave time to cool before heating starts; one that does not is
            # skipped (it would never get a valid night) and the model picks instead
            rate = data.heat_up_rate or DEFAULT_HEAT_UP_RATE
            test_cap = min(cap, recoverable_depth(window_start, window_end, rate, data.dead_time, after))
            # the first depth that loses money, once the return rise it is charged with is measured: no test from there on
            losing = min((option.depth for option in data.setback_options if option.net < 0), default=None) if data.return_rise_learnt else None
            # a test night is a setback below comfort: only with the night's outdoor temperature (AGENTS.md)
            if learner.exploring and data.night_outdoor is not None and (test := choose_test_depth(nights, test_cap, losing)) is not None:
                mode, depth = "test", test
            elif fixed and wished is not None:
                # the owner's own night temperature, whatever it saves, but not deeper than the house can be
                # heated up from, or than is safe: a guessed heat-up rate, cold mornings, an unknown mould limit
                possible = min(recoverable_depth(window_start, window_end, rate, data.dead_time, after), comfort_cap(nights, wished))
                if not data.heat_up_rate_learnt:
                    possible = min(possible, TEST_DEPTHS[0])
                if data.night_outdoor is None:
                    possible = 0.0
                mode, depth = NIGHT_PLAN, wished if possible >= wished else max(math.floor(possible * 10) / 10, 0.0)
            elif not data.setback_missing:
                # the best depth within the cap that still saves the minimum (its own net, not the
                # model's best cut down)
                allowed = [
                    option
                    for option in data.setback_options
                    if option.depth <= cap + 1e-9 and option.net >= float(options[CONF_MIN_SAVING])
                ]
                mode, depth = "advice", max(allowed, key=lambda option: option.net).depth if allowed else 0.0
            if mode is not None and depth is not None:
                recovery = recovery_start(window_start, window_end, depth, rate, data.dead_time, after)
                if recovery is None:
                    # cannot be recovered within the night (or, after it, within HEAT_AFTER_MAX_HOURS)
                    mode, depth = NIGHT_PLAN if mode == NIGHT_PLAN else "advice", 0.0
                warm = warm_at(window_end, depth, rate, data.dead_time, after)
                # the weekly plan gives something else (an away period) before the house is warm again: the heat-up ends
                # then, and the morning is not judged (nor is its heat-up measured beyond it)
                cut = False
                if after and warm > window_end:
                    change = next_change(house_plan(options), window_end, self.control.special_days())
                    if change is not None and change.at < warm.astimezone(dt_util.UTC):
                        warm, cut = change.at.astimezone(window_end.tzinfo), True
                # what the model says this depth does, checked against the night afterwards
                predicted = None
                option = next((option for option in data.setback_options if abs(option.depth - depth) < 1e-6), None)
                if depth and option is not None and data.comfort is not None and data.ua is not None:
                    predicted = night_prediction(
                        option,
                        data.comfort,
                        data.ua,
                        rate,
                        float(options[CONF_SETPOINT_MARGIN]),
                        data.heat_up_rate_learnt,
                        data.dead_time,
                        data.cooling_model,
                        {
                            data.cooling_model: option,
                            ("single" if data.cooling_model == "two_stage" else "two_stage"): next(
                                (other for other in data.setback_shadow if abs(other.depth - depth) < 1e-6), None
                            ),
                        },
                    )
                choice = {
                    "start": window_start.isoformat(),
                    "end": window_end.isoformat(),
                    "depth": depth,
                    "mode": mode,
                    "recovery_start": recovery.isoformat() if recovery else None,
                    # without preheat heating starts when the night ends: warm again a room that cooled the whole
                    # depth needs after it; with preheat at the night's end
                    "heat_after": after,
                    "warm_at": warm.isoformat(),
                    "heat_cut": cut,
                    "model_best": data.model_best,
                    # the cap that held the depth back, when it is a cold spell (cold.py), and the cold spell's deepest setback
                    "cap_reason": cap_reason,
                    "cold_setback": cold,
                    # the comfort is judged by it: not of a morning that begins with an away period
                    "rate_learnt": data.heat_up_rate_learnt and not cut and not (wished is not None and self._away_morning(window_end)),
                    # the heat-up the recovery start rests on
                    "heat_up_rate": rate,
                    "dead_time": data.dead_time,
                    # what the night was worked out with (the forecast or the current value)
                    "outdoor": data.night_outdoor,
                    "outdoor_source": data.night_outdoor_source,
                    # the day setpoint the night sets back from, kept through the night
                    "comfort": data.comfort,
                    "predicted": predicted,
                    "lowest_room_temperature": float(options[CONF_MIN_ROOM_TEMP]),
                    # the room temperature the depth is predicted to follow (sensor plan_curve)
                    "curve": _night_curve(data.setback_inputs, data.window, depth),
                    # the mould limit the night was fixed with, kept through the night
                    "mould": {
                        "min_room_temperature": data.min_room_temperature,
                        "mould_min_temperature": data.mould_min_temperature,
                        "mould_min_area": data.mould_min_area,
                        "mould_raised": data.mould_raised,
                        "mould_no_outdoor": data.mould_no_outdoor,
                    },
                }
        return choice

    def _later_nights(
        self, data: DegreeDealerData, now: datetime, night_args: tuple[Any, ...], economics_args: tuple[Any, ...]
    ) -> list[dict[str, Any]]:
        """The nights after the coming one within the outlook (outlook.HOURS), planned as the coming night would be if it
        were fixed now: with that night's forecast, comfort, weekly plan, mould limit and heat-up rate, on a copy of the
        data (nothing stored changes). Only a preview for the plan shown: each night is fixed in the hour before it. A
        night the forecast does not cover has no plan; the cold spell and the summer stop as they are now.

        With the control on a night sets back from that evening's day temperature in the weekly plan: the coming night's
        comfort moved by how much it differs from the coming evening's (the rooms keep their offsets). A test night
        planned before counts as one more night at its depth, not judged (it has not happened yet), so the later nights
        go up step by step as the tests would."""
        if data.window is None:
            return []
        # real time, as outlook.py: a clock change must not move the end by an hour
        last = now.astimezone(dt_util.UTC) + timedelta(hours=OUTLOOK_HOURS)
        later: list[dict[str, Any]] = []
        house, special = house_plan(self.options), self.control.special_days()
        evening = level_at(house, data.window[0] - timedelta(minutes=1), special).day
        nights = list(self.learner.nights)
        # a test night that has ended but is still watched (learner.night) is not in the records yet; its depth is known
        # while it heats up after its end (heat_after_plan; with preheat the watch after the end is short)
        running = self.learner.night
        if running and running.get("plan") == "test" and all(night.get("start") != running.get("start") for night in nights):
            ended = next(
                (plan for plan in (self.learner.heat_after_plan, self.learner.night_plan) if plan and plan.get("start") == running.get("start")),
                None,
            )
            if ended and ended.get("depth"):
                nights.append({"start": ended["start"], "end": ended["end"], "depth": ended["depth"], "valid": True, "comfort_reached": None})
        coming = data.night_plan or data.night_preview
        if coming and coming.get("mode") == "test" and all(night.get("start") != coming["start"] for night in nights):
            nights.append({"start": coming["start"], "end": coming["end"], "depth": coming["depth"], "valid": True, "comfort_reached": None})
        window = next_window(data.window[1], *night_times(self.options))
        while window[0].astimezone(dt_util.UTC) < last:
            ahead = replace(
                data,
                setback=None,
                setback_options=[],
                setback_shadow=[],
                setback_inputs=None,
                model_best=None,
                depth_cap=None,
                mould_min_temperature=None,
                mould_min_room=None,
                mould_min_area=None,
                mould_raised=False,
                mould_no_outdoor=False,
            )
            comfort = None
            # only rooms Degree Dealer controls follow the weekly plan (as _wished_depth and _evening_comfort)
            if self.control.enabled and controlled_rooms(self.options) and data.comfort is not None:
                comfort = data.comfort + level_at(house, window[0] - timedelta(minutes=1), special).day - evening
            self._night_inputs(ahead, window, now, *night_args, ahead=True, comfort=comfort)
            if "return_tariff" in data.setback_missing:
                ahead.setback_missing.append("return_tariff")
            if ahead.night_outdoor is not None:
                self._night_economics(ahead, *economics_args)
                self._night_caps(ahead, nights)
                choice = self._night_choice(ahead, now, nights)
                if choice is not None and choice["mode"] == "test":
                    nights.append({"start": choice["start"], "end": choice["end"], "depth": choice["depth"], "valid": True, "comfort_reached": None})
                if choice is not None:
                    later.append(
                        {key: choice[key] for key in ("start", "end", "depth", "mode", "recovery_start", "warm_at", "outdoor", "comfort")}
                    )
            window = next_window(window[1], *night_times(self.options))
        return later

    def _plan_night(self, data: DegreeDealerData, now: datetime) -> None:
        """Fix the depth of the coming night an hour before it starts and keep it until it ends.

        The owner's automation applies it, so it must not move during the night. Trying setbacks
        picks the test depth step by step up (choose_test_depth); otherwise the most profitable depth within
        the cap that saves the minimum. Both stay within the settings and below a depth that kept
        missing comfort.
        """
        options = self.options
        learner = self.learner
        if data.window is None:
            return
        window_start, window_end = data.window
        self._night_caps(data)
        plan = learner.night_plan
        if plan is not None and (plan.get("start"), plan.get("end", window_end.isoformat())) != (window_start.isoformat(), window_end.isoformat()):
            if _heating_after(plan, now):
                learner.heat_after_plan = plan  # the night has ended, its heat-up after it has not
            # an earlier night, or the night's times were changed: a running one keeps its depth
            plan = learner.night_plan = moved_night(plan, window_start, window_end, now)
        # the weekly plan changes before a heat-up after the night is warm again (the night moved, the plan edited):
        # it ends there, for the plan, the ended night's and its record
        for running in (learner.night_plan, learner.heat_after_plan, learner.night):
            if running and running.get("heat_after") and (end := dt_util.parse_datetime(running.get("end") or "")) is not None:
                change = next_change(house_plan(options), end, self.control.special_days())
                cut_heat_up(running, change.at if change is not None else None)
        if learner.heat_after_plan is not None and not _heating_after(learner.heat_after_plan, now):
            learner.heat_after_plan = None
        data.heat_after = learner.heat_after_plan
        data.night_running = now >= window_start
        after = self._heat_after()
        # what the plan would be now: shown before the night, fixed once in time for the automation
        choice = self._night_choice(data, now)
        fixed = self._wished_depth(window_start) is not None and options[CONF_NIGHT_MODE] == NIGHT_PLAN
        if plan is not None and fixed and choice is not None and choice["mode"] != "test" and plan.get("depth") != choice["depth"]:
            # the night temperature was changed: planned anew, but not for a sensor that is gone for a moment. In the
            # night only one that was not lowered because of such a sensor
            unknown = plan.get("mode") == NIGHT_PLAN and plan.get("outdoor") is None
            if data.night_outdoor is not None and (not data.night_running or unknown):
                plan = learner.night_plan = None
        if plan is not None and choice is not None and not data.night_running and bool(plan.get("heat_after")) != after:
            # preheat was switched before the night: when to heat up is planned anew
            plan = learner.night_plan = None
        # a night without a plan by its start gets none: the automation has applied its own by then. The weekly
        # plan's temperature is applied by Degree Dealer itself: also from now on, once it is known outdoors
        deciding = window_start - PLAN_LEAD <= now < window_start or (data.night_running and fixed and data.night_outdoor is not None)
        if plan is None and deciding and choice is not None:
            plan = learner.night_plan = {**choice, "decided_at": now.isoformat()}
        data.night_plan = plan
        data.night_preview = None if plan is not None or data.night_running else choice
