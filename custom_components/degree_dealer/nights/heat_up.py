"""How fast the house heats up again after a night, learnt from the last nights' recoveries."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from statistics import quantiles
from typing import Any

# the heat-up rate of the house is learnt from the recoveries of the last nights (house mean,
# from the start of heating until warm again), so a gradual heat-up, valve presetting and the
# thermostats' own control are in it: the lower quartile of the last nights, once enough had one
RECOVERY_RATE_NIGHTS = 5
RECOVERY_RATE_MIN_NIGHTS = 3
# a recovery counts when the house rose at least this much; a shorter one than this counts as
# taking this long (slower than it was: a sensor dropping out of the house mean can lift it
# across the target in one sample, and a fast house must still learn its rate under 1 K)
RECOVERY_RATE_MIN_RISE = 0.3  # K
RECOVERY_RATE_MIN_HOURS = 0.5
# one that was not warm again before the watch ended counts as a bound (rise so far / time so
# far) when it was watched at least this long: dropping it would make the house look faster.
# Without the minimum rise it gives none: a house that did not warm up says nothing about how
# fast it can, and a rate near zero would stop every setback and so every new measurement
RECOVERY_RATE_MIN_BOUND_HOURS = 1.0
# slower rates are raised to the lower end; faster ones are not plausible for a whole house
# (a glitch) and give none
RECOVERY_RATE_RANGE = (0.05, 3.0)  # K/h
# only rates from nights this recent count: last season's house, presetting or automation is
# not this one's, and a rate too slow to allow a setback ages out (back to the 1 K cap)
RECOVERY_RATE_MAX_AGE = timedelta(days=30)
# the heating's dead time: from the start of heating until the house mean rose this much, less the
# time the rise after it says that took (the radiators and pipes warm up first). A night whose
# rise after it is too short for a rate gives none; longer than the maximum is not a dead time
DEAD_TIME_RISE = 0.2  # K
DEAD_TIME_MAX = 3.0  # h
# the heat-up rate (after the dead time) follows the outdoor temperature once this many recent
# nights (of at most the last OUTDOOR_FIT_MAX_NIGHTS within RECOVERY_RATE_MAX_AGE: an older night
# is another season's plant) span at least OUTDOOR_FIT_SPREAD; the slope is kept within
# OUTDOOR_SLOPE_RANGE (K/h per K), and it makes the rate at most OUTDOOR_FASTER_MAX faster than
# learnt (a few nights' fit is noisy, and a faster rate starts the heating later)
OUTDOOR_FIT_NIGHTS = 6
OUTDOOR_FIT_MAX_NIGHTS = 20
OUTDOOR_FIT_SPREAD = 3.0  # K
OUTDOOR_SLOPE_RANGE = (-0.1, 0.1)
OUTDOOR_FASTER_MAX = 0.25  # share of the learnt rate


def _time(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _hours_between(first: datetime, second: datetime) -> float:
    return (second.astimezone(UTC) - first.astimezone(UTC)).total_seconds() / 3600


def _recovery_rate(night: dict[str, Any], recovery: datetime | None, comfort_at: datetime | None) -> tuple[float | None, bool]:
    """The house's heat-up rate in this night's recovery and whether it is only a bound.

    From the start of heating until warm again. A recovery that was not warm again before the
    watch ended gives the rate so far (rise so far over time so far): it was still heating,
    and dropping the night would make the house look faster. A window during the recovery
    leaves the night out.
    """
    start_temp = night.get("indoor_recovery")
    if recovery is None or start_temp is None or night.get("return_cut"):
        return None, False
    if comfort_at is not None:
        temp, at, bound = night.get("indoor_comfort"), comfort_at, False
    else:
        temp, at, bound = night.get("indoor_last"), _time(night.get("last_at")), True
    if temp is None or at is None:
        return None, False
    hours = (at - recovery).total_seconds() / 3600
    rise = temp - start_temp
    if rise < RECOVERY_RATE_MIN_RISE or (bound and hours < RECOVERY_RATE_MIN_BOUND_HOURS):
        return None, False
    low, high = RECOVERY_RATE_RANGE
    rate = rise / max(hours, RECOVERY_RATE_MIN_HOURS)
    if rate > high:
        return None, False
    return round(max(rate, low), 3), bound


def _heat_up_split(
    night: dict[str, Any], recovery: datetime | None, comfort_at: datetime | None
) -> tuple[float | None, float | None, bool]:
    """(dead time in h, heat-up rate after it in K/h, bound) of this night's recovery.

    The rate is the rise from the end of the dead time (DEAD_TIME_RISE above where heating
    started) until warm again; the dead time is the time until then less what that rate needs
    for the first DEAD_TIME_RISE. One that was not warm again counts as a bound, as the whole
    recovery's rate does. A window during the recovery leaves the night out.
    """
    dead_at, dead_temp, start_temp = _time(night.get("dead_at")), night.get("indoor_dead"), night.get("indoor_recovery")
    if recovery is None or dead_at is None or dead_temp is None or start_temp is None or night.get("return_cut"):
        return None, None, False
    if comfort_at is not None:
        temp, at, bound = night.get("indoor_comfort"), comfort_at, False
    else:
        temp, at, bound = night.get("indoor_last"), _time(night.get("last_at")), True
    if temp is None or at is None:
        return None, None, False
    hours = _hours_between(dead_at, at)
    rise = temp - dead_temp
    if rise < RECOVERY_RATE_MIN_RISE or (bound and hours < RECOVERY_RATE_MIN_BOUND_HOURS):
        return None, None, False
    low, high = RECOVERY_RATE_RANGE
    rate = rise / max(hours, RECOVERY_RATE_MIN_HOURS)
    if rate > high:
        return None, None, False
    rate = max(rate, low)
    waited = _hours_between(recovery, dead_at)
    dead = min(max(waited - (dead_temp - start_temp) / rate, 0.0), waited)
    if dead > DEAD_TIME_MAX:
        return None, None, False
    return round(dead, 2), round(rate, 3), bound


def _number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _recent(night: dict[str, Any], now: datetime) -> bool:
    try:
        return now - datetime.fromisoformat(night["end"]) <= RECOVERY_RATE_MAX_AGE
    except (KeyError, TypeError, ValueError):
        return False  # stored by another version


def _usable_rate(night: dict[str, Any]) -> bool:
    """A rate within today's rules (an earlier version clamped instead of dropping)."""
    rate = night.get("heat_up_rate")
    if not isinstance(rate, int | float):
        return False
    # aired while it heated up after the night, or not warm when the weekly plan cut that heat-up: not the house's rate
    if night.get("unjudged") or (night.get("heat_cut") and night.get("heat_up_rate_bound")):
        return False
    low, high = RECOVERY_RATE_RANGE
    # a bound at the floor is an earlier version's night that did not warm up at all
    return low <= rate <= high and not (night.get("heat_up_rate_bound") and rate <= low)


def _usable_split(night: dict[str, Any]) -> bool:
    """A dead time and a rate after it within today's rules."""
    rate, dead = night.get("heat_up_rate_after"), night.get("dead_time")
    if not (_number(rate) and _number(dead)):
        return False
    low, high = RECOVERY_RATE_RANGE
    return low <= rate <= high and not (night.get("heat_up_rate_after_bound") and rate <= low) and 0.0 <= dead <= DEAD_TIME_MAX


def _explained(night: dict[str, Any], dead: float, rate: float) -> bool:
    """Whether a night without a split was warm again within dead + its rise / rate (so far, if not warm)."""
    measured = night.get("measured")
    if not isinstance(measured, dict) or not (_number(measured.get("recovery_rise")) and _number(measured.get("recovery_hours"))):
        return False
    return dead + max(measured["recovery_rise"], 0.0) / rate >= measured["recovery_hours"]


@dataclass(frozen=True, slots=True)
class HeatUp:
    """How the house heats up again after a night, learnt from the last nights."""

    rate: float  # K/h: after the dead time when there is one, else the whole recovery's
    dead_time: float | None  # h, None until enough nights had one
    outdoor: float | None  # mean outdoor temperature of the nights it came from
    nights: int


def learnt_heat_up(nights: list[dict[str, Any]], now: datetime) -> HeatUp | None:
    """How fast the house heats up again after a night, from the last nights' recoveries.

    Only the last nights count, and only recent ones: a gradual heat-up or a new valve
    presetting makes the older ones too fast. None until enough nights had a recovery: the
    setback stays capped then. Once at least RECOVERY_RATE_MIN_NIGHTS of them had a dead time,
    the rate is the lower quartile of the rates after it and the dead time the upper quartile
    (both the slow end, so heating starts early rather than late), as long as each of the
    others measured by this version (a long dead time, too short a rise after it) was warm again
    within the time those give: leaving out a slow one would make the house look faster. Until
    then the lower quartile of the whole recoveries' rates with the fixed margin. Not the rooms' own heat-up rates: they are
    only learnt from a setpoint far above the room, which a gradual heat-up never gives, and are
    faster than a recovery with the owner's automation, valve presetting and thermostats in it.
    """
    rated = [night for night in nights if night.get("valid") and _usable_rate(night) and _recent(night, now)][
        -RECOVERY_RATE_NIGHTS:
    ]
    if len(rated) < RECOVERY_RATE_MIN_NIGHTS:
        return None
    split = [night for night in rated if _usable_split(night)]
    # an earlier version's night has no split measured (no "heat_up_rate_after" stored)
    unsplit = [night for night in rated if "heat_up_rate_after" in night and not _usable_split(night)]
    dead_time: float | None = None
    used, rates = rated, [night["heat_up_rate"] for night in rated]
    if len(split) >= RECOVERY_RATE_MIN_NIGHTS:
        rate_after = quantiles([night["heat_up_rate_after"] for night in split], n=4, method="inclusive")[0]
        dead = quantiles([night["dead_time"] for night in split], n=4, method="inclusive")[2]
        if all(_explained(night, dead, rate_after) for night in unsplit):
            used, rates, dead_time = split, [night["heat_up_rate_after"] for night in split], round(dead, 2)
    outdoors = [night["outdoor"] for night in used if _number(night.get("outdoor"))]
    return HeatUp(
        rate=round(quantiles(rates, n=4, method="inclusive")[0], 3),
        dead_time=dead_time,
        outdoor=round(sum(outdoors) / len(outdoors), 1) if outdoors else None,
        nights=len(used),
    )


@dataclass(frozen=True, slots=True)
class HeatUpTonight:
    rate: float  # K/h at tonight's outdoor temperature
    slope: float | None  # K/h per K outdoor temperature
    source: str | None  # "nights" (fitted), "time_constant" (only slower when colder) or None
    # the last limit that applied to tonight's rate: "slope" (the change per K at the end of
    # OUTDOOR_SLOPE_RANGE, for a night at another outdoor temperature than the learnt one),
    # "measured" (faster only within the outdoor temperatures measured), "faster" (at most
    # OUTDOOR_FASTER_MAX faster), "forecast" (not faster without a forecast), "range"
    # (RECOVERY_RATE_RANGE) or None
    limit: str | None = None


def heat_up_rate_at(
    heat_up: HeatUp,
    nights: list[dict[str, Any]],
    now: datetime,
    outdoor: float | None,
    time_constant: float | None,
    faster: bool = True,
) -> HeatUpTonight:
    """The learnt heat-up rate at tonight's outdoor temperature.

    A colder night loses more heat while the house heats up; a plant whose supply follows the
    outdoor temperature can make up for it, or more. With enough recent nights over a spread of
    outdoor temperatures the change per K is fitted to their rates after the dead time (only once
    it is learnt: a whole recovery's rate has the dead time in it, more so for a shallow night,
    and the test depths change with the season). It makes the rate faster only within the
    outdoor temperatures measured and by at most OUTDOOR_FASTER_MAX, and only when faster is
    allowed (tonight's outdoor temperature is a forecast, not the evening's), slower also beyond
    them. Without the fit the time constant gives it (dT/dt changes by 1/tau per K outdoor at the
    same heating power), only for a night colder than the learnt one: a missing fit must not make
    heating start later.
    """
    if outdoor is None or heat_up.outdoor is None:
        return HeatUpTonight(heat_up.rate, None, None)
    points = [
        (float(night["outdoor"]), float(night["heat_up_rate_after"]))
        for night in nights
        if heat_up.dead_time is not None
        and night.get("valid")
        and _usable_rate(night)
        and _usable_split(night)
        and _number(night.get("outdoor"))
        and _recent(night, now)
    ][-OUTDOOR_FIT_MAX_NIGHTS:]
    slope_low, slope_high = OUTDOOR_SLOPE_RANGE

    def at(temperature: float, slope: float) -> float:
        return heat_up.rate + slope * (temperature - heat_up.outdoor)

    temperatures = [temperature for temperature, _ in points]
    if len(points) >= OUTDOOR_FIT_NIGHTS and max(temperatures) - min(temperatures) >= OUTDOOR_FIT_SPREAD:
        mean_t = sum(temperatures) / len(points)
        mean_r = sum(rate for _, rate in points) / len(points)
        fitted = sum((t - mean_t) * (r - mean_r) for t, r in points) / sum((t - mean_t) ** 2 for t in temperatures)
        slope = min(max(fitted, slope_low), slope_high)
        limit = "slope" if slope != fitted and outdoor != heat_up.outdoor else None
        within = min(max(outdoor, min(temperatures)), max(temperatures))
        rate, source = min(at(outdoor, slope), at(within, slope)), "nights"
        if rate < at(outdoor, slope):
            limit = "measured"
        cap = heat_up.rate * (1 + OUTDOOR_FASTER_MAX) if faster else heat_up.rate
        if rate > cap:
            rate, limit = cap, "faster" if faster else "forecast"
    elif time_constant is not None and time_constant > 0:
        slope = min(1 / time_constant, slope_high)
        limit = "slope" if slope < 1 / time_constant and outdoor < heat_up.outdoor else None
        rate, source = at(min(outdoor, heat_up.outdoor), slope), "time_constant"
    else:
        return HeatUpTonight(heat_up.rate, None, None)
    low, high = RECOVERY_RATE_RANGE
    if not low <= rate <= high:
        rate, limit = min(max(rate, low), high), "range"
    return HeatUpTonight(round(rate, 3), round(slope, 4), source, limit)
