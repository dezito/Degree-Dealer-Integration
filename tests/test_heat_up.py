"""The heat-up after a night: the heating's dead time and the rate at the night's outdoor temperature."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.helpers.template import Template

from custom_components.degree_dealer import dashboard as dd
from custom_components.degree_dealer.dashboard import MODEL, load_texts
from custom_components.degree_dealer.model import SetbackInputs, recovery_offset, simulate_setback
from custom_components.degree_dealer.nights import (
    DEAD_TIME_MAX,
    HeatUp,
    finish_night,
    heat_up_rate_at,
    learnt_heat_up,
    model_check,
    new_night,
    observe_night,
    recoverable_depth,
    recovery_start,
)

from .test_night_plan import _at, _refresh, _setup

TZ = ZoneInfo("Europe/Copenhagen")
START = datetime(2026, 1, 10, 21, 0, tzinfo=TZ)
END = datetime(2026, 1, 11, 7, 0, tzinfo=TZ)
STEP = timedelta(minutes=5)
NOW = END + timedelta(hours=4)


def _night(
    dead: float = 0.5,
    rate: float = 1.0,
    *,
    warm: bool = True,
    window_at: float | None = None,
    indoor_at=None,
    setpoint_at=None,
) -> dict:
    """A 2 K night: heating starts at 7.5 h, the house holds for dead hours, then rises at rate."""
    night = new_night(START, END, 22.0, 22.0, "advice", (START + timedelta(hours=7.5)).isoformat(), True)
    now = START
    while now < END + timedelta(hours=3):
        hours = (now - START).total_seconds() / 3600
        if indoor_at is not None:
            indoor = indoor_at(hours)
        elif hours < 7.5:
            indoor = 22.0 - 2.0 * min(hours / 5, 1.0)
        else:
            indoor = 20.0 + max(hours - 7.5 - dead, 0.0) * rate
            indoor = min(indoor, 22.0 if warm else 21.0)
        setpoint = setpoint_at(hours) if setpoint_at is not None else (22.0 if hours >= 7.5 else 20.0)
        observe_night(night, now, indoor, setpoint, 30.0, 0.0, window_at is not None and abs(hours - window_at) < 0.01, 0.3)
        now += STEP
    return finish_night(night)


def _total(record: dict) -> float:
    """From the start of heating until warm again, in hours."""
    return (datetime.fromisoformat(record["comfort_at"]) - datetime.fromisoformat(record["recovery_start"])).total_seconds() / 3600


def test_a_night_splits_its_heat_up_into_dead_time_and_rate() -> None:
    record = _night()
    # +0.2 K first seen at 8.25 h (20.25 °C), warm again at 9.75 h (21.75 °C): 1.5 K in 1.5 h
    assert record["heat_up_rate_after"] == 1.0
    # 0.75 h until then, less the 0.25 h the rate needs for the 0.25 K
    assert record["dead_time"] == 0.5
    assert record["heat_up_rate_after_bound"] is False
    # the whole recovery's rate has the dead time in it
    assert record["heat_up_rate"] == pytest.approx(1.75 / 2.25, abs=0.001)


def test_a_heat_up_without_a_dead_time_gives_zero() -> None:
    record = _night(dead=0.0, rate=1.0)
    assert record["dead_time"] == 0.0
    assert record["heat_up_rate_after"] == 1.0


def test_a_stepped_heat_up_on_a_house_still_cooling() -> None:
    """The owner's automation raises the setpoints 0.5 K every 30 minutes; the house cools on for a while."""

    def setpoint(hours: float) -> float:
        return 20.0 if hours < 7.5 else min(20.5 + 0.5 * int((hours - 7.5) / 0.5), 22.0)

    def indoor(hours: float) -> float:
        if hours < 7.5:
            return 22.0 - 2.0 * min(hours / 5, 1.0)
        if hours < 8.0:
            return 20.0 - 0.2 * (hours - 7.5)  # still cooling: 19.9 at 8 h
        return min(19.9 + 0.8 * max(hours - 8.25, 0.0), 22.0)

    record = _night(indoor_at=indoor, setpoint_at=setpoint)
    assert record["recovery_start"] == (START + timedelta(hours=7.5)).isoformat()
    # the time it cooled on and held is dead time; the rate after it is the house's
    assert record["dead_time"] == pytest.approx(0.75 + 0.1 / 0.8, abs=0.1)
    assert record["heat_up_rate_after"] == pytest.approx(0.8, abs=0.02)
    # the split predicts the night it came from: dead time plus the rise at the rate after it
    rise = record["measured"]["recovery_rise"]
    assert record["dead_time"] + rise / record["heat_up_rate_after"] == pytest.approx(_total(record), abs=0.1)


def test_a_jump_of_the_house_mean_does_not_make_it_faster() -> None:
    """A sensor dropping out lifts the mean 0.3 K in the first sample of the recovery."""

    def indoor(hours: float) -> float:
        if hours < 7.5:
            return 22.0 - 2.0 * min(hours / 5, 1.0)
        jump = 0.3 if hours > 7.5 else 0.0
        return min(20.0 + jump + max(hours - 8.0, 0.0) * 1.0, 22.0)

    record = _night(indoor_at=indoor)
    # the dead time is not seen, so the rate after it is slower than the house's 1 K/h
    assert record["dead_time"] == 0.0
    assert record["heat_up_rate_after"] < 1.0
    rise = record["measured"]["recovery_rise"]
    assert record["dead_time"] + rise / record["heat_up_rate_after"] >= _total(record) - 0.1


def test_a_dead_time_longer_than_the_maximum_gives_no_split() -> None:
    record = _night(dead=DEAD_TIME_MAX + 0.5, rate=1.0)
    assert record["heat_up_rate"] is not None  # the whole recovery still has a rate
    assert (record["dead_time"], record["heat_up_rate_after"]) == (None, None)


def test_no_split_without_a_rise_or_with_a_window() -> None:
    # never warm again: the rate so far, as a bound
    record = _night(warm=False)
    assert record["heat_up_rate_after_bound"] is True
    # 0.75 K from 20.25 °C at 8.25 h until the last sample, 5 minutes before the watch ends at 13 h
    assert record["heat_up_rate_after"] == pytest.approx(0.75 / (13 - 5 / 60 - 8.25), abs=0.002)
    # a window while heating up leaves the night out
    record = _night(window_at=8.5)
    assert (record["dead_time"], record["heat_up_rate_after"]) == (None, None)
    # it did not rise 0.2 K at all
    night = new_night(START, END, 22.0, 22.0, "advice", None, True)
    for minutes in range(0, 12 * 60, 5):
        hours = minutes / 60
        observe_night(night, START + timedelta(minutes=minutes), 20.0, 22.0 if hours >= 7.5 else 20.0, 30.0, 0.0, False, 0.3)
    record = finish_night(night)
    assert (record["dead_time"], record["heat_up_rate_after"]) == (None, None)


def test_a_night_stored_by_an_earlier_version_has_no_split() -> None:
    night = new_night(START, END, 22.0, 22.0, None)
    del night["dead_at"], night["indoor_dead"]
    observe_night(night, START, 22.0, 20.0, 30.0, 0.0, False, 0.3)
    assert finish_night(night)["dead_time"] is None


def _rated(
    day: int, rate: float = 0.8, *, dead: float | None = None, after: float | None = None, outdoor: float | None = 0.0, split: bool | None = None
) -> dict:
    """A rated night; without after an earlier version's (no split measured) unless split is True."""
    end = END - timedelta(days=day)
    night = {
        "start": (end - timedelta(hours=10)).isoformat(), "end": end.isoformat(), "valid": True,
        "heat_up_rate": rate, "heat_up_rate_bound": False, "outdoor": outdoor,
    }
    if after is not None or split:
        night.update({"dead_time": dead, "heat_up_rate_after": after, "heat_up_rate_after_bound": False})
    return night


def test_learnt_heat_up_uses_the_dead_time_once_three_nights_had_one() -> None:
    assert learnt_heat_up([_rated(1), _rated(2)], NOW) is None
    # two of five with a dead time: the whole recovery's rate and the fixed margin, as before
    nights = [_rated(5), _rated(4), _rated(3), _rated(2, dead=0.3, after=1.2), _rated(1, dead=0.5, after=1.0)]
    assert learnt_heat_up(nights, NOW) == HeatUp(rate=0.8, dead_time=None, outdoor=0.0, nights=5)
    # three: the slow end of each, the rate after the dead time and a long dead time
    nights[2] = _rated(3, dead=0.2, after=1.4, outdoor=6.0)
    heat_up = learnt_heat_up(nights, NOW)
    assert heat_up.dead_time == 0.4  # upper quartile of 0.3, 0.2, 0.5
    assert heat_up.rate == 1.1  # lower quartile of 1.2, 1.4, 1.0
    assert (heat_up.outdoor, heat_up.nights) == (2.0, 3)
    # an implausible dead time is not used
    nights[2] = _rated(3, dead=DEAD_TIME_MAX + 1, after=1.4)
    assert learnt_heat_up(nights, NOW).dead_time is None
    # a night this version measured without a split counts against it unless the split explains it
    nights[2] = _rated(3, dead=0.2, after=1.4)
    nights[0] = _rated(5, split=True)
    assert learnt_heat_up(nights, NOW) == HeatUp(rate=0.8, dead_time=None, outdoor=0.0, nights=5)
    # a shallow night (0.4 K in 0.7 h): 0.4 h + 0.4 K at 1.1 K/h is 0.76 h, early enough
    nights[0]["measured"] = {"recovery_rise": 0.4, "recovery_hours": 0.7, "recovery_bound": False}
    assert learnt_heat_up(nights, NOW).dead_time == 0.4
    # a slow one (0.4 K in 1.5 h, or not warm again after 1.5 h with 0.2 K so far): heating would start too late
    nights[0]["measured"] = {"recovery_rise": 0.4, "recovery_hours": 1.5, "recovery_bound": False}
    assert learnt_heat_up(nights, NOW).dead_time is None
    nights[0]["measured"] = {"recovery_rise": 0.2, "recovery_hours": 1.5, "recovery_bound": True}
    assert learnt_heat_up(nights, NOW).dead_time is None


def _limited(tonight, first: str = "rate") -> tuple:  # type: ignore[no-untyped-def]
    """The rate (or slope) and what held tonight's rate back."""
    return getattr(tonight, first), tonight.limit


def test_the_rate_follows_a_colder_night_by_the_time_constant() -> None:
    heat_up = HeatUp(rate=1.0, dead_time=None, outdoor=5.0, nights=3)
    nights = [_rated(day, outdoor=5.0) for day in (1, 2, 3)]
    colder = heat_up_rate_at(heat_up, nights, NOW, -5.0, 50.0)
    # 10 K colder at 1/50 K/h per K
    assert (colder.rate, colder.slope, colder.source, colder.limit) == (0.8, 0.02, "time_constant", None)
    # a warmer night is not made faster without nights that show it
    assert heat_up_rate_at(heat_up, nights, NOW, 15.0, 50.0).rate == 1.0
    # no outdoor temperature, none for the learnt nights, or no time constant: as learnt
    assert heat_up_rate_at(heat_up, nights, NOW, None, 50.0).rate == 1.0
    assert heat_up_rate_at(HeatUp(1.0, None, None, 3), nights, NOW, -5.0, 50.0).rate == 1.0
    assert heat_up_rate_at(heat_up, nights, NOW, -5.0, None).source is None
    # a short time constant's slope at its limit matters only for a colder night
    assert _limited(heat_up_rate_at(heat_up, nights, NOW, 15.0, 5.0)) == (1.0, None)
    # never below the slowest plausible rate, and a short time constant gives at most 0.1 K/h per K
    assert _limited(heat_up_rate_at(heat_up, nights, NOW, -60.0, 5.0)) == (0.05, "range")
    assert _limited(heat_up_rate_at(heat_up, nights, NOW, -1.0, 5.0)) == (0.4, "slope")


OUTDOORS = (-4, -2, 0, 2, 4, 6)


def _after(rate_at, outdoors=OUTDOORS, days=None) -> list[dict]:
    """Nights with a dead time, the rate after it rate_at(outdoor)."""
    days = days or range(1, len(outdoors) + 1)
    return [_rated(day, rate=0.5, dead=0.3, after=round(rate_at(outdoor), 3), outdoor=outdoor) for day, outdoor in zip(days, outdoors)]


def test_the_rate_follows_the_outdoor_temperature_the_nights_show() -> None:
    # six nights from -4 to 6 °C: 0.02 K/h faster per K warmer
    nights = _after(lambda outdoor: 0.6 + 0.02 * outdoor)
    heat_up = HeatUp(rate=0.6, dead_time=0.3, outdoor=0.0, nights=5)
    tonight = heat_up_rate_at(heat_up, nights, NOW, 4.0, 50.0)
    assert (tonight.rate, tonight.slope, tonight.source, tonight.limit) == (0.68, 0.02, "nights", None)
    # faster only within the outdoor temperatures measured, slower beyond them too (the dashboard
    # says what held the rate back from the slope)
    assert _limited(heat_up_rate_at(heat_up, nights, NOW, 16.0, 50.0)) == (0.72, "measured")
    assert _limited(heat_up_rate_at(heat_up, nights, NOW, -10.0, 50.0)) == (0.4, None)
    # the evening's temperature (no forecast) makes it slower only
    assert _limited(heat_up_rate_at(heat_up, nights, NOW, 4.0, 50.0, faster=False)) == (0.6, "forecast")
    assert heat_up_rate_at(heat_up, nights, NOW, -10.0, 50.0, faster=False).rate == 0.4
    # a plant whose supply more than makes up for the cold: colder is faster, warmer slower
    falling = _after(lambda outdoor: 0.6 - 0.02 * outdoor)
    assert heat_up_rate_at(heat_up, falling, NOW, -10.0, 50.0).rate == 0.68
    assert heat_up_rate_at(heat_up, falling, NOW, 16.0, 50.0).rate == 0.28
    # too small a spread: the time constant, only colder
    narrow = _after(lambda outdoor: 0.6 + 0.02 * outdoor, [outdoor / 5 for outdoor in OUTDOORS])
    assert heat_up_rate_at(heat_up, narrow, NOW, 4.0, 50.0).source == "time_constant"
    # nights older than 30 days are another season's plant
    old = _after(lambda outdoor: 0.6 + 0.02 * outdoor, days=range(26, 32))
    assert heat_up_rate_at(heat_up, old, NOW, 4.0, 50.0).source == "time_constant"
    # a steep slope is noise: at most 0.1 K/h per K, and at most a quarter faster than learnt
    steep = _after(lambda outdoor: 1.0 + 0.3 * max(outdoor, 0))
    steady = HeatUp(1.0, 0.3, 0.0, 5)
    assert _limited(heat_up_rate_at(steady, steep, NOW, 1.0, 50.0), "slope") == (0.1, "slope")
    # the quarter cap after the slope's limit: the last limit that applied
    assert _limited(heat_up_rate_at(steady, steep, NOW, 6.0, 50.0)) == (1.25, "faster")
    # at the learnt nights' outdoor temperature the slope's limit makes no difference
    assert _limited(heat_up_rate_at(steady, steep, NOW, 0.0, 50.0)) == (1.0, None)
    # a falling plant's slope at its limit too
    falling_steep = _after(lambda outdoor: 1.6 - 0.2 * outdoor)
    assert _limited(heat_up_rate_at(steady, falling_steep, NOW, -2.0, 50.0), "slope") == (-0.1, "slope")
    # a fast house: tonight's rate at the highest plausible rate
    fast = _after(lambda outdoor: 2.6 + 0.05 * outdoor)
    assert _limited(heat_up_rate_at(HeatUp(2.9, 0.3, 0.0, 5), fast, NOW, 6.0, 50.0)) == (3.0, "range")


def test_the_fit_uses_the_rates_after_the_dead_time_when_one_is_learnt() -> None:
    nights = _after(lambda outdoor: 1.0 + 0.05 * outdoor)
    tonight = heat_up_rate_at(HeatUp(1.0, 0.3, 0.0, 5), nights, NOW, 2.0, 50.0)
    assert (tonight.rate, tonight.slope) == (1.1, 0.05)
    # without a learnt dead time the whole recoveries' rates are not fitted (the dead time is in them)
    whole = [{**night, "heat_up_rate": night["heat_up_rate_after"]} for night in nights]
    assert heat_up_rate_at(HeatUp(1.0, None, 0.0, 5), whole, NOW, 2.0, 50.0).source == "time_constant"
    # nights without a split are not fitted
    mixed = nights[:3] + [_rated(day, outdoor=outdoor) for day, outdoor in zip((4, 5, 6), (2, 4, 6))]
    assert heat_up_rate_at(HeatUp(1.0, 0.3, 0.0, 5), mixed, NOW, 2.0, 50.0).source == "time_constant"


def test_the_recovery_start_and_the_economics_use_the_dead_time() -> None:
    # the setback / the rate, then the dead time and 20 minutes instead of 30 minutes
    assert recovery_offset(8.0, 2.0, 1.0) == 5.5
    assert recovery_offset(8.0, 2.0, 1.0, 0.4) == pytest.approx(8.0 - 2.0 - 0.4 - 1 / 3)
    assert recovery_start(START, END, 2.0, 1.0, 0.4) == END - timedelta(hours=2, minutes=44)
    assert recoverable_depth(START, END, 1.0, 1.0) == 6.5
    inputs = SetbackInputs(
        comfort=22.0, outdoor=0.0, hours=10.0, ua=200.0, time_constant=30.0, heat_up_rate=1.0, heat_price=1.0,
        return_penalty=0.0, recovery_return_rise=0.0, min_room_temperature=16.0,
    )
    without = simulate_setback(inputs, 2.0)
    with_dead = simulate_setback(replace(inputs, dead_time=0.5), 2.0)
    # the house holds while the radiators warm up, then rises: heating starts earlier and lasts longer
    assert with_dead.recovery_hours > without.recovery_hours
    assert with_dead.lowest_temperature <= without.lowest_temperature


def test_the_model_check_adds_the_dead_time() -> None:
    planned = (START + timedelta(hours=7.5)).isoformat()
    night = {
        "date": "2026-01-10", "depth": 2.0, "valid": True, "reason": None, "planned_recovery": planned, "recovery_start": planned,
        "predicted": {"depth": 2.0, "drop": 2.0, "saving_kwh": 1.0, "ua": 200.0, "heat_up_rate": 1.0, "rate_learnt": True, "dead_time": 0.5},
        "measured": {"drop": 2.0, "kelvin_hours": 5.0, "recovery_hours": 2.25, "recovery_rise": 1.75, "recovery_bound": False},
    }
    assert model_check([night])["recovery_hours"]["predicted"] == 2.25


async def test_the_plan_uses_the_dead_time_and_the_night_outdoor_temperature(hass: HomeAssistant, entry, freezer) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, "manual_heat_loss_coefficient": 200.0})
    await _setup(hass, entry, freezer, _at(10, 18))
    coordinator = entry.runtime_data
    for room in coordinator.learner.rooms.values():
        room.time_constant = 30.0
    # three nights at 6 °C with a 0.4 h dead time and 1.2 K/h after it; tonight 0 °C (the sensor)
    coordinator.learner.nights = [
        {"start": _at(day, 21).isoformat(), "end": _at(day + 1, 7).isoformat(), "depth": 1.0, "valid": True,
         "comfort_reached": True, "heat_up_rate": 1.0, "dead_time": 0.4, "heat_up_rate_after": 1.2, "outdoor": 6.0}
        for day in (5, 6, 7)
    ]
    await _refresh(hass, entry, freezer, _at(10, 20, 30))
    data = coordinator.data
    assert (data.dead_time, data.heat_up_base, data.heat_up_outdoor) == (0.4, 1.2, 6.0)
    # 6 K colder at 1/30 K/h per K
    assert (data.heat_up_rate, data.heat_up_slope_source) == (1.0, "time_constant")
    plan = coordinator.learner.night_plan
    assert plan["depth"] > 0
    assert (plan["heat_up_rate"], plan["dead_time"]) == (1.0, 0.4)
    assert datetime.fromisoformat(plan["recovery_start"]) == recovery_start(_at(10, 21), _at(11, 7), plan["depth"], 1.0, 0.4)
    assert (plan["heat_after"], datetime.fromisoformat(plan["warm_at"])) == (False, _at(11, 7))
    assert plan["predicted"]["dead_time"] == 0.4
    attributes = hass.states.get("sensor.degree_dealer_heat_up_rate").attributes
    assert float(hass.states.get("sensor.degree_dealer_heat_up_rate").state) == 1.0
    assert (attributes["learnt_rate"], attributes["learnt_outdoor"], attributes["dead_time"]) == (1.2, 6.0, 0.4)
    assert (attributes["slope"], attributes["slope_source"], attributes["night_outdoor"]) == (0.0333, "time_constant", 0.0)

    texts = load_texts("en")
    model = dd._fill(MODEL, texts, heat_loss="sensor.degree_dealer_heat_loss_coefficient", tau="sensor.degree_dealer_cooling_time_constant",
                     heat_up="sensor.degree_dealer_heat_up_rate", learning="sensor.degree_dealer_days_learnt")
    rendered = Template(model, hass).async_render(parse_result=False)
    for expected in (
        "| Dead time of the heating | 0.4 h |",
        "| Heat-up rate learnt | 1.2 K/h (at 6.0 °C) |",
        "| Heat-up rate per K outdoor | 0.0333 K/h/K (from the time constant, only colder) |",
    ):
        assert expected in rendered, rendered


async def test_only_a_forecast_makes_the_heat_up_faster(hass: HomeAssistant, entry, freezer) -> None:
    """The fit says a warmer night heats up faster; the evening's outdoor temperature must not use that."""
    hass.config_entries.async_update_entry(entry, options={**entry.options, "manual_heat_loss_coefficient": 200.0})
    await _setup(hass, entry, freezer, _at(10, 18))
    coordinator = entry.runtime_data
    # six nights from -12 to -2 °C, 0.05 K/h faster per K warmer; the last five learn 0.9 K/h at -6 °C
    coordinator.learner.nights = [
        {"start": _at(day, 21).isoformat(), "end": _at(day + 1, 7).isoformat(), "depth": 1.0, "valid": True,
         "comfort_reached": True, "heat_up_rate": 0.7, "dead_time": 0.3,
         "heat_up_rate_after": round(1.0 + 0.05 * (outdoor + 6), 3), "outdoor": float(outdoor)}
        for day, outdoor in zip(range(3, 9), (-12, -10, -8, -6, -4, -2))
    ]
    await _refresh(hass, entry, freezer, _at(10, 20, 30))
    data = coordinator.data
    assert (data.heat_up_base, data.heat_up_outdoor, data.dead_time) == (0.9, -6.0, 0.3)
    # tonight 0 °C from the sensor, not a forecast: the learnt rate, not 1.1 K/h
    assert (data.night_outdoor_source, data.heat_up_slope_source, data.heat_up_rate) == ("current", "nights", 0.9)
    # with a forecast of -2 °C: 0.9 + 0.05 × 4
    coordinator.night_forecast = lambda start, end, now, outdoor_now: -2.0
    await _refresh(hass, entry, freezer, _at(10, 20, 35))
    assert (coordinator.data.night_outdoor_source, coordinator.data.heat_up_rate) == ("forecast", 1.1)


async def test_the_dashboard_without_a_learnt_heat_up(hass: HomeAssistant) -> None:
    hass.states.async_set("sensor.test_heat_up", "1.0", {"learnt": False, "learnt_rate": None, "dead_time": None, "slope_source": None})
    model = dd._fill(MODEL, load_texts("en"), heat_loss="sensor.x", tau="sensor.y", heat_up="sensor.test_heat_up", learning="sensor.z")
    rendered = Template(model, hass).async_render(parse_result=False)
    for expected in ("| Dead time of the heating | - h |", "| Heat-up rate learnt | - |", "| Heat-up rate per K outdoor | - |"):
        assert expected in rendered, rendered
    # a learnt slope that tonight's rate did not follow all the way
    texts = load_texts("en")
    for limit in ("slope", "measured", "faster", "forecast", "range"):
        key = f"limit_{limit}"
        hass.states.async_set("sensor.test_heat_up", "0.6", {"slope": 0.02, "slope_source": "nights", "limit": limit})
        rendered = Template(model, hass).async_render(parse_result=False)
        assert f"| Heat-up rate per K outdoor | 0.02 K/h/K (from the nights; {texts[key]}) |" in rendered, rendered
    hass.states.async_set("sensor.test_heat_up", "0.6", {"slope": 0.02, "slope_source": "nights", "limit": None})
    assert "| Heat-up rate per K outdoor | 0.02 K/h/K (from the nights) |" in Template(model, hass).async_render(parse_result=False)
