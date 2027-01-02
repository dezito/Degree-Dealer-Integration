"""The night records: what a setback did, from the samples of the night to the finished record."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from statistics import median
from typing import Any

from .heat_up import DEAD_TIME_RISE, _heat_up_split, _hours_between, _recovery_rate, _time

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
# the return rise of a night needs this many return samples before and after the recovery start
RETURN_MIN_BEFORE = 6
RETURN_MIN_AFTER = 3
# the median room setpoint going up starts the recovery only when the mean went up this much
# too (in a larger house, one room changed by hand is not a recovery)
RECOVERY_MEAN_STEP = 0.25  # K
# a night with more samples than this share missing is not used
MAX_MISSING_SHARE = 0.2
NIGHTS_MAX = 120  # with a setback
NIGHTS_WITHOUT_SETBACK_MAX = 14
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
