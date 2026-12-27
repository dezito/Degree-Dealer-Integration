"""Pure logic of the night setback a house had before Degree Dealer, and what it saved on the days the recorder only has
hourly room temperatures of.

The thermostats' setpoints are kept for the recorder's days only (they have no long-term statistics). They show when each room
was lowered on each weekday and how far. On an older day the hourly means of the room temperature sensors show whether the room
really cooled then and was heated up again: only such a night counts, by the same rules as a measured one (savings.track_lowering).
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, tzinfo
import math
from statistics import median
from typing import Any

from .savings import FROST_MAX, LOWERED, NOTHING, Lowering, house_lowering, track_lowering

NOON = time(12)
EVENING, LATEST = timedelta(hours=6), timedelta(hours=15)  # after noon: a night setback starts from 18:00 to 03:00
STEP = 0.5  # K the setpoint goes down or up again: smaller changes are no setback
SHORTEST = timedelta(hours=2)
NIGHTS_MIN = 3  # a room lowered on fewer nights has no usual setback, and one seen on fewer is not known
WEEKEND = (4, 5)  # the nights before a Saturday and a Sunday
REFERENCE = timedelta(hours=3)  # the room's temperature before the setback
COOLED = 0.5  # K a room must have cooled on an older night
HEATED = 0.5  # of what it cooled that it must have been heated back up
HOUR = timedelta(hours=1)
DAY_HOURS_MIN = 20  # hours with a room temperature a day needs


class OwnSetpoints:
    """The setpoints the rooms' thermostats had while Degree Dealer did not control them, moment by moment (local times)."""

    def __init__(self) -> None:
        self.changes: dict[str, list[tuple[datetime, float | None]]] = {}

    def add(self, now: datetime, area: str, setpoint: float | None, controlled: bool) -> None:
        if controlled:
            setpoint = None  # Degree Dealer's own
        elif setpoint is None or setpoint < FROST_MAX:
            return  # a thermostat that does not answer, or its window mode: as before
        changes = self.changes.setdefault(area, [])
        if not changes or changes[-1][1] != setpoint:
            changes.append((now, setpoint))


def _night(changes: list[tuple[datetime, float | None]], noon: datetime, until: datetime) -> tuple[bool, list[float] | None]:
    """Whether the night after this noon was seen, and its setback: [start, end (minutes after noon), day, night (°C)]."""
    if noon + timedelta(days=1) > until:
        return False, None
    evening = noon + EVENING
    before = [value for at, value in changes if at <= evening]
    if not before or before[-1] is None:
        return False, None
    day, low, start = before[-1], before[-1], None
    for at, value in changes:
        if not evening < at < noon + timedelta(days=1):
            continue
        if value is None:
            return False, None
        if start is None:
            if value <= day - STEP and at - noon <= LATEST:
                start, low = at, value
            else:
                day = value
        elif value >= low + STEP:
            if at - start < SHORTEST:
                return True, None
            return True, [(start - noon) / timedelta(minutes=1), (at - noon) / timedelta(minutes=1), day, low]
        else:
            low = min(low, value)
    return True, None


def usual_setbacks(own: OwnSetpoints, until: datetime) -> dict[str, dict[str, list[float]]]:
    """{area: {weekday of the evening ("0" Monday): [start, end, day, night]}} of the rooms seen for NIGHTS_MIN nights, {} for
    one without a usual setback. A weekday that was not seen takes the median of the nights like it."""
    usual = {}
    for area, changes in own.changes.items():
        found: dict[int, list[list[float]]] = {}
        seen: dict[int, int] = {}
        noon = datetime.combine(changes[0][0].date(), NOON, changes[0][0].tzinfo)
        while noon < until:
            known, setback = _night(changes, noon, until)
            if known:
                seen[noon.weekday()] = seen.get(noon.weekday(), 0) + 1
            if setback:
                found.setdefault(noon.weekday(), []).append(setback)
            noon = datetime.combine(noon.date() + timedelta(days=1), NOON, noon.tzinfo)
        nights = [night for items in found.values() for night in items]
        if sum(seen.values()) < NIGHTS_MIN:
            continue
        usual[area] = {}
        if len(nights) < NIGHTS_MIN or 2 * len(nights) < sum(seen.values()):
            continue
        for weekday in range(7):
            alike = [night for other, items in found.items() if (other in WEEKEND) == (weekday in WEEKEND) for night in items]
            chosen = found.get(weekday) or ([] if weekday in seen else alike or nights)
            if chosen:
                usual[area][str(weekday)] = [round(median(night[index] for night in chosen), 2) for index in range(4)]
    return usual


def usual_levels(own: OwnSetpoints, until: datetime) -> dict[str, float]:
    """{area: the usual setpoint in the evening before a setback}: also of a room without one."""
    levels = {}
    for area, changes in own.changes.items():
        seen = []
        evening = datetime.combine(changes[0][0].date(), NOON, changes[0][0].tzinfo) + EVENING
        while evening < until:
            before = [value for at, value in changes if at <= evening]
            if before and before[-1] is not None:
                seen.append(before[-1])
            evening += timedelta(days=1)
        if len(seen) >= NIGHTS_MIN:
            levels[area] = round(median(seen), 2)
    return levels


def _cooled(hours: float, depth: float, drive: float, time_constant: float) -> float:
    """Kelvin hours below the day temperature after so many hours, cooling towards the outdoor temperature (drive K colder) until
    the thermostat holds the room depth K lower."""
    if hours <= 0 or drive <= 0 or depth <= 0:
        return 0.0
    reached = -time_constant * math.log(1 - depth / drive) if depth < drive else math.inf
    falling = min(hours, reached)
    return drive * (falling - time_constant * (1 - math.exp(-falling / time_constant))) + depth * (hours - falling)


def assumed_day(
    day: date, outdoor: float, rooms: list[str], setbacks: dict[str, dict[str, list[float]]], levels: dict[str, float], time_constants: dict[str, float]
) -> dict[str, float] | None:
    """A day nothing was recorded of, had the thermostats run their usual setback: lowered (mean K), regained (K) and the
    setpoints' mean and drop. None when no room's setpoints are known.

    rooms: every room of the house; one without a known setback counts as not lowered. The heating up after the setback, when
    the rooms are still colder, is not counted."""
    below = regained = 0.0
    means, drops = [], []
    for area in rooms:
        usual, low_hours, drop = setbacks.get(area) or {}, 0.0, 0.0
        for evening, offset in ((day - timedelta(days=1), 12.0), (day, -12.0)):
            if (setback := usual.get(str(evening.weekday()))) is None:
                continue
            start, end, warm, low = setback[0] / 60 - offset, setback[1] / 60 - offset, setback[2], setback[3]
            # hours of this day since the setback began, as it starts and as it ends
            begun, ended = max(0.0 - start, 0.0), max(min(end, 24.0) - start, 0.0)
            if ended <= begun:
                continue
            cooled = (warm - low, max(warm - outdoor, 0.0), time_constants[area])
            below += _cooled(ended, *cooled) - _cooled(begun, *cooled)
            if end <= 24.0:
                regained += min(cooled[0], cooled[1] * (1 - math.exp(-ended / cooled[2])))
            low_hours += ended - begun
            drop = max(drop, warm - low)
            drops.append(warm - low)
        if area in levels:
            means.append(levels[area] - drop * low_hours / 24)
    if not means:
        return None
    return {
        "lowered": below / 24 / len(rooms),
        "regained": regained / len(rooms),
        "recovering": 0.0,
        "setpoint_mean": sum(means) / len(means),
        "setpoint_day": sum(value for area, value in levels.items() if area in rooms) / len(means),
        "setpoint_drop": sum(drops) / len(drops) if drops else 0.0,
    }


def _room_hours(
    temperatures: dict[datetime, float], outdoor: dict[datetime, float], setbacks: dict[str, list[float]], time_constant: float, zone: tzinfo
) -> dict[datetime, Lowering]:
    """What each hour (its start, UTC) of a room gives; an hour that is not in it gave nothing."""
    nights: dict[date, list[datetime]] = {}
    for hour in sorted(temperatures):
        wall = (hour + HOUR / 2).astimezone(zone).replace(tzinfo=None)
        nights.setdefault((wall - timedelta(hours=12)).date(), []).append(hour)
    given: dict[datetime, Lowering] = {}
    for evening, hours in nights.items():
        if (setback := setbacks.get(str(evening.weekday()))) is None:
            continue
        noon = datetime.combine(evening, NOON)
        # by the clock on the wall, as a schedule runs, also over a clock change
        start, end = ((noon + timedelta(minutes=minutes)).replace(tzinfo=zone) for minutes in setback[:2])
        before = [temperatures[hour] for hour in hours if start - REFERENCE <= hour and hour + HOUR <= start]
        afternoon = [temperatures[hour] for hour in hours if hour < start - REFERENCE]
        if len(before) < 2 or len(afternoon) < 2:
            continue
        # never above the afternoon or the setpoint it had: an evening warmed by cooking or guests is no day temperature
        day = min(median(before), median(afternoon), setback[2])
        if setback[3] >= day - LOWERED:
            continue
        state: dict[str, Any] = {}
        night: dict[datetime, Lowering] = {}
        for hour in hours:
            middle = hour + HOUR / 2
            if middle < start:
                continue
            temperature = temperatures[hour]
            cold = outdoor.get(hour)
            cooling = max(temperature - cold, 0.0) / time_constant if cold is not None else 0.0
            state, night[hour] = track_lowering(state, middle, temperature, setback[3] if middle < end else day, day, False, cooling)
        cooled = max((item.gap for item in night.values()), default=0.0)
        if cooled >= COOLED and sum(item.regained for item in night.values()) >= HEATED * cooled:
            given.update(night)
    return given


def earlier_lowering(
    rooms: dict[str, dict[datetime, float]],
    outdoor: dict[datetime, float],
    setbacks: dict[str, dict[str, list[float]]],
    time_constants: dict[str, float],
    zone: tzinfo,
) -> dict[str, dict[str, float]]:
    """{ISO date: lowered, recovering, regained} as in the daily records (learning.HouseLearner), from hourly means.

    rooms: {area: {hour (UTC): °C}} of every room of the house, outdoor the same. A room without a temperature counts as not
    lowered: left out, the others would stand for the whole house."""
    given = {
        area: _room_hours(temperatures, outdoor, setbacks[area], time_constants[area], zone)
        for area, temperatures in rooms.items()
        if setbacks.get(area)
    }
    days: dict[str, list[tuple[float, float, float]]] = {}
    for hour in sorted({hour for temperatures in rooms.values() for hour in temperatures}):
        samples = [(area in given, given.get(area, {}).get(hour, NOTHING)) for area in rooms]
        if (house := house_lowering(samples)) is not None:
            days.setdefault(hour.astimezone(zone).date().isoformat(), []).append(house)
    return {
        # the hours without a temperature count as nothing lowered
        day: {
            "lowered": round(sum(item[0] for item in hours) / max(len(hours), 24), 3),
            "recovering": round(sum(item[2] for item in hours) / max(len(hours), 24), 3),
            "regained": round(sum(item[1] for item in hours), 3),
        }
        for day, hours in days.items()
        if len(hours) >= DAY_HOURS_MIN
    }
