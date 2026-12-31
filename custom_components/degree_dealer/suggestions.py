"""Pure logic: suggestions of what the user could do better, shown only when the data shows them.

Three kinds, each cautious (rather too few than a wrong one):

- day_degree: weekdays whose day temperature in the weekly plan is DAY_DEGREE_FROM or more. What 1 K lower in those
  days' day periods saves per month in the heating season: the heat loss coefficient in use (W/K) x those days' day
  hours per week / 7 x MONTH_DAYS / 1000 kWh, and that at the heat price when it is known and above 0. Not while the
  heat loss coefficient is not known, the summer stop is on, the house has not needed heat lately (heating_needed), a
  room with thermostats is not controlled (the plan is then not what every room gets), or it rounds to less than 1 kWh.
  Free heat (sun, people) makes the real saving smaller in spring and autumn, so it is an upper estimate ("up to ≈").
- warm_idle: a room that over the last SPAN_DAYS was too warm (comfort.py: above its target + COMFORT_HIGH) while its
  valve was closed and another room was heated, for WARM_IDLE_SHARE % or more of its counted hours (at least
  comfort.COMFORT_MIN_HOURS). The heat comes from elsewhere (the heating pipes, the plant, machines, the sun): turning
  the room down does not help.
- sensor_spread: a room whose temperature sensors were on average SPREAD_MIN K or more apart over the last SPAN_DAYS,
  with at least SPREAD_MIN_HOURS of samples, counted with the sensors it has now (comfort.py starts the counters again
  when they change). Degree Dealer uses their mean, so the room's temperature is wrong.

The rooms' sums are comfort.py's day records (comfort.room_signals), so the history replay and the live updates count
them the same way.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
import math
from typing import Any

from .comfort import COMFORT_MIN_HOURS, room_signals
from .learning import whole_day
from .model import night_of
from .weekly import HousePlan

DAY_DEGREE_FROM = 22.0  # °C: a day temperature from this is worth a suggestion
MONTH_DAYS = 30
SPAN_DAYS = 7  # the suggestions look at the last week
HEATING_MIN_DAYS = 3  # days with an outdoor temperature in that week to tell whether the house needed heat
WARM_IDLE_SHARE = 30.0  # % of the counted hours too warm with the valve closed
SPREAD_MIN = 2.5  # K mean spread of a room's sensors
SPREAD_MIN_HOURS = 12.0  # hours of samples with a spread
KINDS = ("day_degree", "warm_idle", "sensor_spread")

# a week without a clock change (night_of works on dates): Monday 5 January 2026
_MONDAY = date(2026, 1, 5)


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _positive(value: Any) -> float | None:
    number = _number(value)
    return number if number is not None and number > 0 else None


def day_hours(plan: HousePlan) -> list[float]:
    """The hours each weekday (Monday first) the plan gives its day temperature: from the night's end that morning to
    the start of the night after the day (after midnight too: still that day), less the day's away periods."""
    hours = []
    for index in range(7):
        day = _MONDAY + timedelta(days=index)
        begins = night_of(day - timedelta(days=1), plan.starts, plan.ends, None)[1]
        ends = night_of(day, plan.starts, plan.ends, None)[0]
        stretch = max(ends - begins, timedelta(0))
        midnight = datetime.combine(day, datetime.min.time())
        for start, end in plan.periods[day.weekday()]:
            away_from, away_to = midnight + timedelta(minutes=start), midnight + timedelta(minutes=end)
            overlap = min(away_to, ends) - max(away_from, begins)
            if overlap > timedelta(0):
                stretch -= overlap
        hours.append(max(stretch, timedelta(0)).total_seconds() / 3600)
    return hours


def day_hours_per_week(plan: HousePlan) -> float:
    return sum(day_hours(plan))


def heating_needed(days: list[dict[str, Any]], today: date, limit: float | None) -> bool:
    """Whether the house needed heat lately: the mean outdoor temperature of the learnt days of the SPAN_DAYS before
    today (today is not a learnt day yet), at least HEATING_MIN_DAYS of them whole days (learning.whole_day: the
    outdoor mean of part of a day is not the day's), is below limit (the summer stop's temperature). Missing data:
    False."""
    limit = _number(limit)
    since = (today - timedelta(days=SPAN_DAYS)).isoformat()
    outdoor = [
        value
        for day in days
        if isinstance(day, dict) and isinstance(day.get("date"), str) and since <= day["date"] < today.isoformat()
        and whole_day(day) and (value := _number(day.get("outdoor"))) is not None
    ]
    return limit is not None and len(outdoor) >= HEATING_MIN_DAYS and sum(outdoor) / len(outdoor) < limit


def day_degree(
    ua: float | None, plan: HousePlan, price: float | None, summer: bool, applied: bool, heating: bool
) -> dict[str, Any] | None:
    """What 1 K lower on the days at DAY_DEGREE_FROM or more saves per month, or None (see the module's docstring).
    applied: every room with thermostats is controlled; heating: heating_needed."""
    ua = _positive(ua)
    if ua is None or summer or not applied or not heating:
        return None
    # the weekdays at DAY_DEGREE_FROM or more that have day hours (a day away all day has none to save on)
    warm = [
        (temperature, hours)
        for temperature, hours in zip(plan.day, day_hours(plan), strict=True)
        if temperature >= DAY_DEGREE_FROM and hours > 0
    ]
    if not warm:
        return None
    hours = sum(hours for _, hours in warm) / 7
    kwh = ua * hours * MONTH_DAYS / 1000
    if round(kwh) < 1:
        return None
    price = _positive(price)
    return {
        "kind": "day_degree",
        "temperature": round(max(temperature for temperature, _ in warm), 1),
        # those weekdays, and their day hours as a mean over the week's 7 days
        "days": len(warm),
        "hours_per_day": round(hours, 1),
        "ua": round(ua, 1),
        # per K; the dashboard divides by 1.8 in a house in °F
        "kwh_month": round(kwh),
        # without a known price only the heat; an amount that rounds to nothing is not shown
        "cost_month": round(kwh * price) if price is not None and round(kwh * price) >= 1 else None,
    }


def warm_idle(area_id: str, name: str, days: list[dict[str, Any]], today: date) -> dict[str, Any] | None:
    """A room too warm with its valve closed, while another was heated, for a large share of the last week, or None."""
    sums = room_signals(days, today, SPAN_DAYS)
    if sums["hours"] < COMFORT_MIN_HOURS:
        return None
    share = 100 * sums["warm_idle"] / sums["hours"]
    if share < WARM_IDLE_SHARE:
        return None
    return {"kind": "warm_idle", "area_id": area_id, "room": name, "share": round(share), "hours": round(sums["hours"], 1)}


def sensor_spread(area_id: str, name: str, days: list[dict[str, Any]], today: date, entity_ids: list[str]) -> dict[str, Any] | None:
    """A room whose sensors disagree, or None. entity_ids: its temperature sensors now (fewer than two: none, the wrong
    one has been removed)."""
    if len(entity_ids) < 2:
        return None
    sums = room_signals(days, today, SPAN_DAYS)
    if sums["spread_h"] < SPREAD_MIN_HOURS:
        return None
    mean = sums["spread_kh"] / sums["spread_h"]
    if mean < SPREAD_MIN:
        return None
    return {
        "kind": "sensor_spread",
        "area_id": area_id,
        "room": name,
        "spread": round(mean, 1),
        "hours": round(sums["spread_h"], 1),
        "entity_ids": list(entity_ids),
    }


def build(
    ua: float | None,
    plan: HousePlan,
    price: float | None,
    summer: bool,
    applied: bool,
    heating: bool,
    rooms: list[tuple[str, str, list[dict[str, Any]], list[str]]],
    today: date,
) -> list[dict[str, Any]]:
    """Every suggestion the data shows now: the house's first, then each room's (rooms: area id, name, comfort days,
    temperature sensors)."""
    found: list[dict[str, Any] | None] = [day_degree(ua, plan, price, summer, applied, heating)]
    for area_id, name, days, entity_ids in rooms:
        found.append(warm_idle(area_id, name, days, today))
        found.append(sensor_spread(area_id, name, days, today, entity_ids))
    return [item for item in found if item is not None]
