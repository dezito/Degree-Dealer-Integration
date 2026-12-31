"""Nights: what a setback did (recorded from the samples) and the plan for the next night.

Plain dicts and pure functions, so the live updates, the history replay and the store share
them. The depth is applied by the thermostat control (controller.py) or the owner's own automation.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
import math
from statistics import median, quantiles
from typing import Any

from .const import DEFAULT_HEAT_UP_RATE
from .model import HEAT_AFTER_MAX_HOURS, SetbackOption, heat_after_ok, heat_up_hours, recovery_lead, recovery_offset

# the depths tried while trying setbacks is switched on, and the valid nights wanted of each
TEST_DEPTHS = (1.0, 2.0, 3.0)
TEST_NIGHTS = 3
# a test depth must leave the house this long to cool before heating starts
TEST_MIN_COOLING_HOURS = 2.0
# a night counts for a depth within this
DEPTH_TOLERANCE = 0.25  # K
# the plan for a night is fixed this long before it starts, so the automation has it in time
PLAN_LEAD = timedelta(hours=1)
# a night is watched this long after it ends, in case the recovery runs late
NIGHT_TAIL = timedelta(hours=3)
# a record must start this soon after the night starts (not after a restart in the middle)
NIGHT_START_GRACE = timedelta(minutes=30)
# the live updates and the history replay take a sample this often
SAMPLE_INTERVAL = timedelta(minutes=5)
# the setpoints went back up by at least this: the recovery started
RECOVERY_STEP = 0.5  # K
# a thermostat this much below its setpoint at the start has begun the setback (house_sample)
SETPOINT_LOWERED = 0.05  # K
# back within the setpoint margin this late after the night end at the latest
COMFORT_GRACE = timedelta(minutes=15)
# comfort is only judged when heating started this soon after the plan's recovery start (the
# automation may run every 10 minutes); a later start is the automation's, not the depth's
JUDGE_SLACK = timedelta(minutes=20)
# a depth that missed comfort in at least this share of at least this many judged nights is
# not used again (the depths below it still are)
COMFORT_MISS_SHARE = 0.5
COMFORT_MIN_NIGHTS = 2
# the return rise of a night needs this many return samples before and after the recovery start
RETURN_MIN_BEFORE = 6
RETURN_MIN_AFTER = 3
# and a house that really cooled (indoor start - lowest)
RISE_MIN_DROP = 1.0  # K
# the learnt return rise (upper quartile) is used after this many nights; until the second
# count it can only raise the configured one, and it is never below the floor
RETURN_RISE_MIN_NIGHTS = 5
RETURN_RISE_TRUST_NIGHTS = 10
RETURN_RISE_FLOOR = 0.5  # K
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
# the median room setpoint going up starts the recovery only when the mean went up this much
# too (in a larger house, one room changed by hand is not a recovery)
RECOVERY_MEAN_STEP = 0.25  # K
# a night with more samples than this share missing is not used
MAX_MISSING_SHARE = 0.2
NIGHTS_MAX = 120  # with a setback
NIGHTS_WITHOUT_SETBACK_MAX = 14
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
# what a night record takes over from the night's plan (also when the history is replayed again)
PLAN_FIELDS = (
    "plan",
    "planned_recovery",
    "rate_learnt",
    "predicted",
    "curve",
    "outdoor_planned",
    "outdoor_planned_source",
    "warm_at",
    "heat_after",
    "heat_cut",
)


def _time(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _until(night: dict[str, Any]) -> datetime:
    """Until when the night's setback lasts: the plan's warm_at when it heats up after the night, else its end."""
    end = datetime.fromisoformat(night["end"])
    planned = _time(night.get("warm_at"))
    return planned if planned is not None and planned > end else end


def new_night(
    start: datetime,
    end: datetime,
    comfort: float,
    indoor: float,
    plan: str | None,
    planned_recovery: str | None = None,
    rate_learnt: bool | None = None,
    predicted: dict[str, Any] | None = None,
    outdoor_planned: float | None = None,
    outdoor_planned_source: str | None = None,
    curve: list[list[Any]] | None = None,
    warm_at: str | None = None,
    heat_after: bool = False,
    heat_cut: bool = False,
) -> dict[str, Any]:
    """A record for the night from start to end; indoor is the house before it cooled.

    predicted: what the model said the plan's depth would do (night_prediction), and
    outdoor_planned: the outdoor temperature the plan was worked out with, for the model check.
    curve: the room temperature the plan's depth was predicted to follow ([[time, °C]]); kept on
    the newest night only (learning.HouseLearner._finish_night). warm_at: when the plan has the
    house warm again; later than the end when it heats up after the night (no preheat, heat_after):
    the night is then measured and judged until then (_until), as the model works it out. heat_cut:
    the weekly plan gives something else at warm_at, before the house is warm again: the heat-up is
    not measured beyond it (the plan is not judged either: its rate_learnt is false). A heat-up after
    the night is not that of one within it (the morning, the sun): learnt apart (coordinator).
    """
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "comfort": comfort,
        "indoor_start": indoor,
        "plan": plan,
        "planned_recovery": planned_recovery,
        # whether the plan's recovery start rested on a learnt heat-up rate
        "rate_learnt": rate_learnt,
        "predicted": predicted,
        "curve": curve,
        "outdoor_planned": outdoor_planned,
        "outdoor_planned_source": outdoor_planned_source,
        "warm_at": warm_at,
        "heat_after": heat_after,
        "heat_cut": heat_cut,
        "setpoint_min": None,
        "setpoint_median_min": None,
        "setpoint_morning": None,
        "lowest": None,
        "recovery_start": None,
        "indoor_recovery": None,
        "dead_at": None,
        "indoor_dead": None,
        "comfort_at": None,
        "indoor_comfort": None,
        "indoor_last": None,
        "last_at": None,
        "return_sum": 0.0,
        "return_count": 0,
        "return_peak": None,
        "return_after": 0,
        "return_missing": 0,
        "return_stopped": False,
        "outdoor_sum": 0.0,
        "outdoor_count": 0,
        # how far the house was below where it started (K), summed over the night's samples
        "deficit_sum": 0.0,
        "deficit_count": 0,
        "samples": 0,
        "missing": 0,
        "invalid": None,
    }


# observe_night without the setpoint of the thermostats that answer: the setpoint stands in
_SAME = object()


def cut_heat_up(night: dict[str, Any] | None, change: datetime | None) -> bool:
    """End a heat-up after the night (a plan or a record) at the weekly plan's next change, when that comes before the
    house is warm again: a night moved, or a plan edited in the morning, after the cut was worked out. As a cut planned
    (coordinator._plan_night): heat_cut, and its rate not learnt, so a cold morning there is not judged. True when cut."""
    # a record already warm again keeps its verdict
    if not night or not night.get("heat_after") or change is None or not night.get("warm_at") or night.get("comfort_at"):
        return False
    try:
        end, warm = datetime.fromisoformat(night["end"]), datetime.fromisoformat(night["warm_at"])
    except (KeyError, TypeError, ValueError):
        return False  # stored by another version
    if not end <= change < warm:
        return False
    night["warm_at"] = change.astimezone(warm.tzinfo).isoformat()
    night["heat_cut"], night["rate_learnt"] = True, False
    return True


def _airing_invalidates(night: dict[str, Any], now: datetime) -> bool:
    """Whether a window opened now makes the night invalid (house_sample: leaves its room out): until the night's end
    and its grace, or, heated up after the night, until its end; a window after that leaves the morning unjudged
    (airing on waking: the night had cooled by then)."""
    end = datetime.fromisoformat(night["end"])
    return now < end if night.get("heat_after") else now <= end + COMFORT_GRACE


def observe_night(
    night: dict[str, Any],
    now: datetime,
    indoor: float | None,
    setpoint: float | None,
    return_temperature: float | None,
    outdoor: float | None,
    window_open: bool,
    margin: float,
    setpoint_median: float | None = None,
    invalidating: bool | None = None,
    setpoint_live: Any = _SAME,
) -> None:
    """One sample (house means) during the night or the watch after it.

    setpoint_median: the median of the room setpoints. A gradual heat-up raises the rooms one
    step at a time, not all at once, so the recovery has started when most rooms went up
    (the median) even while the mean is still less than a step up. window_open: a window or
    door open anywhere (the valves open for it: the return peak is cut); invalidating: whether
    it makes the night invalid (house_sample: only when too many rooms had one), else the same.
    setpoint_live: the setpoint of only the thermostats that answer now (house_sample), for the
    setpoint the house went back to where it is higher than setpoint.
    """
    end = datetime.fromisoformat(night["end"])
    until = _until(night)
    # the setback until warm again: with a heat-up after the night its morning too, as the model has it
    in_night = now < until
    recovering = night["recovery_start"] is not None
    # a heat-up after the night cut by the weekly plan: not measured beyond it
    measuring = not (night.get("heat_cut") and now >= until)
    if window_open:
        # until the comfort verdict: a window opened after it must not hide a cold morning
        if (window_open if invalidating is None else invalidating) and night["comfort_at"] is None and now <= until + COMFORT_GRACE:
            if _airing_invalidates(night, now):
                night["invalid"] = "window"
            else:
                # aired while it heats up after the night: the morning is not judged (nor its heat-up measured,
                # return_cut), the night itself is
                night["unjudged"] = True
        # the valves open for the window, not for the recovery; before the house is warm again
        # the peak is not complete yet
        night["return_stopped"] = True
        if night["comfort_at"] is None:
            night["return_cut"] = True
    if in_night:
        night["samples"] += 1
        if indoor is None or setpoint is None:
            night["missing"] += 1
        if setpoint is not None and not recovering:
            night["setpoint_min"] = setpoint if night["setpoint_min"] is None else min(night["setpoint_min"], setpoint)
        if setpoint_median is not None and not recovering:
            # .get: a night stored by an earlier version has no median yet
            low_median = night.get("setpoint_median_min")
            night["setpoint_median_min"] = setpoint_median if low_median is None else min(low_median, setpoint_median)
        if indoor is not None:
            night["lowest"] = indoor if night["lowest"] is None else min(night["lowest"], indoor)
            # .get: a night stored by an earlier version has no sum yet (and no prediction to check)
            night["deficit_sum"] = night.get("deficit_sum", 0.0) + max(night["indoor_start"] - indoor, 0.0)
            night["deficit_count"] = night.get("deficit_count", 0) + 1
        if outdoor is not None and now < end:
            # the night's own: the plan and the heat-up rate's fit go by the night's outdoor temperature
            night["outdoor_sum"] += outdoor
            night["outdoor_count"] += 1
    low = night["setpoint_min"]
    low_median = night.get("setpoint_median_min")
    rose = setpoint is not None and low is not None and (
        setpoint >= low + RECOVERY_STEP
        or (
            setpoint >= low + RECOVERY_MEAN_STEP
            and setpoint_median is not None
            and low_median is not None
            and setpoint_median >= low_median + RECOVERY_STEP
        )
    )
    if not recovering and low is not None and night["comfort"] - low >= RECOVERY_STEP and rose:
        night["recovery_start"] = now.isoformat()
        recovering = True
    # the setpoint the house went back to: the highest of the heat-up and the watch after the
    # night. A gradual heat-up passes lower steps on its way: warm at one of them is not warm
    # again, so a step up after it waits for the house again. A thermostat gone keeps its night
    # setpoint in the night's setpoint, so the one of the thermostats that answer counts when it
    # is higher; never lower (one gone may have gone back higher than the others)
    known = [value for value in (setpoint, None if setpoint_live is _SAME else setpoint_live) if value is not None]
    live = max(known) if known else None
    if recovering and live is not None:
        morning = night.get("setpoint_morning")
        if morning is None or live > morning:
            night["setpoint_morning"] = live
            if night["comfort_at"] is not None and night["indoor_comfort"] < _comfort_target(night, margin):
                night["comfort_at"] = night["indoor_comfort"] = None
    if recovering and measuring and night["comfort_at"] is None and indoor is not None:
        # the house when heating started (the first sample with a temperature) and the latest
        # one, for the heat-up rate of a recovery that is not warm again before the watch ends
        if night.get("indoor_recovery") is None:
            night["indoor_recovery"] = indoor
        night["indoor_last"] = indoor
        night["last_at"] = now.isoformat()
        # the end of the dead time: the first sample DEAD_TIME_RISE above where heating started
        if night.get("dead_at") is None and indoor >= night["indoor_recovery"] + DEAD_TIME_RISE:
            night["dead_at"], night["indoor_dead"] = now.isoformat(), indoor
    if return_temperature is None:
        if in_night or recovering:
            night["return_missing"] += 1
    elif recovering:
        if not night["return_stopped"]:
            peak = night["return_peak"]
            night["return_peak"] = return_temperature if peak is None else max(peak, return_temperature)
            night["return_after"] += 1
    elif in_night:
        night["return_sum"] += return_temperature
        night["return_count"] += 1
    target = _comfort_target(night, margin)
    if recovering and measuring and night["comfort_at"] is None and indoor is not None and indoor >= target:
        night["comfort_at"] = now.isoformat()
        night["indoor_comfort"] = indoor


def _comfort_target(night: dict[str, Any], margin: float) -> float:
    """Warm again: within the margin of where the house started, but not above comfort (a warm
    evening) nor above the setpoint it went back to (a morning kept cooler than the evening)."""
    target = min(night["indoor_start"], night["comfort"])
    # .get: a night stored by an earlier version has none
    if (morning := night.get("setpoint_morning")) is not None:
        target = min(target, morning)
    return target - margin


def _hours_between(first: datetime, second: datetime) -> float:
    return (second.astimezone(UTC) - first.astimezone(UTC)).total_seconds() / 3600


def _measured(night: dict[str, Any], recovery: datetime | None, comfort_at: datetime | None) -> dict[str, Any]:
    """What the night did, in the terms of the model: drop, degree hours and heat-up.

    drop and kelvin_hours are measured from where the house started the night, over the night
    itself, as the model works them out from comfort: room sensors that read above or below the
    setpoints read so all night, and the setpoints (not the sensors) go down by the depth. The
    heat-up runs from the start of heating until warm again (recovery_hours, recovery_rise);
    one that was not warm again before the watch ended gives the time and rise so far (bound:
    it took at least that long).
    """
    lowest = night["lowest"]
    hours = _hours_between(datetime.fromisoformat(night["start"]), _until(night))
    count = night.get("deficit_count") or 0
    recovery_hours, reached, bound = None, None, False
    if recovery is not None and comfort_at is not None:
        recovery_hours, reached = _hours_between(recovery, comfort_at), night.get("indoor_comfort")
    elif recovery is not None and (last := _time(night.get("last_at"))) is not None:
        recovery_hours, reached, bound = _hours_between(recovery, last), night.get("indoor_last"), True
    start_temp = night.get("indoor_recovery")
    return {
        "drop": round(max(night["indoor_start"] - lowest, 0.0), 2) if lowest is not None else None,
        "kelvin_hours": round(night.get("deficit_sum", 0.0) / count * hours, 2) if count else None,
        "recovery_hours": round(max(recovery_hours, 0.0), 2) if recovery_hours is not None else None,
        "recovery_rise": round(reached - start_temp, 2) if reached is not None and start_temp is not None else None,
        "recovery_bound": bound,
        # where the house started against the comfort the plan worked from
        "start_offset": round(night["indoor_start"] - night["comfort"], 2),
    }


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


# a room's temperature, setpoint, window or door open (for OPENING_MIN_OPEN) and a contact on at all
RoomSample = tuple[float | None, float | None, bool, bool]


def start_rooms(night: dict[str, Any], rooms: dict[str, RoomSample]) -> None:
    """Each room's temperature and setpoint as the night starts, so a room can be left out later."""
    night["room_start"] = {area: [sample[0], sample[1]] for area, sample in rooms.items()}
    setpoints = [sample[1] for sample in rooms.values() if sample[1] is not None]
    night["setpoint_start"] = sum(setpoints) / len(setpoints) if setpoints else None
    night["opened"] = []
    night["room_last"] = {area: [sample[0], sample[1]] for area, sample in rooms.items()}
    night["members"] = [None, None]
    night["offsets"] = [0.0, 0.0, 0.0]
    # whether a thermostat has gone below where it started (house_sample: a late start)
    night["setpoint_lowered"] = False


def _mean_change(values: dict[str, list[float | None]], start: dict[str, list[float | None]], areas: list[str], index: int) -> float | None:
    changes = [value - begin for area in areas if (value := values[area][index]) is not None and (begin := start[area][index]) is not None]
    return sum(changes) / len(changes) if changes else None


def house_sample(
    night: dict[str, Any], now: datetime, rooms: dict[str, RoomSample]
) -> tuple[float | None, float | None, float | None, bool, bool, float | None]:
    """The house's indoor temperature, setpoint and median setpoint for observe_night, without
    the rooms that had a window or door open, whether one is open, whether that makes the night
    invalid, and the setpoint of only the rooms whose thermostat answers now (None without one).

    A room whose window or door opens before the comfort verdict is left out for the rest of the
    night (it was cooled by outdoor air, its thermostat may have shut). The house is the mean at
    the start plus the mean change of the rooms that count; whenever those change (a room left
    out, a room without a value at the start that starts reporting) the values are rebased so they
    go on from where they were. A sensor that is gone keeps its room at its last reading (warmer
    while cooling, colder while heating, so no saving or comfort is gained from it) and the room
    goes on from its new reading when it is back. A contact that is on but not yet open long
    enough (OPENING_MIN_OPEN) also keeps the room at its last reading, so a thermostat's own window
    mode does not move the house. The night is invalid once more than half of the rooms are left
    out, or when one is left out after heating started (it would hide a cold room from the
    comfort verdict). A record started by an earlier version (no room_start) has plain means and
    any window makes it invalid.
    """
    samples = {area: (*sample, sample[2])[:4] for area, sample in rooms.items()}
    any_open = any(sample[2] for sample in samples.values())
    start: dict[str, list[float | None]] | None = night.get("room_start")
    if not start:
        temperatures = [sample[0] for sample in samples.values() if sample[0] is not None]
        setpoints = [sample[1] for sample in samples.values() if sample[1] is not None]
        return (
            sum(temperatures) / len(temperatures) if temperatures else None,
            sum(setpoints) / len(setpoints) if setpoints else None,
            median(setpoints) if setpoints else None,
            any_open,
            any_open,
            sum(setpoints) / len(setpoints) if setpoints else None,
        )
    last: dict[str, list[float | None]] = night.setdefault("room_last", {})
    offsets: list[float] = night.setdefault("offsets", [0.0, 0.0, 0.0])
    members: list[list[str] | None] = night.setdefault("members", [None, None])
    opened = set(night.get("opened") or [])
    newly: set[str] = set()
    if night["comfort_at"] is None and _airing_invalidates(night, now):
        newly = {area for area, sample in samples.items() if sample[2] and area in start and area not in opened}
        night["opened"] = sorted(opened | newly)
    elif night["comfort_at"] is None and now <= _until(night) + COMFORT_GRACE and any(
        sample[2] and area in start and area not in opened for area, sample in samples.items()
    ):
        # aired while it heats up after the night: the morning is not judged (observe_night)
        night["unjudged"] = True
    # what each room reads now: a contact on or a sensor gone keeps its last reading
    now_values: dict[str, list[float | None]] = {}
    filled: set[str] = set()  # a setpoint that starts from this sample
    for area in start:
        sample = samples.get(area)
        previous = last.get(area, [None, None])
        if sample is None or sample[3]:
            now_values[area] = list(previous)
            continue
        last[area] = [value if value is not None else old for value, old in zip((sample[0], sample[1]), previous, strict=True)]
        now_values[area] = list(last[area])
        for index, value in enumerate(now_values[area]):
            if start[area][index] is None and value is not None:
                start[area][index] = value  # no value when the night started: from its first one
                if index == 1:
                    filled.add(area)
    # a thermostat below where it started: the setback has begun, so a setpoint that starts from
    # now on may be a night value. One that starts before is where the house goes back to. A night
    # started by an earlier version does not know: every late start counts as one from the night
    lowered = any(
        (value := now_values[area][1]) is not None and (begin := start[area][1]) is not None and value < begin - SETPOINT_LOWERED
        for area in start
        if area not in filled
    )
    if lowered:
        night["setpoint_lowered"] = True
    if filled and night.get("setpoint_lowered", True):
        # its setpoint starts from a night value: not where the house went back to
        night["setpoint_late"] = sorted({*night.get("setpoint_late", []), *filled})
    if night.get("setpoint_start") is None:
        begins = [values[1] for values in start.values() if values[1] is not None]
        night["setpoint_start"] = sum(begins) / len(begins) if begins else None
    kept = [area for area in start if area not in night["opened"]]
    results: list[float | None] = []
    for index, base in ((0, night["indoor_start"]), (1, night.get("setpoint_start"))):
        current = sorted(area for area in kept if now_values[area][index] is not None and start[area][index] is not None)
        before = members[index]
        if before is not None and before != current and before and current:
            # the rooms that count changed: go on from the value the previous rooms give now
            known = {area: now_values[area] for area in before}
            old = _mean_change(known, start, before, index)
            new = _mean_change(now_values, start, current, index)
            if old is not None and new is not None:
                offsets[index] += old - new
            if index == 1:
                old_setpoints = [value[1] for value in known.values() if value[1] is not None]
                new_setpoints = [now_values[area][1] for area in current]
                if old_setpoints and new_setpoints:
                    offsets[2] += median(old_setpoints) - median(new_setpoints)
        if current:
            members[index] = current
        change = _mean_change(now_values, start, current, index)
        results.append(base + change + offsets[index] if change is not None and base is not None else None)
    setpoints = [now_values[area][1] for area in (members[1] or []) if area in kept and now_values[area][1] is not None]
    middle = median(setpoints) + offsets[2] if setpoints else None
    invalid = 2 * len(night["opened"]) > len(start) or bool(newly and night["recovery_start"] is not None)
    # the rooms whose thermostat answers now (not one gone or behind a contact), from where they
    # started: the change of these rooms from the start, without the rebasing of the rooms that
    # count (a room that left or joined shifts it, and one that started from a night value is
    # not back where it started when it is back at that)
    late = set(night.get("setpoint_late", []))
    answering = [
        area
        for area in kept
        if area not in late and (sample := samples.get(area)) is not None and not sample[3] and sample[1] is not None
    ]
    change = _mean_change(now_values, start, answering, 1)
    base = night.get("setpoint_start")
    live = base + change if change is not None and base is not None else None
    return results[0], results[1], middle, any_open, invalid, live


def finish_night(night: dict[str, Any]) -> dict[str, Any]:
    """What the night did: depth, lowest temperature, recovery, comfort and return rise."""
    start = datetime.fromisoformat(night["start"])
    end = datetime.fromisoformat(night["end"])
    until = _until(night)  # warm again by then: the night's end, or after a heat-up after the night
    low = night["setpoint_min"]
    depth = round(night["comfort"] - low, 1) if low is not None else None
    recovery = _time(night["recovery_start"])
    comfort_at = _time(night["comfort_at"])
    planned = _time(night["planned_recovery"])
    # only a recovery that started when the plan said is judged: a later one (the owner's own
    # schedule, a restart) is late by design, an earlier one (by hand) warm by design
    # nor one planned on a guessed heat-up rate: a miss would be the guess's, and capping the
    # depth for it would keep the house from ever measuring its rate
    comfort_reached = None
    if (
        recovery is not None
        and planned is not None
        and night.get("rate_learnt") is True
        and abs(recovery - planned) <= JUDGE_SLACK
    ):
        comfort_reached = None if night.get("unjudged") else comfort_at is not None and comfort_at <= until + COMFORT_GRACE
    # samples the night should have had (a restart or an outage leaves a gap); the outdoor ones are the night's own
    expected = max(round((until.astimezone(UTC) - start.astimezone(UTC)) / SAMPLE_INTERVAL), 1)
    expected_outdoor = max(round((end.astimezone(UTC) - start.astimezone(UTC)) / SAMPLE_INTERVAL), 1)
    missing = night["missing"] + max(expected - night["samples"], 0)
    return_rise = None
    # the whole recovery must be seen: until the house was warm again, without a window cutting it
    if (
        night["return_peak"] is not None
        and comfort_at is not None
        and not night.get("return_cut")
        and night["return_count"] >= RETURN_MIN_BEFORE
        and night["return_after"] >= RETURN_MIN_AFTER
        and night["return_missing"] <= expected * MAX_MISSING_SHARE
    ):
        return_rise = round(night["return_peak"] - night["return_sum"] / night["return_count"], 1)
    reason = night["invalid"]
    if reason is None and (not night["samples"] or missing > expected * MAX_MISSING_SHARE):
        reason = "missing"
    lowest = night["lowest"]
    rate, rate_bound = _recovery_rate(night, recovery, comfort_at) if reason is None else (None, False)
    dead, after, after_bound = _heat_up_split(night, recovery, comfort_at) if reason is None else (None, None, False)
    return {
        "date": night["start"][:10],
        "start": night["start"],
        "end": night["end"],
        "plan": night["plan"],
        # the room temperature the plan's depth was predicted to follow (kept on the newest night)
        "curve": night.get("curve"),
        "depth": depth,
        "lowest": round(lowest, 2) if lowest is not None else None,
        "drop": round(night["indoor_start"] - lowest, 2) if lowest is not None else None,
        "planned_recovery": night["planned_recovery"],
        # when the plan had the house warm again (later than the end: heated up after the night, heat_after; heat_cut:
        # by the weekly plan's change), and whether a window opened in that heat-up left it unjudged
        "warm_at": night.get("warm_at"),
        "heat_after": bool(night.get("heat_after")),
        "heat_cut": bool(night.get("heat_cut")),
        "unjudged": bool(night.get("unjudged")),
        "recovery_start": night["recovery_start"],
        "comfort_at": night["comfort_at"],
        "comfort_reached": comfort_reached,
        # the setpoint the house went back to (the comfort target, if below the night's comfort)
        "setpoint_morning": round(night["setpoint_morning"], 2) if night.get("setpoint_morning") is not None else None,
        "return_rise": return_rise,
        "heat_up_rate": rate,
        "heat_up_rate_bound": rate_bound,
        # the same recovery split into the heating's dead time and the rate after it
        "dead_time": dead,
        "heat_up_rate_after": after,
        "heat_up_rate_after_bound": after_bound,
        # the night's outdoor temperature only from most of the night (its length, as for the
        # missing samples): an outdoor value lost halfway (a weather entity that stopped) is not the night's
        "outdoor": round(night["outdoor_sum"] / night["outdoor_count"], 1)
        if night["outdoor_count"] and night["outdoor_count"] >= (1 - MAX_MISSING_SHARE) * expected_outdoor
        else None,
        "valid": reason is None,
        "reason": reason,
        # rooms left out after a window or door opened in them (house_sample)
        "rooms_left_out": len(night.get("opened") or []),
        # the model check (model_check): what the plan predicted and what the night measured
        "predicted": night.get("predicted"),
        "outdoor_planned": night.get("outdoor_planned"),
        "outdoor_planned_source": night.get("outdoor_planned_source"),
        "measured": _measured(night, recovery, comfort_at),
    }


def _number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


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


def trim_nights(nights: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The nights kept: the last NIGHTS_MAX with a setback and the last few without one.

    Nights without a setback must not push out the test nights, the misses and the return
    rises learnt from setbacks. The order (by start) is kept.
    """
    setback = [night for night in nights if (night.get("depth") or 0) >= RECOVERY_STEP]
    other = [night for night in nights if (night.get("depth") or 0) < RECOVERY_STEP]
    keep = {id(night) for night in setback[-NIGHTS_MAX:] + other[-NIGHTS_WITHOUT_SETBACK_MAX:]}
    return [night for night in nights if id(night) in keep]


def _start(night: dict[str, Any]) -> datetime:
    try:
        return datetime.fromisoformat(night["start"]).astimezone(UTC)
    except (KeyError, TypeError, ValueError):
        return datetime.min.replace(tzinfo=UTC)


def _span(night: dict[str, Any]) -> tuple[datetime, datetime] | None:
    try:
        return (
            datetime.fromisoformat(night["start"]).astimezone(UTC),
            datetime.fromisoformat(night["end"]).astimezone(UTC),
        )
    except (KeyError, TypeError, ValueError):
        return None


def merge_nights(kept: list[dict[str, Any]], replayed: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Recorded nights plus the replayed ones they lack.

    A recorded night keeps its plan and comfort verdict: the replay does not know the plan a
    past night had, so its record of that night is not judged.
    """
    # by time: after a change of the night window the same night has another start (perhaps on
    # another date), and must not be counted twice
    spans = [span for night in kept if (span := _span(night)) is not None]
    # a record without its end (stored by another version) is matched by its date
    dates = {str(night.get("start"))[:10] for night in kept if _span(night) is None}

    def known(night: dict[str, Any]) -> bool:
        span = _span(night)
        if span is not None and any(span[0] < end and start < span[1] for start, end in spans):
            return True
        return str(night.get("start"))[:10] in dates

    nights = kept + [night for night in replayed if not known(night)]
    return trim_nights(sorted(nights, key=_start))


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
