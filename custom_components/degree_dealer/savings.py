"""Pure logic of what the lower temperatures save: how much colder the house was than its day temperature, and what
the heat would have cost without it.

The meter cannot tell what a house kept warm would have used, so it is an estimate: the kelvin the rooms were below
their day temperature (measured) times the heat loss coefficient (learnt from the meter). In doubt a room counts for
nothing: before it is known what it would have had, with a window open, and when something else keeps it cold.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
import math
from typing import Any

from .model import SetbackInputs, return_tariff_cost

LOWERED = 0.25  # K the setpoint is below the day temperature: a smaller difference is no lowering
REACHED = 0.3  # K below the day temperature: warm again
RECOVERY_MAX = timedelta(hours=12)  # a room still colder this long after is cold for another reason
RISE = 0.1  # K
STALLED = timedelta(hours=2)  # no warmer for this long: it is as warm as it gets
# a gradual heat-up of the user's own automation is over by then: a setpoint still low is the room's new day temperature
STILL_LOW_MAX = timedelta(hours=3)
KEEP = timedelta(days=1)  # without a sample for longer, nothing is known of the lowering any more
FROST_MAX = 10.0  # °C: a lower setpoint is a window, frost or a stopped heating, not a lower temperature
TYPICAL_TIME_CONSTANT = 50.0  # h, until the house's own is learnt
SLOW_TIME_CONSTANT = 150.0  # h, the same for a rough estimate, which nothing measured holds back: a slow house saves less
HOT_WATER_SHARE = 0.2  # of a day's heat, while the house's own is not known
ROUGH_DIFFERENCE_MIN = 5.0  # K between inside and outside: with less the day's heat says nothing of the house
DAYS_SHOWN = 60
MONTHS_SHOWN = 24


@dataclass(frozen=True, slots=True)
class Lowering:
    """One room at one moment."""

    gap: float = 0.0  # K below what it would have had
    regained: float = 0.0  # K it rose since the last sample, heated back up
    recovering: bool = False


NOTHING = Lowering()


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value) else None


def _at(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None


def track_lowering(
    state: dict[str, Any],
    now: datetime,
    temperature: float | None,
    setpoint: float | None,
    day: float | None,
    paused: bool = False,
    cooling: float | None = None,
) -> tuple[dict[str, Any], Lowering]:
    """The room's running lowering ({}: none) and what it gives at this sample.

    day: the day temperature the room would have now, None while it has none to count from (then only a lowering
    already running goes on, as over: heating back up). It counts from the setpoint going below the day temperature until the
    room is warm again. A room that was already colder as it began keeps that distance: it would have been as cold
    without the lowering. paused: a window is open. cooling: the K/h the room cools by itself (None: no limit); what it
    falls faster than that is not counted, as a window that nothing reports gives."""
    seen = _at(state.get("seen"))
    known = [_number(state.get(key)) for key in ("day", "missing", "low_setpoint", "setpoint", "last", "low", "peak")]
    if seen is None or None in known or not timedelta(0) <= now - seen <= KEEP:
        state = {}
    if paused or setpoint is not None and setpoint < FROST_MAX:
        return ({**state, "aired": True} if state else {}), NOTHING
    if temperature is None or setpoint is None:
        return state, NOTHING
    over = day is None
    if day is None:
        day = state.get("day")
    if day is None:
        return {}, NOTHING
    low = setpoint < day - LOWERED
    lowered = low and not over
    if not state:
        if not lowered:
            return {}, NOTHING
        state = {"missing": max(day - temperature, 0.0), "low_setpoint": setpoint, "setpoint": setpoint, "low": temperature, "peak": temperature}
    state = {**state, "day": day, "seen": now.isoformat()}
    counted = temperature  # how cold the room is taken to be
    if state.pop("aired", False):
        # what the window cooled is no saving: the room would have been aired without the lowering too
        state["missing"] += max(state["last"] - temperature, 0.0)
        state.update(low=temperature, peak=temperature)
    elif cooling is not None and seen is not None and "last" in state:
        counted = max(temperature, state["last"] - cooling * ((now - seen) / timedelta(hours=1)))
    state["last"] = counted
    if setpoint < state["setpoint"] - LOWERED:
        state.update(low_setpoint=setpoint, low=temperature, peak=temperature)  # lowered again
    state["setpoint"] = setpoint
    # also a gradual heat-up, whose steps are still below the day temperature
    recovering = not lowered or setpoint > state["low_setpoint"] + LOWERED
    if not recovering or temperature < state["low"]:
        state.update(low=temperature, peak=temperature)  # it still falls before the radiators are warm
    regained = max(temperature - state["peak"], 0.0)
    state["peak"] = max(state["peak"], temperature)
    if lowered:
        for key in ("raised", "risen", "risen_at"):
            state.pop(key, None)
    else:
        raised = _at(state.setdefault("raised", now.isoformat()))
        if state["peak"] >= state.get("risen", -math.inf) + RISE:
            state.update(risen=state["peak"], risen_at=now.isoformat())
        risen = _at(state.get("risen_at"))
        if (
            temperature >= day - state["missing"] - REACHED
            or raised is None
            or risen is None
            or now - raised > (STILL_LOW_MAX if low else RECOVERY_MAX)
            or now - risen > STALLED
        ):
            return {}, Lowering(regained=regained)
    return state, Lowering(max(day - state["missing"] - counted, 0.0), regained, recovering)


def house_lowering(rooms: list[tuple[bool, Lowering]]) -> tuple[float, float, float] | None:
    """The house's K below, K regained and share heating back up: means over the rooms with a temperature, as the
    indoor temperature the heat loss is learnt with. rooms: whether it is known what the room would have had, and its
    sample. None when no room is known."""
    if not any(known for known, _ in rooms):
        return None
    count = len(rooms)
    return (
        sum(item.gap for _, item in rooms) / count,
        sum(item.regained for _, item in rooms) / count,
        sum(item.recovering for _, item in rooms) / count,
    )


@dataclass(frozen=True, slots=True)
class Day:
    """A metered day: its heat, and the heat and the money the lowering saved."""

    day: date
    kwh: float
    saved_kwh: float | None = None  # None: not known how much colder the house was
    saved_cost: float | None = None  # less the return tariff the heating back up costs; None: that is not known
    outdoor: float | None = None
    estimated: bool = False  # from the hourly room temperatures of a day before the recorded states (earlier.py)
    assumed: bool = False  # roughly: the thermostats' usual setback, or the heat loss from the day's own heat (rough_day)
    setpoint_mean: float | None = None  # °C over the day, the thermostats' mean
    setpoint_drop: float | None = None  # K it was lowered
    setpoint_assumed: bool = False  # the thermostats' usual ones, not that day's


def saved_days(
    records: list[tuple[date, dict[str, Any], float]],
    ua: float,
    time_constant: float | None,
    heat_price: float,
    inputs: SetbackInputs,
    tariff_missing: bool = False,
) -> list[Day]:
    """The days with a known lowering (learning.HouseLearner.lowering_days). inputs: today's return tariff
    (return_tariff_cost); the prices are today's for every day."""
    charged = tariff_missing or return_tariff_cost(inputs, 1.0) > 0
    days = []
    for day, record, kwh in records:
        lowered, regained, recovering = (_number(record.get(key)) for key in ("lowered", "regained", "recovering"))
        if lowered is None or regained is None or recovering is None:
            continue
        saved = ua * lowered * 24 / 1000
        cost: float | None = saved * heat_price
        if charged and (regained > 0 or recovering > 0):
            if time_constant is None or tariff_missing:
                cost = None
            else:
                loss = max(record["indoor"] - record["outdoor"], 0.0) * 24 * recovering
                cost = saved * heat_price - return_tariff_cost(inputs, ua * (time_constant * regained + loss) / 1000)
        days.append(Day(day, kwh, saved, cost, record["outdoor"], bool(record.get("estimated"))))
    return days


def rough_day(
    day: date,
    kwh: float,
    outdoor: float,
    indoor: float,
    lowering: dict[str, float],
    ua: float | None,
    base: float | None,
    time_constant: float | None,
    heat_price: float,
    inputs: SetbackInputs,
    tariff_missing: bool = False,
) -> Day | None:
    """A day whose lowering or heat loss coefficient is not measured: what the meter's heat of that very day says a kelvin costs,
    or the coefficient when it is known and gives less. base: the kWh a day that are not heating (hot water)."""
    difference = indoor - outdoor
    lowered, regained, recovering = (_number(lowering.get(key)) for key in ("lowered", "regained", "recovering"))
    if difference < ROUGH_DIFFERENCE_MIN or lowered is None or regained is None or recovering is None:
        return None
    heat = max(kwh - (HOT_WATER_SHARE * kwh if base is None else base), 0.0)
    loss = heat * 1000 / 24 / difference  # W/K
    loss = loss if ua is None else min(loss, ua)
    saved = loss * lowered * 24 / 1000
    cost: float | None = saved * heat_price
    if regained > 0 or recovering > 0:
        put_back = loss * ((time_constant or SLOW_TIME_CONSTANT) * regained + difference * 24 * recovering) / 1000
        cost = None if tariff_missing else saved * heat_price - return_tariff_cost(inputs, put_back)
    return Day(day, kwh, saved, cost, outdoor, bool(lowering.get("estimated")), True)


def metered(kwh: dict[date, float], saved: list[Day], outdoor: dict[date, float]) -> list[Day]:
    """Every day the meter has, oldest first, with what it saved where that is known."""
    known = {day.day: day for day in saved}
    return [known.get(day) or Day(day, value, outdoor=outdoor.get(day)) for day, value in sorted(kwh.items())]


def _money(value: float | None) -> float | None:
    return None if value is None else round(value, 2)


def _total(days: list[Day], heat_price: float) -> dict[str, Any]:
    """days: those of the meter, counted: those whose saving is known. The others count with their cost and as
    nothing saved, so the cost without the lowering is rather too low."""
    counted = [day for day in days if day.saved_kwh is not None]
    kwh, saved = sum(day.kwh for day in days), sum(day.saved_kwh or 0.0 for day in counted)
    money = None if not counted or any(day.saved_cost is None for day in counted) else sum(day.saved_cost or 0.0 for day in counted)
    base = sum(day.kwh for day in counted) + saved
    cost = kwh * heat_price
    return {
        "days": len(days),
        "counted": len(counted),
        "estimated": sum(day.estimated for day in counted),
        "assumed": sum(day.assumed for day in counted),
        "kwh": round(kwh, 1),
        "saved_kwh": round(saved, 1) if counted else None,
        "cost": round(cost, 2),
        "cost_without": _money(None if money is None else cost + money),
        "saved_cost": _money(money),
        # of the counted days' heat without the lowering
        "percent": round(100 * saved / base) if base > 0 else None,
    }


def summary(days: list[Day], heat_price: float, today: date) -> dict[str, Any]:
    """The heat and its cost, with and without the lower temperatures: the calendar year, everything, the last
    months and the last days, newest first. year: None before its first day, since: its first counted day."""
    days = [day for day in days if day.day <= today]
    year = [day for day in days if day.day.year == today.year]
    since = next((day.day.isoformat() for day in year if day.saved_kwh is not None), None)
    months: dict[str, list[Day]] = {}
    for day in days:
        months.setdefault(day.day.isoformat()[:7], []).append(day)
    return {
        "year": {"since": since, **_total(year, heat_price)} if year else None,
        "total": _total(days, heat_price) if days else None,
        "months": [{"month": month, **_total(items, heat_price)} for month, items in sorted(months.items(), reverse=True)][:MONTHS_SHOWN],
        "history": [
            {
                "date": day.day.isoformat(),
                "outdoor": None if day.outdoor is None else round(day.outdoor, 1),
                "setpoint_mean": None if day.setpoint_mean is None else round(day.setpoint_mean, 1),
                "setpoint_drop": None if day.setpoint_drop is None else round(day.setpoint_drop, 1),
                "setpoint_assumed": day.setpoint_assumed,
                "assumed": day.assumed,
            }
            | {key: value for key, value in _total([day], heat_price).items() if key in ("kwh", "saved_kwh", "cost", "cost_without", "saved_cost")}
            for day in reversed(days[-DAYS_SHOWN:])
        ],
    }
