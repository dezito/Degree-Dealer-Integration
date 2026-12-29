"""Heating model: pure calculations without Home Assistant, so they are easy to test.

Units: temperatures in °C, temperature differences in K, time in hours, energy in kWh,
heat loss coefficient (UA) in W/K and money in the configured currency.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
import math
from collections.abc import Sequence
from typing import Any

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

# supply advice: valve demand (%) of the most demanding room
DEMAND_VERY_LOW = 30.0
DEMAND_LOW = 50.0
DEMAND_HIGH = 90.0
STARVED_MINUTES = 30.0

SIMULATION_STEP = 0.1  # h
# the predicted room temperature of a setback is kept every half hour (simulate_setback's curve)
CURVE_STEP_HOURS = 0.5
CURVE_STEP = round(CURVE_STEP_HOURS / SIMULATION_STEP)  # steps
# heating starts as early as a room that cooled the whole setback needs, plus this margin (the
# heating's dead time and some slack, while the dead time is not learnt)
RECOVERY_MARGIN_HOURS = 0.5
# with a learnt dead time: the dead time plus this slack (it is measured from when heating really
# started; the owner's automation may run every 10 minutes, and the nights vary): 20 minutes, the
# start a judged night may be late by (nights.JUDGE_SLACK)
RECOVERY_SLACK_HOURS = 1 / 3
# heating that starts when the night ends (without preheat): the rooms are below the day temperature this long after
# the night at most, so a deeper setback is no option
HEAT_AFTER_MAX_HOURS = 8.0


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


@dataclass(frozen=True, slots=True)
class RoomDemand:
    """Smoothed valve demand (0-100 %) of one room."""

    name: str
    demand: float | None
    cold_minutes: float = 0.0
    exclude: bool = False


@dataclass(frozen=True, slots=True)
class Advice:
    """Advice for the value the heating controller can control (supply or return limit)."""

    action: str  # raise / lower / hold
    target: float
    delta: float
    reason: str
    key_room: str | None
    key_demand: float | None


def _rooms_in_use(rooms: list[RoomDemand]) -> list[RoomDemand]:
    return [room for room in rooms if not room.exclude and room.demand is not None]


def _starved(rooms: list[RoomDemand]) -> list[RoomDemand]:
    """Rooms that have been cold for a while with the valve (almost) fully open."""
    return [room for room in rooms if room.cold_minutes >= STARVED_MINUTES and (room.demand or 0.0) >= DEMAND_HIGH]


def _advice(base: float, delta: float, reason: str, minimum: float, maximum: float, key: RoomDemand) -> Advice:
    target = min(max(base + delta, minimum), maximum)
    if delta and target == base:
        reason = "at_limit"
    delta = round(target - base, 1)
    action = "raise" if delta > 0 else "lower" if delta < 0 else "hold"
    return Advice(action, round(target, 1), delta, reason, key.name, round(key.demand or 0.0, 1))


def advise_supply(base: float | None, rooms: list[RoomDemand], supply_min: float, supply_max: float) -> Advice | None:
    """Lowest supply temperature that keeps the most demanding room warm.

    For plants that control the supply (mixing loop, heat exchanger, boiler, heat pump).
    The valves should be mostly open: then the water gives off most of its heat before it
    returns. Mostly closed valves mean the supply is hotter than the house needs.
    """
    rooms = _rooms_in_use(rooms)
    if base is None or not rooms:
        return None
    key = max(rooms, key=lambda room: room.demand or 0.0)
    key_demand = key.demand or 0.0
    if starved := _starved(rooms):
        delta, reason = (2.0 if len(starved) > 1 else 1.0), "rooms_starved"
    elif key_demand < DEMAND_VERY_LOW:
        delta, reason = -2.0, "valves_mostly_closed"
    elif key_demand < DEMAND_LOW:
        delta, reason = -1.0, "valves_partly_closed"
    else:
        delta, reason = 0.0, "in_band"
    return _advice(base, delta, reason, supply_min, supply_max, key)


LIMITER_MARGIN = 1.0  # K: the return limiter counts as active this close to the limit


def advise_return_limit(
    base: float | None,
    return_temperature: float | None,
    rooms: list[RoomDemand],
    target: float | None,
    limit_min: float,
    limit_max: float,
) -> Advice | None:
    """Lowest return limit that still lets every room get enough heat.

    For directly connected district heating, where the supply comes from the utility and the
    controller can only limit the return temperature by throttling the flow. A lower limit
    makes the water give off more heat before it leaves the house; too low and the flow is cut
    so much that rooms go cold.
    """
    rooms = _rooms_in_use(rooms)
    if base is None or not rooms:
        return None
    key = max(rooms, key=lambda room: room.demand or 0.0)
    limiting = return_temperature is not None and return_temperature >= base - LIMITER_MARGIN
    if starved := _starved(rooms):
        if limiting:
            delta, reason = (2.0 if len(starved) > 1 else 1.0), "return_starved"
        else:
            # the limiter is not holding the flow back: a higher limit would not help
            delta, reason = 0.0, "starved_not_limited"
    elif target is not None and base > target + 0.5:
        delta, reason = -1.0, "above_target"
    else:
        delta, reason = 0.0, "at_target"
    return _advice(base, delta, reason, limit_min, limit_max, key)


@dataclass(frozen=True, slots=True)
class ReturnTariff:
    """A motivation tariff settled on the year's return temperature."""

    annual_return: float  # °C, the year's return so far (weighted as the utility does)
    penalty_temperature: float  # °C, charged per K above it
    penalty_rate: float  # money per K per kWh of the year's heat
    bonus_temperature: float | None = None  # °C, a bonus per K below it (None: no bonus)
    bonus_rate: float = 0.0  # money per K per kWh
    # °C, the year's supply: with it the lift is weighted by volume, as most utilities do
    forward_temperature: float | None = None


@dataclass(frozen=True, slots=True)
class SetbackInputs:
    comfort: float
    outdoor: float
    hours: float
    ua: float
    time_constant: float
    heat_up_rate: float
    heat_price: float
    return_penalty: float  # money per K return temperature per MWh (used without a tariff)
    recovery_return_rise: float  # K the return rises while recovering
    min_room_temperature: float
    # the utility's tariff and the heat used so far in its year; without both the whole rise is
    # charged at the highest of return_penalty and the tariff's rates, as if the year's return
    # were above the limit
    tariff: ReturnTariff | None = None
    year_kwh: float | None = None
    # h from the start of heating until the house starts to rise (None: not learnt, the margin
    # covers it and heat_up_rate is the whole recovery's)
    dead_time: float | None = None
    # the two stages of cooling (fit_cooling_curve: K tonight and h, then h); with all three the
    # house cools in two stages instead of with time_constant alone
    fast_drop: float | None = None
    fast_time_constant: float | None = None
    slow_time_constant: float | None = None
    # the share of the heat put back that is lost to hotter water (a heat pump, a condensing boiler)
    recovery_loss: float = 0.0
    # heating starts when the night ends (hours), not in time to be warm then: the morning's heat-up is in the setback,
    # at most heat_after_until hours after the night (the weekly plan's next change; None: no limit), and its lower
    # heat loss is a saving only for saving_after hours after it (until the sun is up; None: all of it)
    heat_after: bool = False
    heat_after_until: float | None = None
    saving_after: float | None = None

    @property
    def two_stage(self) -> bool:
        return (
            self.fast_drop is not None
            and self.fast_drop >= 0
            and self.fast_time_constant is not None
            and self.fast_time_constant > 0
            and self.slow_time_constant is not None
            and self.slow_time_constant > 0
        )


@dataclass(frozen=True, slots=True)
class SetbackOption:
    depth: float
    lowest_temperature: float
    saving_kwh: float
    saving_cost: float
    penalty_cost: float
    recovery_hours: float
    # K*h the room temperature is below comfort (what the model check measures); the saving can
    # rest on less of it (with two stages only the slow stage's)
    kelvin_hours: float = 0.0

    @property
    def net(self) -> float:
        return self.saving_cost - self.penalty_cost


def _overlap(low: float, high: float, start: float, end: float) -> float:
    return max(0.0, min(high, end) - max(low, start))


def _volume_factor(tariff: ReturnTariff | None, rise: float) -> float:
    """How much more a recovery weighs in a volume weighted return than in an energy weighted one.

    While recovering the water cools less (supply - return - rise instead of supply - return),
    so each kWh takes more water.
    """
    if tariff is None or tariff.forward_temperature is None:
        return 1.0
    cooling = tariff.forward_temperature - tariff.annual_return
    if cooling <= 0:
        return 1.0
    return max(cooling / max(cooling - rise, 1.0), 1.0)


def return_tariff_cost(inputs: SetbackInputs, recovery_kwh: float) -> float:
    """What the recovery costs beside its heat: the return tariff, or the efficiency a heat pump or a condensing boiler loses
    while it makes hotter water."""
    lost = inputs.recovery_loss * inputs.heat_price * max(recovery_kwh, 0.0)
    return _tariff_cost(inputs, recovery_kwh) + lost


def _tariff_cost(inputs: SetbackInputs, recovery_kwh: float) -> float:
    """Extra return tariff caused by the recovery (marginal: only what it adds to the year's bill).

    The recovery raises the return by recovery_return_rise while it delivers recovery_kwh. The
    tariff is settled on the year's return: the recovery lifts it by rise * recovery / year
    (more when the utility weights by volume) and the tariff is charged per K above the penalty
    temperature (or a bonus is lost per K below the bonus temperature) on the year's heat. The
    heat used so far is a smaller year than the whole year, so the lift above the penalty
    temperature is overestimated rather than underestimated. Below the bonus temperature a bigger
    year leaves more of the lift there, so while the year's return is below it the whole lift
    loses bonus. Without the tariff or the year's heat the whole rise is charged at the highest
    rate known (the configured one, or the tariff's).
    """
    if recovery_kwh <= 0:
        return 0.0
    tariff = inputs.tariff
    kelvin_kwh = inputs.recovery_return_rise * recovery_kwh * _volume_factor(tariff, inputs.recovery_return_rise)
    if tariff is None or inputs.year_kwh is None or inputs.year_kwh <= 0:
        rate = max(inputs.return_penalty / 1000, 0.0)
        if tariff is not None:
            rate = max(rate, tariff.penalty_rate, tariff.bonus_rate)
        return rate * kelvin_kwh
    year_kwh = max(inputs.year_kwh, recovery_kwh)
    low = tariff.annual_return
    high = low + kelvin_kwh / year_kwh
    cost = tariff.penalty_rate * _overlap(low, high, tariff.penalty_temperature, math.inf) * year_kwh
    if tariff.bonus_temperature is not None and low < tariff.bonus_temperature:
        cost += tariff.bonus_rate * kelvin_kwh
    # the two parts are taken on different years and can count the same K*kWh twice: no more than
    # the whole rise at the higher rate, which is also what a stale tariff is charged
    return min(cost, max(tariff.penalty_rate, tariff.bonus_rate) * kelvin_kwh)


def tariff_charge(tariff: ReturnTariff, year_kwh: float) -> float:
    """The return tariff's charge for a year's heat at the tariff's annual return: the penalty per K
    above the penalty temperature times the year's kWh, minus the bonus per K below the bonus
    temperature times the year's kWh. Negative is a bonus.

    The annual return is already the utility's weighted return, so no volume factor is applied
    (return_tariff_cost applies _volume_factor to the marginal rise only).
    """
    charge = tariff.penalty_rate * max(tariff.annual_return - tariff.penalty_temperature, 0.0) * year_kwh
    if tariff.bonus_temperature is not None:
        charge -= tariff.bonus_rate * max(tariff.bonus_temperature - tariff.annual_return, 0.0) * year_kwh
    return charge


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


def recovery_lead(dead_time: float | None) -> float:
    """Hours heating starts earlier than depth / heat-up rate: the learnt dead time plus some
    slack, or the fixed margin while the dead time is not learnt."""
    return RECOVERY_MARGIN_HOURS if dead_time is None else dead_time + RECOVERY_SLACK_HOURS


def recovery_offset(hours: float, depth: float, heat_up_rate: float, dead_time: float | None = None) -> float | None:
    """Hours after the night start to go back to the day setpoint (None: no setback).

    Early enough for a room that cooled the whole depth, whatever the cooling time constant: it
    is the time Degree Dealer publishes, so the economics are worked out with it too. 0 means
    the setback cannot be recovered within the night. dead_time: the heating's learnt dead time
    (heat_up_rate is then the rate after it).
    """
    if depth <= 0 or heat_up_rate <= 0:
        return None
    return max(hours - depth / heat_up_rate - recovery_lead(dead_time), 0.0)


def heat_up_hours(depth: float, heat_up_rate: float, dead_time: float | None = None) -> float | None:
    """Hours a room that cooled the whole depth needs to be warm again, with the same lead as the recovery start
    (recovery_offset). None without a setback or a rate."""
    if depth <= 0 or heat_up_rate <= 0:
        return None
    return depth / heat_up_rate + recovery_lead(dead_time)


def heat_after_ok(depth: float, heat_up_rate: float, dead_time: float | None = None) -> bool:
    """A setback that heats up after the night is warm again within HEAT_AFTER_MAX_HOURS."""
    hours = heat_up_hours(depth, heat_up_rate, dead_time)
    return hours is not None and hours <= HEAT_AFTER_MAX_HOURS + 1e-9


def setback_hours(inputs: SetbackInputs, depth: float) -> tuple[float, float]:
    """(hours from the night start when heating starts, hours the setback lasts until warm again): the recovery start
    and the night's end, or with heat_after the night's end and the heat-up after it."""
    if inputs.heat_after:
        after = heat_up_hours(depth, inputs.heat_up_rate, inputs.dead_time) or 0.0
        if inputs.heat_after_until is not None:
            after = min(after, max(inputs.heat_after_until, 0.0))  # the plan gives something else then
        return inputs.hours, inputs.hours + after
    return recovery_offset(inputs.hours, depth, inputs.heat_up_rate, inputs.dead_time) or 0.0, inputs.hours


def simulate_setback(
    inputs: SetbackInputs, depth: float, curve: list[tuple[float, float]] | None = None
) -> SetbackOption:
    """Let the house cool towards comfort - depth and heat it back up at the published time.

    curve: when given, it is filled with the predicted room temperature (hours from the window
    start, °C) at the start, every CURVE_STEP_HOURS and at the setback's end; the results do not
    change with it.

    Heating starts at recovery_offset (as if the house cooled the whole depth), so a house that
    cools slowly is warm again early and saves less. With heat_after it starts when the night ends
    and the setback lasts until a room that cooled the whole depth is warm again (setback_hours), at
    most until the weekly plan gives something else: the cooler morning saves too, but only until the
    sun is up (saving_after: the sun and the day's own heat would lower the heating anyway, so in doubt
    it is not counted), and its heat-up is paid for. kelvin_hours are of the whole setback. With the two stages of cooling the house
    falls fast_drop within a few fast time constants and then cools with the slow time constant
    (the shape fit_cooling_curve measures from the valve closing); otherwise with time_constant.
    The fast stage is the air and the radiators at the thermostats, not the walls the heat leaves
    through: with two stages only the slow stage's degree hours are a saving (conservative; the
    ventilation's share of the fast stage is left out). With a learnt dead time the house holds its
    temperature for that long before it rises (the radiators warm up first). The saving is the lower heat loss while the
    house is cooler (UA * K-hours below comfort). The heat stored in the house is put back during
    recovery, which raises the return temperature. The tariff is settled on the year's return,
    so only the part of the rise that ends above the penalty temperature (or below a bonus
    temperature) costs money.
    """
    comfort = inputs.comfort
    floor = min(max(comfort - depth, inputs.min_room_temperature), comfort)
    decay = math.exp(-SIMULATION_STEP / inputs.time_constant)
    two_stage = inputs.two_stage
    # two stages: K above outdoor of the slow part (walls, furniture) and of the fast part (air,
    # radiator), which together make the room temperature
    fast0 = min(inputs.fast_drop or 0.0, max(comfort - inputs.outdoor, 0.0)) if two_stage else 0.0
    slow0 = max(comfort - inputs.outdoor, 0.0) - fast0
    slow_part, fast_part = slow0, fast0
    if two_stage:
        slow_decay = math.exp(-SIMULATION_STEP / inputs.slow_time_constant)  # type: ignore[operator]
        fast_decay = math.exp(-SIMULATION_STEP / inputs.fast_time_constant)  # type: ignore[operator]
    start, hours = setback_hours(inputs, depth)
    steps = max(round(hours / SIMULATION_STEP), 0)
    # heated up after the night: its lower heat loss is a saving only until the sun is up
    saves_until = inputs.hours + inputs.saving_after if inputs.heat_after and inputs.saving_after is not None else math.inf
    rising = start + (inputs.dead_time or 0.0)
    temp = lowest = comfort
    kelvin_hours = saving_hours = 0.0
    recovery_hours = 0.0
    if curve is not None:
        curve.append((0.0, comfort))
    for step in range(steps):
        if step * SIMULATION_STEP >= start - 1e-9:
            if temp < comfort:
                if step * SIMULATION_STEP >= rising - 1e-9:
                    temp = min(comfort, temp + inputs.heat_up_rate * SIMULATION_STEP)
                recovery_hours += SIMULATION_STEP
        elif two_stage:
            if temp > floor:
                slow_part *= slow_decay
                fast_part *= fast_decay
                temp = inputs.outdoor + slow_part + fast_part
                if temp < floor:
                    # the thermostats hold the night setpoint from here
                    fast_part = floor - inputs.outdoor - slow_part
                    temp = floor
        else:
            temp = max(floor, inputs.outdoor + (temp - inputs.outdoor) * decay) if temp > inputs.outdoor else temp
        lowest = min(lowest, temp)
        kelvin_hours += (comfort - temp) * SIMULATION_STEP
        if step * SIMULATION_STEP < saves_until - 1e-9:
            saving_hours += (min(comfort - temp, slow0 - slow_part) if two_stage else comfort - temp) * SIMULATION_STEP
        if curve is not None and (step + 1) % CURVE_STEP == 0 and (step + 1) * SIMULATION_STEP <= hours + 1e-9:
            curve.append((round((step + 1) * SIMULATION_STEP, 6), temp))
    if curve is not None and curve[-1][0] < hours - 1e-9:
        curve.append((hours, temp))
    saving_kwh = inputs.ua * saving_hours / 1000
    # stored heat (C = UA * tau) plus the normal heat loss while recovering
    stored = inputs.ua * inputs.time_constant * (comfort - lowest)
    if two_stage:
        # each stage's heat (UA * its time constant * how far it fell); the larger of the two models,
        # so the return tariff is not taken too low with a shape that is still being checked
        stored = max(
            stored,
            inputs.ua
            * (
                inputs.slow_time_constant * max(slow0 - slow_part, 0.0)  # type: ignore[operator]
                + inputs.fast_time_constant * max(fast0 - fast_part, 0.0)  # type: ignore[operator]
            ),
        )
    recovery_kwh = (stored + inputs.ua * max(comfort - inputs.outdoor, 0.0) * recovery_hours) / 1000
    penalty = return_tariff_cost(inputs, recovery_kwh)
    return SetbackOption(
        depth=depth,
        lowest_temperature=round(lowest, 2),
        saving_kwh=round(saving_kwh, 3),
        saving_cost=round(saving_kwh * inputs.heat_price, 2),
        penalty_cost=round(penalty, 2),
        recovery_hours=round(recovery_hours, 2),
        kelvin_hours=round(kelvin_hours, 2),
    )


def plan_setback(
    inputs: SetbackInputs, max_setback: float, min_saving: float, step: float = 0.5
) -> tuple[SetbackOption | None, list[SetbackOption]]:
    """The most profitable setback depth, or None when no depth saves at least min_saving."""
    if inputs.hours <= 0 or inputs.outdoor >= inputs.comfort - 0.5:
        return None, []
    options = []
    depth = step
    while depth <= max_setback + 1e-9:
        # a depth that cannot be recovered within the night (or, heated up after it, within HEAT_AFTER_MAX_HOURS) is no option
        if (
            heat_after_ok(depth, inputs.heat_up_rate, inputs.dead_time)
            if inputs.heat_after
            else recovery_offset(inputs.hours, depth, inputs.heat_up_rate, inputs.dead_time)
        ):
            options.append(simulate_setback(inputs, round(depth, 2)))
        depth += step
    worth_it = [option for option in options if option.net >= min_saving]
    best = max(worth_it, key=lambda option: option.net) if worth_it else None
    return best, options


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
