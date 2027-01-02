"""The house's heat loss and how it cools: the fits from the measured days, their check against the meter and the cooling curve."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import math

# heat loss fit
MIN_FIT_DAYS = 7
MIN_FIT_SPREAD = 2.0  # K between the mildest and the coldest day
# the sun in the heat loss fit (fit_heat_loss_sun): days with sun all day, and how far apart the
# sunniest and the dullest day must be
MIN_SUN_FIT_DAYS = 14
MIN_SUN_SPREAD = 0.2  # kWh/m² per day
# more than this many m² of window facing the sun as a whole is not a house: a fit that says so is noise
SUN_AREA_MAX = 40.0  # m²
# sun and indoor-outdoor difference that move together more closely than this (correlation) are refused
SUN_MAX_CORRELATION = 0.9
# the energy check uses the fit with the sun once it predicted this many days better (by this
# share of the typical deviation) than the fit without it
SUN_CHECK_MIN_DAYS = 20
SUN_CHECK_MARGIN = 0.05


@dataclass(frozen=True, slots=True)
class HeatLossFit:
    """Daily energy = UA * 24 h * (indoor - outdoor) + base load (hot water, losses)."""

    ua: float
    base_kwh_per_day: float
    days: int
    r2: float
    # days left out as outliers (a meter reading booked on the wrong day, a holiday, ...)
    rejected: int = 0
    # with the sun (fit_heat_loss_sun): the heat the sun gives per kWh/m² of sunshine, in kWh, or
    # the area of window facing the sun as a whole in m²; daily energy is the line less this times
    # the day's sunshine
    sun_area: float | None = None


# a day whose energy is further than this many robust standard deviations from the line is an outlier
OUTLIER_LIMIT = 3.5


def _fit_line(points: list[tuple[float, float]]) -> tuple[float, float, float] | None:
    """(slope, intercept, R²) of a least squares fit with a base load that is never negative."""
    if len(points) < MIN_FIT_DAYS:
        return None
    xs = [x for x, _ in points]
    ys = [y for _, y in points]
    if max(xs) - min(xs) < MIN_FIT_SPREAD:
        return None
    mean_x = sum(xs) / len(xs)
    mean_y = sum(ys) / len(ys)
    sxx = sum((x - mean_x) ** 2 for x in xs)
    slope = sum((x - mean_x) * (y - mean_y) for x, y in points) / sxx
    if slope <= 0:
        return None
    intercept = mean_y - slope * mean_x
    if intercept < 0:
        # a negative base load is noise: fit through the origin instead
        slope = sum(x * y for x, y in points) / sum(x * x for x in xs)
        intercept = 0.0
    ss_tot = sum((y - mean_y) ** 2 for y in ys)
    ss_res = sum((y - (slope * x + intercept)) ** 2 for x, y in points)
    r2 = 1 - ss_res / ss_tot if ss_tot > 0 else 0.0
    return slope, intercept, r2


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    middle = len(ordered) // 2
    return ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2


def fit_heat_loss(samples: list[tuple[float, float]]) -> HeatLossFit | None:
    """Least squares fit of (mean indoor - mean outdoor in K, energy in kWh) per day.

    Days far off the first line (median absolute deviation) are left out and the line is fitted
    again, so one wrongly booked meter reading does not bend the heat loss coefficient.
    """
    points = [(dt, energy) for dt, energy in samples if dt > 0 and energy >= 0]
    if (first := _fit_line(points)) is None:
        return None
    slope, intercept, r2 = first
    residuals = [y - (slope * x + intercept) for x, y in points]
    centre = _median(residuals)
    spread = 1.4826 * _median([abs(residual - centre) for residual in residuals])
    kept = points
    if spread > 0:
        kept = [point for point, residual in zip(points, residuals) if abs(residual - centre) <= OUTLIER_LIMIT * spread]
        if len(kept) < len(points) and (refit := _fit_line(kept)) is not None:
            slope, intercept, r2 = refit
        else:
            kept = points
    return HeatLossFit(
        ua=slope * 1000 / 24, base_kwh_per_day=intercept, days=len(kept), r2=r2, rejected=len(points) - len(kept)
    )


def _fit_plane(points: list[tuple[float, float, float]]) -> tuple[float, float, float, float] | None:
    """(slope per K, base load, sun area, R²) of energy = slope * K + base - area * sun, by least
    squares, with a base load that is never negative (else through the origin)."""
    if len(points) < MIN_SUN_FIT_DAYS:
        return None
    xs = [x for x, _, _ in points]
    suns = [sun for _, sun, _ in points]
    if max(xs) - min(xs) < MIN_FIT_SPREAD or max(suns) - min(suns) < MIN_SUN_SPREAD:
        return None
    # days whose sun follows the cold so closely cannot tell the sun's heat from the heat loss
    mean_x, mean_sun = sum(xs) / len(xs), sum(suns) / len(suns)
    sxx = sum((x - mean_x) ** 2 for x in xs)
    sss = sum((sun - mean_sun) ** 2 for sun in suns)
    if sxx <= 0 or sss <= 0 or abs(sum((x - mean_x) * (sun - mean_sun) for x, sun in zip(xs, suns))) > SUN_MAX_CORRELATION * math.sqrt(sxx * sss):
        return None
    columns = [[x, 1.0, sun] for x, sun, _ in points]
    ys = [y for _, _, y in points]

    def solve(size: int) -> list[float] | None:
        rows = [[sum(row[i] * row[j] for row in columns) for j in range(size)] for i in range(size)]
        vector = [sum(row[i] * y for row, y in zip(columns, ys)) for i in range(size)]
        if size == 3:
            return _solve3(rows, vector)
        determinant = rows[0][0] * rows[1][1] - rows[0][1] * rows[1][0]
        if abs(determinant) < 1e-12:
            return None
        return [
            (vector[0] * rows[1][1] - rows[0][1] * vector[1]) / determinant,
            (rows[0][0] * vector[1] - rows[1][0] * vector[0]) / determinant,
        ]

    if (solution := solve(3)) is None:
        return None
    slope, intercept, sun_slope = solution
    if intercept < 0:
        # a negative base load is noise: fit through the origin instead
        columns = [[x, sun] for x, sun, _ in points]
        if (solution := solve(2)) is None:
            return None
        (slope, sun_slope), intercept = solution, 0.0
    if slope <= 0:
        return None
    mean_y = sum(ys) / len(ys)
    ss_tot = sum((y - mean_y) ** 2 for y in ys)
    ss_res = sum((y - (slope * x + intercept + sun_slope * sun)) ** 2 for x, sun, y in points)
    r2 = 1 - ss_res / ss_tot if ss_tot > 0 else 0.0
    return slope, intercept, -sun_slope, r2


def fit_heat_loss_sun(samples: list[tuple[float, float, float]]) -> HeatLossFit | None:
    """fit_heat_loss with the sun: (indoor - outdoor in K, sunshine in kWh/m², energy in kWh) per day.

    Sunny days are often the cold, clear ones (or in spring the mild ones), so without the sun the
    heat it gives bends the heat loss coefficient. None when the days do not tell the sun apart:
    too few, too alike, or a sun that would cost heat or come through more window than a house has.
    """
    points = [(dt, sun, energy) for dt, sun, energy in samples if dt > 0 and sun >= 0 and energy >= 0]
    if (first := _fit_plane(points)) is None:
        return None
    slope, intercept, area, r2 = first
    residuals = [y - (slope * x + intercept - area * sun) for x, sun, y in points]
    centre = _median(residuals)
    spread = 1.4826 * _median([abs(residual - centre) for residual in residuals])
    kept = points
    if spread > 0:
        kept = [point for point, residual in zip(points, residuals) if abs(residual - centre) <= OUTLIER_LIMIT * spread]
        if len(kept) < len(points) and (refit := _fit_plane(kept)) is not None:
            slope, intercept, area, r2 = refit
        else:
            kept = points
    if area < 0 or area > SUN_AREA_MAX:
        return None
    return HeatLossFit(
        ua=slope * 1000 / 24,
        base_kwh_per_day=intercept,
        days=len(kept),
        r2=r2,
        rejected=len(points) - len(kept),
        sun_area=area,
    )


def _predict(fit: HeatLossFit, difference: float, sun: float = 0.0) -> float:
    return fit.ua * 24 / 1000 * difference + fit.base_kwh_per_day - (fit.sun_area or 0.0) * sun


def _sun_check(
    days: list[tuple[date, float, float]], sun_days: list[tuple[date, float, float, float]], count: int
) -> tuple[dict[str, object] | None, list[dict[str, object]] | None]:
    """The fit with the sun against the one without, on the same days, each from the days before it.

    Also returns each day's prediction with the sun (kWh, the fit used once the sun is in use).
    """
    pairs: list[tuple[date, float, float, float]] = []
    for index in range(max(len(sun_days) - count, 0), len(sun_days)):
        day, difference, sun, energy = sun_days[index]
        if difference <= 0 or energy < 0 or sun < 0:
            continue
        fit = fit_heat_loss_sun([(d, s, e) for _, d, s, e in sun_days[:index]])
        plain = fit_heat_loss([(d, e) for earlier, d, e in days if earlier < day])
        if fit is None or plain is None:
            continue
        pairs.append((day, _predict(fit, difference, sun), _predict(plain, difference), energy))
    if not pairs:
        return None, None
    total = len(pairs)
    errors = [abs(energy - predicted) for _, predicted, _, energy in pairs]
    plain_errors = [abs(energy - predicted) for _, _, predicted, energy in pairs]
    median_error, plain_median = _median(errors), _median(plain_errors)
    mean_error, plain_mean = sum(errors) / total, sum(plain_errors) / total
    summary = {
        "days": total,
        "last_day": pairs[-1][0].isoformat(),
        "median_abs_error": round(median_error, 1),
        "mean_abs_error": round(mean_error, 1),
        "plain_median_abs_error": round(plain_median, 1),
        "plain_mean_abs_error": round(plain_mean, 1),
        "better": total >= SUN_CHECK_MIN_DAYS
        and median_error < plain_median * (1 - SUN_CHECK_MARGIN)
        and mean_error <= plain_mean,
    }
    daily = [
        {"date": day.isoformat(), "measured": round(energy, 1), "predicted": round(predicted, 1)}
        for day, predicted, _, energy in pairs
    ]
    return summary, daily


# the energy check predicts this many of the last days, each from the days before it
ENERGY_CHECK_DAYS = 30


def energy_check(
    days: list[tuple[date, float, float]],
    sun_days: list[tuple[date, float, float, float]] | None = None,
    count: int = ENERGY_CHECK_DAYS,
) -> dict[str, object] | None:
    """How well the heat loss fit predicts a day it has not seen (shadow mode, from the meter).

    days: (day, indoor - outdoor in K, kWh), oldest first. Each of the last count days is predicted
    with the fit of the days before it only, as the model would have done that day, so the error
    is not flattered by the day itself. median_abs_error is how much one day typically differs (a
    day booked wrongly does not inflate it): a saving smaller than that cannot be seen in one
    day's meter reading. None until a fit exists.

    sun_days: (day, indoor - outdoor in K, sunshine in kWh/m², kWh) of the days with the sun all
    day. sun compares the fit with the sun (fit_heat_loss_sun) with the one without on the last
    count of them; better says the sun predicted at least SUN_CHECK_MIN_DAYS days better.
    """
    pairs: list[tuple[date, float, float]] = []
    for index in range(max(len(days) - count, 0), len(days)):
        day, difference, energy = days[index]
        if difference <= 0 or energy < 0:
            continue
        fit = fit_heat_loss([(earlier_difference, earlier) for _, earlier_difference, earlier in days[:index]])
        if fit is None:
            continue
        pairs.append((day, _predict(fit, difference), energy))
    if not pairs:
        return None
    total = len(pairs)
    sun_check, sun_daily = _sun_check(days, sun_days, count) if sun_days else (None, None)
    return {
        "days": total,
        "first_day": pairs[0][0].isoformat(),
        "last_day": pairs[-1][0].isoformat(),
        "predicted": round(sum(predicted for _, predicted, _ in pairs) / total, 1),
        "measured": round(sum(energy for _, _, energy in pairs) / total, 1),
        "error": round(sum(energy - predicted for _, predicted, energy in pairs) / total, 1),
        "mean_abs_error": round(sum(abs(energy - predicted) for _, predicted, energy in pairs) / total, 1),
        "median_abs_error": round(_median([abs(energy - predicted) for _, predicted, energy in pairs]), 1),
        "sun": sun_check,
        # each of the days, oldest first, with the prediction (kWh) of the plain fit and, when the
        # sun was checked, of the fit with the sun (sun_daily): the dashboard's table of the check
        "daily": [
            {"date": day.isoformat(), "measured": round(energy, 1), "predicted": round(predicted, 1)}
            for day, predicted, energy in pairs
        ],
        "sun_daily": sun_daily,
    }


def cooling_time_constant(start_temp: float, end_temp: float, outdoor: float, hours: float) -> float | None:
    """Time constant (h) from Newton cooling: T(t) = Tout + (T0 - Tout) * e^(-t / tau)."""
    above_start = start_temp - outdoor
    above_end = end_temp - outdoor
    if hours <= 0 or above_end <= 0.5 or above_start <= above_end:
        return None
    return hours / math.log(above_start / above_end)


# a room cools in two stages: the radiator and the air around the thermostat within an hour or
# two (fast), then the walls, floors and furniture over days (slow)
FAST_TIME_CONSTANTS = (0.25, 0.5, 0.75, 1.0, 1.5, 2.0, 3.0, 4.0)  # h, tried one by one
MIN_CURVE_SAMPLES = 12
MIN_TAIL_HOURS = 2.0  # the slow stage is only measured when this much of it was seen
SLOW_TIME_CONSTANT_RANGE = (10.0, 2000.0)  # h


@dataclass(frozen=True, slots=True)
class CoolingCurve:
    """T(t) = start of the slow stage - slope * t + fast_drop * e^(-t / fast_time_constant)."""

    fast_drop: float  # K the room falls in the fast stage
    fast_time_constant: float  # h
    tail_hours: float  # h of the slow stage that were measured
    slow_time_constant: float | None  # h, None when too little of the slow stage was seen


def _solve3(matrix: list[list[float]], vector: list[float]) -> list[float] | None:
    """Gaussian elimination with pivoting for a 3x3 system; None when it is singular."""
    rows = [row[:] + [value] for row, value in zip(matrix, vector)]
    for column in range(3):
        pivot = max(range(column, 3), key=lambda index: abs(rows[index][column]))
        if abs(rows[pivot][column]) < 1e-12:
            return None
        rows[column], rows[pivot] = rows[pivot], rows[column]
        for index in range(3):
            if index != column:
                factor = rows[index][column] / rows[column][column]
                rows[index] = [a - factor * b for a, b in zip(rows[index], rows[column])]
    return [rows[index][3] / rows[index][index] for index in range(3)]


def fit_cooling_curve(samples: list[tuple[float, float]], outdoor: float) -> CoolingCurve | None:
    """Split a cooling episode (hours since the valve closed, room temperature) into its two stages.

    For each fast time constant the start, slope and fast drop follow from linear least squares;
    the best fit wins. The slow time constant is the temperature above outdoor divided by the
    slope of the slow stage, and is only given when enough of the slow stage was measured.
    """
    if len(samples) < MIN_CURVE_SAMPLES:
        return None
    temps = [temp for _, temp in samples]
    best: tuple[float, float, list[float]] | None = None
    for fast in FAST_TIME_CONSTANTS:
        basis = [(1.0, -hours, math.exp(-hours / fast)) for hours, _ in samples]
        normal = [[sum(row[i] * row[j] for row in basis) for j in range(3)] for i in range(3)]
        rhs = [sum(row[i] * temp for row, temp in zip(basis, temps)) for i in range(3)]
        if (solution := _solve3(normal, rhs)) is None:
            continue
        _, slope, drop = solution
        if slope < 0 or drop < 0:
            continue  # a room that warms up or falls faster later is not a cooling room
        error = sum((temp - (row[0] * solution[0] + row[1] * slope + row[2] * drop)) ** 2 for row, temp in zip(basis, temps))
        if best is None or error < best[0]:
            best = (error, fast, solution)
    if best is None:
        return None
    _, fast, (start, slope, drop) = best
    end = samples[-1][0]
    tail_start = 3 * fast  # 95 % of the fast stage is over
    tail_hours = max(end - tail_start, 0.0)
    slow: float | None = None
    if tail_hours >= MIN_TAIL_HOURS and slope > 0:
        middle = (tail_start + end) / 2
        above = start - slope * middle - outdoor
        if above > 0:
            candidate = above / slope
            if SLOW_TIME_CONSTANT_RANGE[0] <= candidate <= SLOW_TIME_CONSTANT_RANGE[1]:
                slow = candidate
    return CoolingCurve(
        fast_drop=round(drop, 2), fast_time_constant=fast, tail_hours=round(tail_hours, 2), slow_time_constant=slow
    )
