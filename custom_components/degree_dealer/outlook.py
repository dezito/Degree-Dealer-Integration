"""Pure logic: what the house's plan gives in the next hours, by the control's own rules (control.plan_room).

The house's temperatures, before a room's offset and its mould limit. Only what is known now goes in: the night
plan fixed for the coming or running night (or what it would be if fixed now), the house mode with the holiday's
end, a cold spell and the summer stop as they are now, and the heat-up before the plan's next change (preheat)
at the house's learnt rate. Whether somebody comes or goes is not known ahead, and an early stop needs the rooms'
temperatures: neither is in it. A later night that has no plan yet has no setback in it.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from .control import Night, RoomControl, plan_room, plan_temperature
from .model import next_window
from .weekly import DAY_MINUTES, Change, HousePlan, Level, act_ahead, level_at, next_change, night_base, plan_date

HOURS = 24
STEP = timedelta(minutes=5)  # as often as the control works out the targets
UNPLANNED = "night_unplanned"


@dataclass(frozen=True, slots=True)
class PlannedNight:
    """The plan for the coming or running night (its window as model.next_window gives it)."""

    start: datetime
    end: datetime
    depth: float
    recovery_start: datetime | None
    fixed: bool  # False: a preview, what the plan would be if it were fixed now


@dataclass(frozen=True, slots=True)
class HouseMode:
    """The house is kept lower for nobody being home: why ("away" or "holiday"), until when (None: until the
    mode is changed) and at what (None: the plan's away temperature of the day)."""

    reason: str
    until: datetime | None = None
    temperature: float | None = None


_HOUSE = RoomControl(offset=0.0)  # the plan before a room's offset


def outlook(
    now: datetime,
    house: HousePlan,
    special: dict[date, int],
    night: PlannedNight | None,
    min_room: float,
    mode: HouseMode | None = None,
    cold: float | None = None,
    summer: bool = False,
    rate: float | None = None,
    lead: float = 0.0,
    preheat: bool = False,
    hours: float = HOURS,
) -> list[dict[str, Any]]:
    """The planned temperature from now (local time) on: [{start, end (UTC), temperature (°C), reason, fixed}],
    one per stretch with the same temperature and reason. reason: the plan's (control.plan_room), or
    night_unplanned for a night still to come that has no plan yet; fixed is False for a previewed night."""
    tz = now.tzinfo
    first = now.astimezone(UTC).replace(second=0, microsecond=0)  # the same rows until the minute changes
    last = first + timedelta(hours=hours)
    times = {first}
    # on the control's 5 minutes, stepped in real time; and at every change of the plan exactly
    step = first - timedelta(minutes=first.minute % 5)
    while (step := step + STEP) < last:
        times.add(step)
    times |= {edge for edge in _edges(now, house, special, night, mode, last) if first < edge < last}

    rows: list[dict[str, Any]] = []
    for at in sorted(times):
        target, reason, fixed = _at(at.astimezone(tz), now, house, special, night, min_room, mode, cold, summer, rate, lead, preheat)
        if rows and (rows[-1]["temperature"], rows[-1]["reason"], rows[-1]["fixed"]) == (target, reason, fixed):
            continue
        if rows:
            rows[-1]["end"] = at
        rows.append({"start": at, "end": last, "temperature": target, "reason": reason, "fixed": fixed})
    return rows


def _edges(
    now: datetime, house: HousePlan, special: dict[date, int], night: PlannedNight | None, mode: HouseMode | None, last: datetime
) -> set[datetime]:
    """Where the plan may change: the nights, the planned heat-up, the away periods, midnight and the mode's end (UTC)."""
    edges = set()
    window = next_window(now, house.starts, house.ends)
    while window[0].astimezone(UTC) < last:
        edges |= {window[0].astimezone(UTC), window[1].astimezone(UTC)}
        window = next_window(window[1], house.starts, house.ends)
    if night is not None and night.recovery_start is not None:
        edges.add(night.recovery_start.astimezone(UTC))
    for ahead in range(-1, int((last - now.astimezone(UTC)) / timedelta(days=1)) + 2):
        day = now.date() + timedelta(days=ahead)
        periods = house.periods[special.get(day, day.weekday())]
        for minute in {0, *(edge for period in periods for edge in period if edge < DAY_MINUTES)}:
            # a clock time of the day: the clock change must not move it
            edges.add(datetime.combine(day, time(minute // 60, minute % 60), tzinfo=now.tzinfo).astimezone(UTC))
    if mode is not None and mode.until is not None:
        edges.add(mode.until.astimezone(UTC))
    return edges


def _at(
    at: datetime,
    now: datetime,
    house: HousePlan,
    special: dict[date, int],
    night: PlannedNight | None,
    min_room: float,
    mode: HouseMode | None,
    cold: float | None,
    summer: bool,
    rate: float | None,
    lead: float,
    preheat: bool,
) -> tuple[float, str, bool]:
    """What the control would give the house at a local time, as controller.async_update puts it together."""
    window = next_window(at, house.starts, house.ends)
    running = window[0] <= at < window[1]
    planned = night is not None and night.start == window[0]
    this = None
    if running:
        depth, recovery = (night.depth, night.recovery_start) if planned and night is not None else (0.0, None)
        this = Night(window[0], window[1], depth, recovery, night_base(house, window[0], special))
    level = level_at(house, at if this is None else this.start - timedelta(minutes=1), special)
    morning = None
    if this is not None:
        # the night sets back from the evening's day temperature; an away period ends as it starts
        level = Level(False, level.day, level.day)
        morning = level_at(house, this.end, special)
    away, why = None, ""
    if mode is not None and (mode.until is None or at < mode.until):
        why = mode.reason
        day = plan_date(house, at)
        away = mode.temperature if mode.temperature is not None else house.away[special.get(day, day.weekday())]
    kept = cold if why != "holiday" else None
    ahead = _preheat(at, house, special, window, this, level, kept, rate, lead) if preheat else None
    plan = plan_room(_HOUSE, at, level, this, away, why, None, min_room, ahead, summer, morning, kept)
    reason = plan.reason
    if reason == "night_no_setback" and not planned and window[0] > now:
        reason = UNPLANNED  # it gets its plan in the hour before it starts
    fixed = not (planned and night is not None and not night.fixed and running)
    return round(plan.target, 1), reason, fixed


def _preheat(
    at: datetime,
    house: HousePlan,
    special: dict[date, int],
    window: tuple[datetime, datetime],
    night: Night | None,
    level: Level,
    cold: float | None,
    rate: float | None,
    lead: float,
) -> tuple[Level, str] | None:
    """The heat-up before the plan's next change (controller._ahead) without a room's temperature: from the
    plan's own temperature before it, at the house's rate."""
    if not rate or rate <= 0:
        return None
    if night is None:
        change = next_change(house, at, special)
        if change is not None and at < window[0] <= change.at:
            change = None  # the plan waits during the night
    else:
        # the evening's temperature stays until the night ends: the first change is the morning's
        change = Change(night.end.astimezone(UTC), level_at(house, night.end, special))
    if change is None:
        return None
    current, following = plan_temperature(_HOUSE, level, None, cold), plan_temperature(_HOUSE, change.level, None, cold)
    hours = (change.at - at.astimezone(UTC)).total_seconds() / 3600
    kind = act_ahead(hours, current, following, None, None, rate, lead, None, None, True, False)
    return (change.level, kind) if kind is not None else None
