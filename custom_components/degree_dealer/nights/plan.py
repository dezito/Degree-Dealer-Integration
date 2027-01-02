"""The plan for the next night: the depths to test and to stay above, the recovery start, and the check of the plan's models."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
import math
from statistics import median, quantiles
from typing import Any

from ..const import DEFAULT_HEAT_UP_RATE
from ..model import HEAT_AFTER_MAX_HOURS, SetbackOption, heat_after_ok, heat_up_hours, recovery_lead, recovery_offset
from .heat_up import _number, _time
from .records import JUDGE_SLACK

# the depths tried while trying setbacks is switched on, and the valid nights wanted of each
TEST_DEPTHS = (1.0, 2.0, 3.0)
TEST_NIGHTS = 3
# a test depth must leave the house this long to cool before heating starts
TEST_MIN_COOLING_HOURS = 2.0
# a night counts for a depth within this
DEPTH_TOLERANCE = 0.25  # K
# the plan for a night is fixed this long before it starts, so the automation has it in time
PLAN_LEAD = timedelta(hours=1)
# a depth that missed comfort in at least this share of at least this many judged nights is
# not used again (the depths below it still are)
COMFORT_MISS_SHARE = 0.5
COMFORT_MIN_NIGHTS = 2
# and a house that really cooled (indoor start - lowest)
RISE_MIN_DROP = 1.0  # K
# the learnt return rise (upper quartile) is used after this many nights; until the second
# count it can only raise the configured one, and it is never below the floor
RETURN_RISE_MIN_NIGHTS = 5
RETURN_RISE_TRUST_NIGHTS = 10
RETURN_RISE_FLOOR = 0.5  # K
# the model check compares what the plan predicted with what the last nights measured
CHECK_NIGHTS = 10
# the plan cools the house in two stages once this many checked nights told the two models apart
# and the two stages predicted the drop better (by TWO_STAGE_MARGIN to switch to them, not worse
# to stay) and the degree hours at least as well
TWO_STAGE_MIN_NIGHTS = 3
TWO_STAGE_MARGIN = 0.05  # K
# a night tells the models apart when their drops differ by this much or their degree hours by
# TWO_STAGE_DISTINCT_HOURS
TWO_STAGE_DISTINCT = 0.05  # K
TWO_STAGE_DISTINCT_HOURS = 0.5  # K*h
# the models start at comfort, the night measures from where the house was: only nights that
# started within this of where the house usually starts against comfort (the median; sensors and
# setpoints can differ for good) compare them, as a warm evening favours the one that cools more
TWO_STAGE_START = 0.3  # K
# the two stages are only used while the newest night that compared them is this recent: a plan
# that no longer sets back (no prediction to check) must not keep them for good
TWO_STAGE_MAX_AGE = timedelta(days=30)


def _summary(pairs: list[tuple[float, float]]) -> dict[str, Any] | None:
    """Mean predicted, mean measured, mean error (measured - predicted) and mean absolute error."""
    if not pairs:
        return None
    count = len(pairs)
    return {
        "nights": count,
        "predicted": round(sum(predicted for predicted, _ in pairs) / count, 2),
        "measured": round(sum(measured for _, measured in pairs) / count, 2),
        "error": round(sum(measured - predicted for predicted, measured in pairs) / count, 2),
        "mean_abs_error": round(sum(abs(measured - predicted) for predicted, measured in pairs) / count, 2),
    }


def model_check(nights: list[dict[str, Any]]) -> dict[str, Any]:
    """How well the model predicted the last nights (CHECK_NIGHTS of each kind), in shadow mode (it only
    chooses the model of cooling, two_stage_in_use).

    Only valid nights without a room left out for a window, whose setpoints went as deep as the plan said and whose heating started at
    the plan's time count: another depth or start (the owner's own automation, a change by hand)
    is not what was predicted, a later start cools the house longer. The saving is the degree
    hours measured times the heat loss coefficient the plan used: the meter cannot show a saving
    this small (the days vary more), the heat loss coefficient is checked on its own
    (model.energy_check). The heat-up time predicted is the plan's dead time plus the rise the
    house really needed at the plan's heat-up rate (how deep it cooled is the drop's check), only for a learnt rate (a
    guessed one says nothing about the model); one that was not warm again counts with the time
    and rise so far and is counted as unfinished. The outdoor temperature is checked for nights
    planned with the forecast, also nights with a window open (it does not change the weather).
    """
    pairs: dict[str, list[tuple[float, float]]] = {"drop": [], "saving_kwh": [], "recovery_hours": [], "outdoor": []}
    unfinished: list[bool] = []
    candidates: list[tuple[dict[str, float], dict[str, float], float, float, float, str | None]] = []
    cooling = "single"  # the model the newest checked plan used
    last: str | None = None
    for night in nights:
        measured = night.get("measured")
        predicted = night.get("predicted")
        if (
            night.get("reason") in (None, "window")
            and night.get("outdoor_planned_source") == "forecast"
            and _number(night.get("outdoor_planned"))
            and _number(night.get("outdoor"))
        ):
            pairs["outdoor"].append((night["outdoor_planned"], night["outdoor"]))
            last = night.get("date")
        if not (
            night.get("valid")
            # a room left out for a window: its draught may have cooled the others; as one aired in the heat-up after it
            and not night.get("rooms_left_out")
            and not night.get("unjudged")
            and isinstance(measured, dict)
            and isinstance(predicted, dict)
            and _number(predicted.get("depth"))
            and _number(night.get("depth"))
            and abs(night["depth"] - predicted["depth"]) <= DEPTH_TOLERANCE
            and (recovery := _time(night.get("recovery_start"))) is not None
            and (planned := _time(night.get("planned_recovery"))) is not None
            and abs(recovery - planned) <= JUDGE_SLACK
        ):
            continue
        last = night.get("date")
        if _number(predicted.get("drop")) and _number(measured.get("drop")):
            pairs["drop"].append((predicted["drop"], measured["drop"]))
        # heated up after the night the predicted saving leaves the morning after sunrise out, the degree hours do not
        if not night.get("heat_after") and _number(predicted.get("saving_kwh")) and _number(predicted.get("ua")) and _number(measured.get("kelvin_hours")):
            pairs["saving_kwh"].append((predicted["saving_kwh"], predicted["ua"] * measured["kelvin_hours"] / 1000))
        rate, rise = predicted.get("heat_up_rate"), measured.get("recovery_rise")
        dead = predicted.get("dead_time") if _number(predicted.get("dead_time")) else 0.0
        if (
            predicted.get("rate_learnt") is True
            and _number(rate)
            and rate > 0
            and _number(rise)
            and _number(measured.get("recovery_hours"))
        ):
            # a house that did not rise at all (still cold when the watch ended) counts too: the worst case
            pairs["recovery_hours"].append((dead + max(rise, 0.0) / rate, measured["recovery_hours"]))
            unfinished.append(bool(measured.get("recovery_bound")))
        # the two models of cooling on the same nights: what the plan used and the other one
        single, two = _cooling(predicted, "single"), _cooling(predicted, "two_stage")
        if (
            single
            and two
            and _number(measured.get("drop"))
            and _number(measured.get("kelvin_hours"))
            and _number(measured.get("start_offset"))
        ):
            candidates.append((single, two, measured["drop"], measured["kelvin_hours"], measured["start_offset"], night.get("date")))
        if isinstance(predicted.get("cooling"), str):
            cooling = predicted["cooling"]
    check: dict[str, Any] = {key: _summary(values[-CHECK_NIGHTS:]) for key, values in pairs.items()}
    if check["recovery_hours"] is not None:
        check["recovery_hours"]["unfinished"] = sum(unfinished[-CHECK_NIGHTS:])
    candidates = candidates[-CHECK_NIGHTS:]
    usual = median(candidate[4] for candidate in candidates) if candidates else 0.0
    both = [candidate for candidate in candidates if abs(candidate[4] - usual) <= TWO_STAGE_START]
    check["two_stage"] = _two_stage_check([candidate[:4] for candidate in both], cooling)
    if check["two_stage"] is not None:
        check["two_stage"]["newest_night"] = both[-1][5]
    check["newest_night"] = last
    return check


def two_stage_in_use(check: dict[str, Any] | None, now: datetime) -> bool:
    """Whether the plan cools in two stages: better (model_check) on nights no older than TWO_STAGE_MAX_AGE."""
    if not check or not check.get("better") or not isinstance(check.get("newest_night"), str):
        return False
    try:
        newest = date.fromisoformat(check["newest_night"])
    except ValueError:
        return False
    return now.date() - newest <= TWO_STAGE_MAX_AGE


def _cooling(predicted: dict[str, Any], model: str) -> dict[str, float] | None:
    """The drop and degree hours one model of cooling predicted (None for a plan from before the
    two stages: it has no degree hours to compare)."""
    values = predicted.get(model)
    if isinstance(values, dict) and _number(values.get("drop")) and _number(values.get("kelvin_hours")):
        return {"drop": values["drop"], "kelvin_hours": values["kelvin_hours"]}
    return None


def _two_stage_check(both: list[tuple[dict[str, float], dict[str, float], float, float]], cooling: str) -> dict[str, Any] | None:
    """How well each model of cooling predicted the same nights, and whether the plan uses the two stages.

    Only the room temperature is measured (the drop and the degree hours below where the night
    started), not the heat: the check is on the curve's shape. cooling: the model the newest plan
    used, so switching to the two stages takes a margin and staying with them does not.
    """
    if not both:
        return None
    count = len(both)

    def error(index: int, key: str, measured_index: int) -> float:
        return round(sum(abs(night[measured_index] - night[index][key]) for night in both) / count, 2)

    distinct = sum(
        1
        for single, two, _, _ in both
        if abs(single["drop"] - two["drop"]) > TWO_STAGE_DISTINCT
        or abs(single["kelvin_hours"] - two["kelvin_hours"]) > TWO_STAGE_DISTINCT_HOURS
    )
    check = {
        "nights": count,
        "distinct_nights": distinct,
        "drop_error": error(1, "drop", 2),
        "single_drop_error": error(0, "drop", 2),
        "kelvin_hours_error": error(1, "kelvin_hours", 3),
        "single_kelvin_hours_error": error(0, "kelvin_hours", 3),
    }
    margin = 0.0 if cooling == "two_stage" else TWO_STAGE_MARGIN
    check["better"] = (
        distinct >= TWO_STAGE_MIN_NIGHTS
        and check["drop_error"] <= check["single_drop_error"] - margin
        and check["kelvin_hours_error"] <= check["single_kelvin_hours_error"]
    )
    return check


def night_prediction(
    option: SetbackOption,
    comfort: float,
    ua: float,
    heat_up_rate: float,
    margin: float,
    rate_learnt: bool,
    dead_time: float | None = None,
    cooling: str = "single",
    models: dict[str, SetbackOption | None] | None = None,
) -> dict[str, Any]:
    """What the model says a night at the option's depth does, in the terms the night records.

    drop: below comfort at the lowest; saving_kwh: the lower heat loss; recovery_hours: from the
    start of heating until within the margin of comfort (when a night counts as warm again): the
    dead time, then heat_up_rate (rate_learnt: learnt from the nights, not the default).
    cooling: the model of cooling the option comes from (single, two_stage); models: each model's
    option at the same depth, so the model check can compare them on the same nights.
    """
    drop = max(comfort - option.lowest_temperature, 0.0)
    shapes = {
        name: {
            "drop": round(max(comfort - other.lowest_temperature, 0.0), 2),
            "kelvin_hours": other.kelvin_hours,
            "saving_kwh": other.saving_kwh,
        }
        for name, other in (models or {}).items()
        if other is not None
    }
    return {
        "cooling": cooling,
        **shapes,
        "depth": option.depth,
        "drop": round(drop, 2),
        "saving_kwh": option.saving_kwh,
        "recovery_hours": round((dead_time or 0.0) + max(drop - margin, 0.0) / heat_up_rate, 2) if heat_up_rate > 0 else None,
        "ua": round(ua, 1),
        "heat_up_rate": heat_up_rate,
        "rate_learnt": rate_learnt,
        "dead_time": dead_time,
    }


def _near(night: dict[str, Any], depth: float) -> bool:
    return night.get("valid") and night.get("depth") is not None and abs(night["depth"] - depth) <= DEPTH_TOLERANCE


def depth_counts(nights: list[dict[str, Any]], depths: tuple[float, ...] = TEST_DEPTHS) -> dict[float, int]:
    """Valid nights with each depth (whoever set it)."""
    return {depth: sum(1 for night in nights if _near(night, depth)) for depth in depths}


def _kept_missing(nights: list[dict[str, Any]]) -> bool:
    """A depth's nights kept missing comfort: cold in the morning in at least half of two or more judged nights."""
    judged = [night for night in nights if night.get("comfort_reached") is not None]
    missed = sum(1 for night in judged if not night["comfort_reached"])
    return len(judged) >= COMFORT_MIN_NIGHTS and missed >= COMFORT_MISS_SHARE * len(judged)


def comfort_cap(nights: list[dict[str, Any]], cap: float) -> float:
    """The deepest setback still allowed: below each depth that kept missing comfort."""
    judged = [night for night in nights if night.get("valid") and night.get("comfort_reached") is not None and night.get("depth")]
    for depth in sorted({night["depth"] for night in judged}):
        if _kept_missing([night for night in judged if abs(night["depth"] - depth) <= DEPTH_TOLERANCE]):
            return min(cap, _half_degrees(depth - 0.5))
    return cap


def learnt_return_rise(nights: list[dict[str, Any]], configured: float) -> float | None:
    """The return rise of a recovery (upper quartile), once enough nights had one.

    Only nights in which the house really cooled and heated back up count. The rise depends
    mostly on the valves opening fully, not on the depth (a deeper setback recovers longer,
    which recovery_kwh covers). Measured against the night's return with closed valves, it is
    more likely too high than too low; until enough nights it can only raise the configured one.
    """
    rises = [
        night["return_rise"]
        for night in nights
        if night.get("valid")
        and night.get("return_rise") is not None
        and night.get("recovery_start")
        and (night.get("drop") or 0) >= RISE_MIN_DROP
    ]
    if len(rises) < RETURN_RISE_MIN_NIGHTS:
        return None
    rise = quantiles(rises, n=4)[2]
    if len(rises) < RETURN_RISE_TRUST_NIGHTS:
        rise = max(rise, configured)
    return round(max(rise, RETURN_RISE_FLOOR), 1)


def _step_passed(nights: list[dict[str, Any]], depth: float) -> bool:
    """The depth went well, so the next one up may be tried: it did not keep missing comfort (the model's own rule,
    _kept_missing, user decision: one cold morning among warm ones does not close it) and a night at it was warm again in
    time, or (its mornings not judged: the owner's automation, a guessed heat-up rate) it has all its nights without a
    cold morning."""
    near = [night for night in nights if _near(night, depth)]
    if _kept_missing(near):
        return False
    if any(night.get("comfort_reached") for night in near):
        return True
    return len(near) >= TEST_NIGHTS and not any(night.get("comfort_reached") is False for night in near)


def choose_test_depth(nights: list[dict[str, Any]], cap: float, losing: float | None = None) -> float | None:
    """The test depth to try tonight, step by step up: the allowed depth with the fewest valid nights (the shallowest
    first), until each has enough. A depth is tried only once the one below went well (_step_passed), so it stops at
    the first limit: nothing deeper than a depth that kept missing comfort, nor from losing on, the shallowest depth the model says loses
    money with a learnt return rise (coordinator). The limit only stops the tests: the model picks the night's depth
    itself in half degrees, and comfort_cap keeps it above a depth that kept missing comfort."""
    counts = depth_counts(nights)
    open_depths = []
    for index, depth in enumerate(TEST_DEPTHS):
        if depth > cap + 1e-9 or (losing is not None and depth >= losing - 1e-9):
            break
        if index and not _step_passed(nights, TEST_DEPTHS[index - 1]):
            break
        if counts[depth] < TEST_NIGHTS:
            open_depths.append(depth)
    if not open_depths:
        return None
    return min(open_depths, key=lambda depth: (counts[depth], depth))


def finished_tests(nights: list[dict[str, Any]], cap: float) -> bool:
    """Nothing is left to try within cap, the deepest setback the owner's own settings allow (the largest setback, the
    lowest room temperature set and the weekly plan's night temperature, coordinator._tests_done): every depth up to the
    first limit has its nights, or the tests stopped at a depth that kept missing comfort (comfort_cap holds that depth
    back, as the coordinator's cap does). Limits that change from night to night are not counted, so the tests are never
    ended while one could still run: the mould limit, a cold spell, a missing forecast, a depth the model says loses
    money (it can pay on a colder night) or that the night is too short to heat up from (it follows the night's outdoor
    temperature), and a heat-up rate not learnt yet. In a house where one of them always holds, the switch stays on."""
    return choose_test_depth(nights, comfort_cap(nights, cap)) is None


# a float a little under a half degree (21.4 - 18.9 = 2.4999999999999982) is that half degree
HALF_DEGREE_EPSILON = 1e-9  # K


def _half_degrees(value: float) -> float:
    """Down to half degrees: a limit (the lowest room temperature, the time to heat up) is never
    passed, not even by a rounding."""
    return max(math.floor((value + HALF_DEGREE_EPSILON) * 2) / 2, 0.0)


def depth_cap(comfort: float, min_room_temperature: float, max_setback: float) -> float:
    """The deepest setback the settings allow, in half degrees.

    The comfort temperature is rounded to 0.01 K first: it is a smoothed setpoint, so 20.9999 is
    21 °C and still allows 3 K above 18 °C. The lowest room temperature is not: a mould limit of
    18.004 °C allows 2.5 K below 21 °C, not 3.
    """
    return _half_degrees(min(max_setback, round(comfort, 2) - min_room_temperature))


def _hours(window_start: datetime, window_end: datetime) -> float:
    return (window_end.astimezone(UTC) - window_start.astimezone(UTC)).total_seconds() / 3600


def recoverable_depth(
    window_start: datetime, window_end: datetime, heat_up_rate: float, dead_time: float | None = None, after: bool = False
) -> float:
    """The deepest test that still leaves the house time to cool before heating starts. after: heating starts when
    the night ends: the whole night cools, and the house must be warm again within HEAT_AFTER_MAX_HOURS after it."""
    if heat_up_rate <= 0:
        return 0.0
    if after:
        if _hours(window_start, window_end) < TEST_MIN_COOLING_HOURS:
            return 0.0
        return _half_degrees(max(HEAT_AFTER_MAX_HOURS - recovery_lead(dead_time), 0.0) * heat_up_rate)
    hours = _hours(window_start, window_end) - recovery_lead(dead_time) - TEST_MIN_COOLING_HOURS
    return _half_degrees(hours * heat_up_rate)


def recovery_start(
    window_start: datetime,
    window_end: datetime,
    depth: float,
    heat_up_rate: float,
    dead_time: float | None = None,
    after: bool = False,
) -> datetime | None:
    """When to go back to the day setpoint: early enough for a room that cooled the whole depth.

    The same rule as the setback economics (model.recovery_offset), on real time (a night with a
    clock change is an hour shorter or longer). after: when the night ends (no preheat). None: no
    setback, or one that cannot be recovered within the night (after it: within HEAT_AFTER_MAX_HOURS).
    """
    if after:
        return window_end if heat_after_ok(depth, heat_up_rate, dead_time) else None
    start = window_start.astimezone(UTC)
    offset = recovery_offset(_hours(window_start, window_end), depth, heat_up_rate, dead_time)
    if not offset:
        return None
    return (start + timedelta(hours=offset)).astimezone(window_start.tzinfo)


def warm_at(window_end: datetime, depth: float, heat_up_rate: float, dead_time: float | None = None, after: bool = False) -> datetime:
    """When a room that cooled the whole depth is warm again: the night's end, or heated up after it (in real time)."""
    hours = heat_up_hours(depth, heat_up_rate, dead_time) if after else None
    if not hours:
        return window_end
    return (window_end.astimezone(UTC) + timedelta(hours=hours)).astimezone(window_end.tzinfo)


def moved_night(plan: dict[str, Any], start: datetime, end: datetime, now: datetime) -> dict[str, Any] | None:
    """The plan of a night whose times were changed while it was running: the same depth, heated up for the
    new end. None for another night, or one that has not started (it is planned anew)."""
    try:
        old_start, old_end = datetime.fromisoformat(plan["start"]), datetime.fromisoformat(plan["end"])
    except (KeyError, TypeError, ValueError):
        return None
    if not old_start <= now < old_end or start >= old_end or end <= now:
        return None
    moved = {**plan, "start": start.isoformat(), "end": end.isoformat(), "predicted": None, "curve": None}
    if plan.get("depth") and plan.get("recovery_start"):
        rate = plan.get("heat_up_rate") or DEFAULT_HEAT_UP_RATE
        after = bool(plan.get("heat_after"))
        recovery = recovery_start(start, end, plan["depth"], rate, plan.get("dead_time"), after)
        if after:
            recovery = end  # it was planned to heat up after the night: still when it ends
        moved["recovery_start"] = (recovery or now).isoformat()  # too short to recover in: heat now
        warm = warm_at(end, plan["depth"], rate, plan.get("dead_time"), after)
        if plan.get("heat_cut") and (cut := _time(plan.get("warm_at"))) is not None and end <= cut < warm:
            warm = cut  # the weekly plan's change still ends the heat-up
        moved["warm_at"] = warm.isoformat()
    elif "warm_at" in plan:
        moved["warm_at"] = end.isoformat()
    return moved
