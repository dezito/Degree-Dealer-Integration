"""Pure logic of the house's weekly plan: what it gives now and next, and acting before a change.

Each weekday has a day, a night and an away temperature (the base temperatures), when its night starts and ends,
and periods in which the house is expected to be empty: those have the away temperature. Every room follows it
with its own offset. All of it is in the entry's options (const.WEEK_KEYS); the time and number entities and the
action set_weekly_plan change the same values.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
import math
import re
from typing import Any

from .const import (
    CONF_AWAY_PERIODS,
    CONF_AWAY_TEMPERATURE,
    CONF_DAY_TEMPERATURE,
    CONF_NIGHT_END,
    CONF_NIGHT_START,
    CONF_NIGHT_TEMPERATURE,
    WEEKDAYS,
    night_times,
)

DAY_MINUTES = 24 * 60
MAX_PERIODS = 6  # a day

PREHEAT = "preheat"
EARLY_STOP = "early_stop"
PREHEAT_MAX = 6.0  # h before the change
EARLY_STOP_MAX = 2.0  # h
EARLY_STOP_DROP = 0.5  # K the room may be below its temperature at the change
REACHED = 0.3  # K
CHANGE = 0.25  # K: a smaller difference is no change to act ahead of

_TIME = re.compile(r"^(\d{1,2}):(\d{2})(?::00)?$")


@dataclass(frozen=True, slots=True)
class Level:
    """What the plan gives outside the night, before a room's offset."""

    away: bool
    temperature: float
    day: float  # the day temperature then


@dataclass(frozen=True, slots=True)
class Change:
    at: datetime  # UTC
    level: Level


@dataclass(frozen=True, slots=True)
class HousePlan:
    """Seven of each, Monday first; the temperatures in °C, a period as [start, end] in minutes."""

    starts: tuple[time, ...]
    ends: tuple[time, ...]
    day: tuple[float, ...]
    night: tuple[float, ...]
    away: tuple[float, ...]
    periods: tuple[list[list[int]], ...]


def minutes(value: Any, end: bool = False) -> int:
    """"06:30" in minutes; midnight as an end is the end of the day. ValueError for anything else."""
    match = _TIME.match(value) if isinstance(value, str) else None
    if match is None:
        raise ValueError(f"not a time in whole minutes: {value}")
    minute, total = int(match[2]), int(match[1]) * 60 + int(match[2])
    if end and total == 0:
        total = DAY_MINUTES
    if minute > 59 or total > DAY_MINUTES or (total == DAY_MINUTES and not end):
        raise ValueError(f"not a time of the day: {value}")
    return total


def clock(total: int) -> str:
    return f"{total // 60:02d}:{total % 60:02d}"


def parse_periods(periods: Any) -> list[list[int]]:
    """A day's away periods as the action gives them ({from, to}). ValueError when they are not usable."""
    if not isinstance(periods, list) or len(periods) > MAX_PERIODS:
        raise ValueError("the periods are a list")
    day = []
    for period in periods:
        if not isinstance(period, dict) or period.keys() != {"from", "to"}:
            raise ValueError("a period has from and to")
        start, end = minutes(period["from"]), minutes(period["to"], end=True)
        if end <= start:
            raise ValueError("a period ends after its start")
        day.append([start, end])
    day.sort()
    if any(before[1] > after[0] for before, after in zip(day, day[1:])):
        raise ValueError("the periods overlap")
    return day


def _stored_periods(options: dict[str, Any], day: str) -> list[list[int]]:
    try:
        return parse_periods([{"from": start, "to": end} for start, end in options[CONF_AWAY_PERIODS][day]])
    except (KeyError, TypeError, ValueError):
        return []


def house_plan(options: dict[str, Any]) -> HousePlan:
    """The plan from the entry's options; a day without its own value has the general one."""
    day, night, away = (
        tuple(float(options.get(f"{key}_{name}", options[key])) for name in WEEKDAYS)
        for key in (CONF_DAY_TEMPERATURE, CONF_NIGHT_TEMPERATURE, CONF_AWAY_TEMPERATURE)
    )
    starts, ends = night_times(options)
    return HousePlan(starts, ends, day, night, away, tuple(_stored_periods(options, name) for name in WEEKDAYS))


# the fields of a day in the action, besides away_periods: the option and whether it is a time
FIELDS = {
    "night_end": (CONF_NIGHT_END, True),
    "night_start": (CONF_NIGHT_START, True),
    "day_temperature": (CONF_DAY_TEMPERATURE, False),
    "night_temperature": (CONF_NIGHT_TEMPERATURE, False),
    "away_temperature": (CONF_AWAY_TEMPERATURE, False),
}


def parse_week(options: dict[str, Any], days: dict[str, Any], celsius: Callable[[float], float] = float) -> dict[str, Any]:
    """The options with new values for some fields of some days, as the action gives them. ValueError when
    one is not usable: nothing is changed then."""
    if not days:
        raise ValueError("no day")
    periods = dict(options.get(CONF_AWAY_PERIODS) or {})
    changed = dict(options)
    for name, fields in days.items():
        if name not in WEEKDAYS or not isinstance(fields, dict) or not fields.keys() <= {*FIELDS, "away_periods"}:
            raise ValueError("a day has times, temperatures and away_periods")
        for field, value in fields.items():
            if field == "away_periods":
                periods[name] = [[clock(start), clock(end)] for start, end in parse_periods(value)]
                continue
            key, is_time = FIELDS[field]
            if is_time:
                changed[f"{key}_{name}"] = f"{clock(minutes(value))}:00"
                continue
            temperature = round(celsius(float(value)), 2)
            if not 5.0 <= temperature <= 30.0:  # not a number fails too
                raise ValueError("a temperature is between 5 and 30 °C")
            changed[f"{key}_{name}"] = temperature
    changed[CONF_AWAY_PERIODS] = periods
    return changed


def show_week(plan: HousePlan, shown: Callable[[float], float] = float) -> dict[str, dict[str, Any]]:
    """The plan as the action takes it."""
    return {
        name: {
            "night_end": plan.ends[index].strftime("%H:%M"),
            "night_start": plan.starts[index].strftime("%H:%M"),
            "day_temperature": shown(plan.day[index]),
            "night_temperature": shown(plan.night[index]),
            "away_temperature": shown(plan.away[index]),
            "away_periods": [{"from": clock(start), "to": clock(end)} for start, end in plan.periods[index]],
        }
        for index, name in enumerate(WEEKDAYS)
    }


def plan_date(plan: HousePlan, at: datetime) -> date:
    """The day a local time belongs to: after midnight still the day before, until a night that starts then."""
    before = at.date() - timedelta(days=1)
    starts = plan.starts[before.weekday()]
    return before if starts.hour < 12 and at.time() < starts else at.date()


def night_base(plan: HousePlan, start: datetime, special: dict[date, int]) -> float:
    """The night temperature of a night: the one of the day before it, or of the weekday a day off follows."""
    day = start.date() - timedelta(days=1) if start.hour < 12 else start.date()
    return plan.night[special.get(day, day.weekday())]


def level_at(plan: HousePlan, at: datetime, special: dict[date, int]) -> Level:
    """What the plan gives at a local time outside the night. special: days that follow another weekday (a day off)."""
    day = plan_date(plan, at)
    index = special.get(day, day.weekday())
    now = at.hour * 60 + at.minute + (DAY_MINUTES if day != at.date() else 0)
    comfort = plan.day[index]
    if any(start <= now < end for start, end in plan.periods[index]):
        return Level(True, min(plan.away[index], comfort), comfort)
    return Level(False, comfort, comfort)


def next_change(plan: HousePlan, now: datetime, special: dict[date, int]) -> Change | None:
    """The next time the plan gives something else than at now (local time), within a week."""
    current = level_at(plan, now, special)
    for ahead in range(8):
        day = now.date() + timedelta(days=ahead)
        edges = {edge for period in plan.periods[special.get(day, day.weekday())] for edge in period if edge < DAY_MINUTES}
        for minute in sorted({0, *edges}):
            # a clock time of the day, compared in UTC: the clock change must not move it
            local = datetime.combine(day, time(minute // 60, minute % 60), tzinfo=now.tzinfo)
            at = local.astimezone(UTC)
            if at > now.astimezone(UTC) and (level := level_at(plan, local, special)) != current:
                return Change(at, level)
    return None


def act_ahead(
    hours: float,
    current: float,
    following: float,
    temperature: float | None,
    outdoor: float | None,
    rate: float | None,
    lead: float,
    time_constant: float | None,
    fast: tuple[float, float] | None,
    preheat: bool,
    early_stop: bool,
) -> str | None:
    """Whether to go to the next temperature of the plan before its time.

    hours: until the change, current and following: the room's temperatures before and after it. rate: the
    room's heat-up in K/h, lead: hours the heating needs before the room gets warmer. time_constant: of its
    cooling (h), fast: the fast stage's fall (K) and its time constant (h). An early stop needs all of the
    measurements: without them the room is heated until the change.
    """
    if hours <= 0:
        return None
    if following > current + CHANGE:
        if not preheat or not rate or rate <= 0:
            return None
        # without a measurement the room is as cold as the plan has kept it
        missing = following - (temperature if temperature is not None else current)
        return PREHEAT if missing > CHANGE and hours <= min(missing / rate + lead, PREHEAT_MAX) else None
    if following < current - CHANGE:
        if not early_stop or hours > EARLY_STOP_MAX or temperature is None or outdoor is None or not time_constant or time_constant <= 0:
            return None
        end = outdoor + (temperature - outdoor) * math.exp(-hours / time_constant)
        if fast is not None and fast[1] > 0:
            end -= fast[0] * (1 - math.exp(-hours / fast[1]))
        return EARLY_STOP if temperature >= current - REACHED and end >= current - EARLY_STOP_DROP else None
    return None
