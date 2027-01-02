"""The year's heat by month and its projection, the night's outdoor temperature from a forecast, and when the nights are."""
from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta, tzinfo
from collections.abc import Sequence
from typing import Any

from .heat_loss import HeatLossFit, _predict

# a day with a daily mean outdoor temperature from this up is base load only in a projection (the
# heat loss fit leaves such days out: learning.HEATING_LIMIT, the same value)
HEATING_CUTOFF = 12.0  # °C
# the projection of the year needs last year's values for this share of the days left in the year
YEAR_COVER_MIN = 0.9


def predict_day(fit: HeatLossFit, outdoor: float, indoor: float, sun: float = 0.0) -> float:
    """One day's heat in kWh from the fit: the heat loss and the base load below HEATING_CUTOFF,
    only the base load from it up (sun and people heat such a house, and the fit leaves them out)."""
    if outdoor >= HEATING_CUTOFF:
        return max(fit.base_kwh_per_day, 0.0)
    return max(_predict(fit, indoor - outdoor, sun), 0.0)


def project_year_kwh(
    year_kwh: float, rest: list[tuple[float | None, float | None, float | None]], fit: HeatLossFit
) -> float | None:
    """The year's heat: the heat to date plus the days left, predicted by the fit.

    rest: (outdoor mean, indoor mean, sun in kWh/m²) of each day left in the year, taken from the
    same day of last year (None where last year has no such value). The sun is needed only with a
    fit with the sun (fit.sun_area). None when fewer than YEAR_COVER_MIN of the days have their
    values; the days without are filled with the mean of the predicted ones.
    """
    if not rest:
        return year_kwh
    predicted = [
        predict_day(fit, outdoor, indoor, sun or 0.0)
        for outdoor, indoor, sun in rest
        if outdoor is not None and indoor is not None and (fit.sun_area is None or sun is not None or outdoor >= HEATING_CUTOFF)
    ]
    if not predicted or len(predicted) < YEAR_COVER_MIN * len(rest):
        return None
    missing = len(rest) - len(predicted)
    return year_kwh + sum(predicted) + missing * sum(predicted) / len(predicted)


RETURN_MONTHS = 24  # the months the dashboard shows


def return_by_month(days: list[tuple[date, float, float]], keep: int = RETURN_MONTHS) -> list[dict[str, Any]]:
    """The plant's return by month, oldest first: [{month, return, year_return, kwh}].

    days: (day, the day's mean return in °C, the day's heat in kWh) from the learnt days and the
    meter's days; a day counts only with kWh above zero. return: the month's mean of the daily
    means, each weighted by its kWh; year_return: the same from 1 January to the end of the month
    (the measured equivalent of the tariff's annual return); kwh: the month's kWh. The return is
    measured on the plant's return sensor, not the utility's volume weighting. A month without a
    counted day is left out; the last keep months are returned.
    """
    months: dict[tuple[int, int], list[float]] = {}  # (year, month) -> [kWh, kWh x °C]
    for day, temperature, kwh in days:
        if kwh > 0:
            sums = months.setdefault((day.year, day.month), [0.0, 0.0])
            sums[0] += kwh
            sums[1] += kwh * temperature
    result = []
    year_sums: list[float] = [0.0, 0.0]
    current_year = None
    for (year, month), (kwh, weighted) in sorted(months.items()):
        if year != current_year:
            current_year, year_sums = year, [0.0, 0.0]
        year_sums = [year_sums[0] + kwh, year_sums[1] + weighted]
        result.append(
            {
                "month": f"{year}-{month:02d}",
                "return": round(weighted / kwh, 1),
                "year_return": round(year_sums[1] / year_sums[0], 1),
                "kwh": round(kwh),
            }
        )
    return result[-keep:]


DEGREE_MONTHS = 13  # shown: this month and back to the same one last year
DEGREE_MIN_DAYS = 10
DEGREE_MIN = 100.0  # degree days a month needs to be compared


def heat_by_month(days: list[tuple[date, float, float]], base_load: float = 0.0) -> list[dict[str, Any]]:
    """The heat per degree day by month, oldest first, so a mild and a cold month can be compared.

    days: (day, indoor - outdoor K, kWh) of the heat loss fit (HouseLearner.heat_loss_days: full days below
    HEATING_LIMIT outdoors). A degree day counts from the room temperature, as the fit does: with a fixed base
    of 17 °C an unchanged house would look worse in a mild month. base_load: kWh a day that does not follow
    the weather (from the same fit), left out. change: % against the same month last year; None while one of the
    two has too few days or degree days."""
    months: dict[tuple[int, int], list[float]] = {}
    for day, difference, kwh in days:
        sums = months.setdefault((day.year, day.month), [0.0, 0.0, 0.0])
        sums[0] += 1
        sums[1] += kwh
        sums[2] += max(difference, 0.0)
    rates = {
        key: max(kwh - base_load * count, 0.0) / degrees
        for key, (count, kwh, degrees) in months.items()
        if count >= DEGREE_MIN_DAYS and degrees >= DEGREE_MIN
    }
    result = []
    for (year, month), (count, kwh, degrees) in sorted(months.items()):
        rate, before = rates.get((year, month)), rates.get((year - 1, month))
        result.append(
            {
                "month": f"{year}-{month:02d}",
                "days": round(count),
                "kwh": round(kwh),
                "degree_days": round(degrees),
                "per_degree_day": None if rate is None else round(rate, 2),
                "change": round((rate / before - 1) * 100) if rate is not None and before else None,
            }
        )
    return result[-DEGREE_MONTHS:]


FORECAST_MIN_COVERAGE = 0.75  # share of the night the forecast must cover
FORECAST_RANGE = (-60.0, 60.0)  # °C; anything else is not a temperature


def forecast_mean(forecast: list[tuple[datetime, float]], start: datetime, end: datetime) -> float | None:
    """Mean forecast temperature from start to end, weighted by the time each hour covers.

    forecast: (start of the hour, temperature) pairs of an hourly forecast, each valid for one
    hour. None when the forecast covers less than FORECAST_MIN_COVERAGE of the span: a partial
    forecast must not stand for the whole night. In real time (UTC): a night with a clock change
    is an hour shorter or longer.
    """
    start, end = start.astimezone(UTC), end.astimezone(UTC)
    span = (end - start).total_seconds()
    if span <= 0:
        return None
    covered = weighted = 0.0
    for hour, temperature in forecast:
        if not FORECAST_RANGE[0] <= temperature <= FORECAST_RANGE[1]:
            continue
        overlap = (min(hour + timedelta(hours=1), end) - max(hour, start)).total_seconds()
        if overlap > 0:
            covered += overlap
            weighted += temperature * overlap
    if covered < span * FORECAST_MIN_COVERAGE:
        return None
    return weighted / covered


def forecast_at(forecast: list[tuple[datetime, float]], moment: datetime) -> float | None:
    """The forecast temperature of the hour that holds moment, else of the first hour that starts
    within an hour after it (a forecast that starts at the next full hour); None otherwise."""
    moment = moment.astimezone(UTC)
    upcoming = None
    for hour, temperature in forecast:
        if not FORECAST_RANGE[0] <= temperature <= FORECAST_RANGE[1]:
            continue
        if hour <= moment < hour + timedelta(hours=1):
            return temperature
        if moment < hour <= moment + timedelta(hours=1) and upcoming is None:
            upcoming = temperature
    return upcoming


def night_outdoor(
    forecast: list[tuple[datetime, float]], start: datetime, end: datetime, now: datetime, outdoor_now: float | None
) -> float | None:
    """The night's outdoor temperature: the outdoor value now plus how much the forecast says the
    rest of the night differs from now.

    The house model (heat loss, time constant, the nights) is learnt against the outdoor value,
    which can read warmer or colder than the forecast's level (a sensor on a wall, another
    place): only the forecast's change is used, so such an offset does not make a night look
    colder (more profitable) than the model supports. None without an outdoor value, or when
    the forecast does not cover now and the rest of the night.
    """
    if outdoor_now is None:
        return None
    mean = forecast_mean(forecast, max(start.astimezone(UTC), now.astimezone(UTC)), end)
    current = forecast_at(forecast, now)
    if mean is None or current is None:
        return None
    return outdoor_now + mean - current


def _of_day(value: time | Sequence[time], day: date) -> time:
    return value if isinstance(value, time) else value[day.weekday()]


def night_of(day: date, start: time | Sequence[time], end: time | Sequence[time], tz: tzinfo | None) -> tuple[datetime, datetime]:
    """The night that follows a day: from the day's start time (before noon: after midnight, the date after) to
    the first end time after it. start and end: one time for every day, or one per weekday (Monday first); the
    end is the one of the morning's weekday."""
    begins = _of_day(start, day)
    if begins.hour < 12:
        day += timedelta(days=1)
    ends = _of_day(end, day)
    if ends <= begins:
        day_after = day + timedelta(days=1)
        return datetime.combine(day, begins, tzinfo=tz), datetime.combine(day_after, _of_day(end, day_after), tzinfo=tz)
    return datetime.combine(day, begins, tzinfo=tz), datetime.combine(day, ends, tzinfo=tz)


def night_times_error(start: Sequence[time], end: Sequence[time]) -> str | None:
    """Why the nights of a week cannot be used: one has no length, or one runs into the next."""
    nights = [night_of(date(2026, 1, 5) + timedelta(days=index), start, end, None) for index in range(8)]
    for (begins, ends), (following, _) in zip(nights, nights[1:]):
        if ends - begins == timedelta(days=1):
            return "night_empty"
        if ends > following or ends - begins > timedelta(days=1):
            return "night_overlap"
    return None


def next_window(now: datetime, start: time | Sequence[time], end: time | Sequence[time]) -> tuple[datetime, datetime]:
    """The night that is running now, or the next one."""
    for days in range(-2, 3):
        window = night_of(now.date() + timedelta(days=days), start, end, now.tzinfo)
        if now < window[1]:
            return window
    raise AssertionError("unreachable")


def recent_window(
    now: datetime, start: time | Sequence[time], end: time | Sequence[time], tail: timedelta
) -> tuple[datetime, datetime] | None:
    """The night that is running now or ended less than tail ago (the latest one)."""
    for days in range(1, -3, -1):
        window = night_of(now.date() + timedelta(days=days), start, end, now.tzinfo)
        if window[0] <= now < window[1] + tail:
            return window
    return None


def in_window(now: datetime, start: time | Sequence[time], end: time | Sequence[time]) -> bool:
    window_start, window_end = next_window(now, start, end)
    return window_start <= now < window_end
