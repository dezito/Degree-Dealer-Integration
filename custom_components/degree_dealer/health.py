"""Pure logic that finds faults and gives hints: radiators, valves, slower heating, extra heat, airing,
repeated changes by hand and why a room is not learnt from now.

Nothing here changes a thermostat. A fault is only reported from measurements that leave little else to
explain it; what cannot be judged (a sensor missing, a restart, an open window) is not judged. °C and K.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from statistics import mean, median
from typing import Any

from .model import _predict, fit_heat_loss, fit_heat_loss_sun
from .mould import saturation_pressure

VALVE_OPEN, VALVE_CLOSED = 95.0, 5.0  # %
SAMPLE_GAP = timedelta(minutes=20)  # without samples this long, what the valve did meanwhile is not known
VALVE_WAIT = timedelta(hours=2)  # a judgement each time the valve has been fully open or closed this long
RADIATOR_COLD = timedelta(hours=1)  # the valve has been closed this long: the radiator has cooled
BASELINE_AGE = timedelta(hours=3)  # the radiator was cold this recently before the valve opened
RADIATOR_CHANGE = 0.5  # K the thermostat must have moved to say the radiator did
NEAR_RISE = 2.0  # K the thermostat rises within NEAR_WAIT of the valve opening: it sits at the radiator
NEAR_WAIT = timedelta(hours=1)
SUPPLY_HOT = 8.0  # K the supply is above the radiator's start: water that can heat it
LEAK_ABOVE = 1.5  # K the thermostat reads more above the room than it usually does with the valve closed
REST_MIN, REST_KEEP = 3, 14  # closings its usual is known from
REST_MAX = 2.0  # K above the room is not learnt as its usual: it may be a leak from the start
FAULT_EPISODES = 2  # judged so this many times in a row before it is reported

HEAT_UPS_KEEP = timedelta(days=60)
SLOWER_RECENT = timedelta(days=14)
SLOWER_MIN = 6  # heat-ups in each period
SLOWER_SHARE = 0.25
SLOWER_OUTDOOR = 4.0  # K: compared with heat-ups at about the same outdoor temperature

PROGRESS_RISE = 0.3  # K
PROGRESS_WAIT = timedelta(hours=2)

EXTRA_WINDOW = timedelta(minutes=15)
EXTRA_RISE = 0.6  # K within EXTRA_WINDOW with the valve closed
EXTRA_HUMIDITY = 8.0  # %-points within EXTRA_WINDOW (a shower)
EXTRA_HOLD = timedelta(hours=1)
EXTRA_STEP = 0.1  # K
EXTRA_MAX = timedelta(hours=24)
EXTRA_AFTER = timedelta(minutes=30)  # the valve closed, or a window was open, this recently: not extra heat

MORE_WEEK = 7  # days, against the MORE_BEFORE before them
MORE_BEFORE = 83
MORE_DAYS, MORE_DAYS_BEFORE = 5, 14  # with a measurement
MORE_FRESH = timedelta(days=4)  # the newest day of a late meter
MORE_SHARE = 0.2
MORE_KWH = 3.0  # a day
MORE_SPREAD = 1.5  # times what a day usually differs from the fit
MORE_COLDER = 1.0  # K further from outdoors than any day before: not known what the house uses then

AIRING_HUMIDITY = 60.0  # %: a room this humid, or with an elevated mould risk
AIRING_DRIER = 2.0  # g/m³ the outdoor air holds less

SUGGEST_WITHIN = timedelta(days=21)
SUGGEST_DATES = 3
SUGGEST_MINUTES = 45
SUGGEST_FRESH = timedelta(days=8)  # no such change since: the plan does it now, or it is no longer wanted


def parse(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None


# -- radiators and valves ---------------------------------------------------------------------


def watch_valve(
    state: dict[str, Any],
    now: datetime,
    lowest: float | None,
    highest: float | None,
    thermostats: dict[str, float],
    room: float | None,
    cold: bool,
    supply: float | None,
    paused: bool,
    lit: bool = False,
    sources: list[str] | None = None,
) -> dict[str, Any]:
    """Follow one room's valves and return the state to keep.

    lowest: the least open valve, None without a position of every one of them ("heating" does not say how
    open). highest: the most open. thermostats: what each reads. room: from the room's own sensors, None
    without. cold: below its setpoint. paused: a window is open. lit: the sun is up, or a stove or shower
    heats the room, which a thermostat can feel. sources: the room's own sensors; others than before may read
    another temperature, so what is usual above the room is learnt again.

    A fault is a radiator that stays cold though its valve opened from closed, the supply is hot and the
    room is cold; or one that stays warm though its valve has closed. Only thermostats seen to follow their
    radiator (state["near"]) are judged: a wall thermostat on floor heating or one that reads another sensor
    says nothing. state["cold"], state["leak"]: how many times in a row, per thermostat.
    """
    counts = {
        kind: {key: count for key, count in (state.get(kind) or {}).items() if key in thermostats or not thermostats}
        for kind in ("cold", "leak")
    }
    state = {**state, **counts, "near": list(state.get("near") or []), "rest": dict(state.get("rest") or {})}
    if room is not None and sources is not None and sorted(sources) != state.get("sources"):
        state.update(sources=sorted(sources), rest={}, leak={})
        state.pop("mark", None)
    last, state["at"] = parse(state.get("at")), now.isoformat()
    if paused or highest is None or last is None or not timedelta() <= now - last <= SAMPLE_GAP:
        for key in ("opening", "full_at", "closed_at", "heated", "mark", "base"):
            state.pop(key, None)
        if paused or highest is None:
            return state
    if highest <= VALVE_CLOSED:
        state.pop("opening", None)
        state.pop("full_at", None)
        closed_at = parse(state.setdefault("closed_at", now.isoformat()))
        if closed_at is not None and now - closed_at >= RADIATOR_COLD:
            state["base"] = {"at": now.isoformat(), "temperatures": dict(thermostats)}
        _watch_closed(state, now, thermostats, room, lit)
        return state
    _watch_open(state, now, lowest, thermostats, room, cold, supply)
    return state


def _watch_open(
    state: dict[str, Any], now: datetime, lowest: float | None, thermostats: dict[str, float], room: float | None, cold: bool, supply: float | None
) -> None:
    state.pop("closed_at", None)
    state.pop("mark", None)
    state["heated"] = True  # the next closing starts with a radiator that was heated
    opening = state.get("opening")
    if opening is None:
        base = state.get("base") or {}
        at = parse(base.get("at"))
        known = base.get("temperatures") if at is not None and now - at <= BASELINE_AGE else None
        opening = state["opening"] = {"at": now.isoformat(), "base": known}
    base = opening.get("base") or {}
    opened = parse(opening["at"])
    warmed = [key for key, value in thermostats.items() if key in base and value - base[key] >= RADIATOR_CHANGE]
    for key, value in thermostats.items():
        if key in base and key not in state["near"] and value - base[key] >= NEAR_RISE and opened is not None and now - opened <= NEAR_WAIT:
            state["near"].append(key)
        # the radiator got warm, or the room does without a fault, however far the valve is open
        if key in warmed or not cold or (room is not None and value - room >= NEAR_RISE):
            state["cold"].pop(key, None)
    if lowest is None or lowest < VALVE_OPEN or not base or not cold or supply is None or supply < max(base.values()) + SUPPLY_HOT:
        state.pop("full_at", None)  # not fully open, or nothing that says the radiator should be warm
        return
    full_at = parse(state.setdefault("full_at", now.isoformat()))
    if full_at is not None and now - full_at >= VALVE_WAIT:
        state["full_at"] = now.isoformat()  # judged again after another VALVE_WAIT: the valve may never close
        for key in thermostats:
            if key in base and key in state["near"] and key not in warmed:
                state["cold"][key] = min(state["cold"].get(key, 0) + 1, FAULT_EPISODES)


def _watch_closed(state: dict[str, Any], now: datetime, thermostats: dict[str, float], room: float | None, lit: bool) -> None:
    """After the valve closed, a thermostat that stands still far above the room: warm water still passes."""
    closed_at = parse(state.get("closed_at"))
    if lit or room is None or closed_at is None or now - closed_at < VALVE_WAIT:
        state.pop("mark", None)
        return
    mark = state.get("mark")
    marked = parse(mark["at"]) if mark else None
    if mark is None or marked is None:
        state["mark"] = {"at": now.isoformat(), "above": {key: value - room for key, value in thermostats.items()}}
        return
    if now - marked < VALVE_WAIT:
        return
    state["mark"] = {"at": now.isoformat(), "above": {key: value - room for key, value in thermostats.items()}}
    for key, value in thermostats.items():
        # above the room, not the reading: the room itself cools during the night
        above, before = value - room, mark["above"].get(key)
        if before is None or key not in state["near"] or abs(above - before) > RADIATOR_CHANGE + 0.01:
            continue  # still cooling (or warmed by something else): not known yet
        rest = state["rest"].get(key) or []
        if not state.get("heated"):
            # not seen open since a gap or a window: it can only show that the fault is gone
            if rest and above < median(rest) + LEAK_ABOVE:
                state["leak"].pop(key, None)
            continue
        if len(rest) >= REST_MIN and above >= median(rest) + LEAK_ABOVE:
            state["leak"][key] = min(state["leak"].get(key, 0) + 1, FAULT_EPISODES)
            continue
        state["leak"].pop(key, None)
        if above < REST_MAX:
            state["rest"][key] = [*rest, round(above, 2)][-REST_KEEP:]


def leak_known(state: dict[str, Any], entity_id: str) -> bool:
    """Whether a valve that does not close could be found: the thermostat's usual reading is known."""
    return len((state.get("rest") or {}).get(entity_id) or []) >= REST_MIN


def valve_faults(state: dict[str, Any], kind: str) -> list[str]:
    return sorted(key for key, count in (state.get(kind) or {}).items() if count >= FAULT_EPISODES)


# -- slower heating ---------------------------------------------------------------------------


def add_heat_up(entries: list[list[Any]], now: datetime, rate: float, outdoor: float | None, how: str) -> list[list[Any]]:
    """[ISO time, K/h, outdoor °C, how it was heated up] of the last HEAT_UPS_KEEP."""
    kept = [entry for entry in entries if (at := parse(entry[0])) is not None and now - at <= HEAT_UPS_KEEP]
    return [*kept, [now.isoformat(), round(rate, 3), None if outdoor is None else round(outdoor, 1), how]]


def slower(entries: list[list[Any]], now: datetime) -> int | None:
    """How many percent slower the room heats up than before, or None: not slower, or not known.

    Only heat-ups done the same way as the last one count (in steps is slower by itself), at about the
    same outdoor temperature."""
    if not entries:
        return None
    how = entries[-1][3]
    if how == "controlled":
        return None  # from the history, which does not say how: direct and in steps may be mixed
    rows = [(at, rate, outdoor) for stamp, rate, outdoor, kind in entries if kind == how and outdoor is not None and (at := parse(stamp))]
    recent = [row for row in rows if now - row[0] <= SLOWER_RECENT]
    if len(recent) < SLOWER_MIN:
        return None
    outdoor = mean(row[2] for row in recent)
    before = [row for row in rows if now - row[0] > SLOWER_RECENT and abs(row[2] - outdoor) <= SLOWER_OUTDOOR]
    if len(before) < SLOWER_MIN:
        return None
    share = 1 - median(row[1] for row in recent) / median(row[1] for row in before)
    return round(share * 100) if share >= SLOWER_SHARE else None


# -- extra heat -------------------------------------------------------------------------------


def extra_heat(
    state: dict[str, Any],
    now: datetime,
    temperature: float | None,
    humidity: float | None,
    valve_closed: bool,
    valve_open_at: datetime | None,
    window_open: bool,
    sources: list[str],
) -> dict[str, Any]:
    """A stove, the sun or a shower heats the room: state["since"] is set while it does.

    The room is warmed quickly with the valve known to be closed, in at least two steps (one step of a
    sensor in whole degrees is no stove), or gets humid quickly. It lasts for EXTRA_HOLD after the room last
    got warmer (at most a day)."""
    samples = [row for row in state.get("samples") or [] if (at := parse(row[0])) is not None and timedelta() < now - at <= EXTRA_WINDOW]
    if sorted(sources) != state.get("sources"):
        samples = []  # other sensors move the mean without the room changing
    result = {
        "samples": [*samples, [now.isoformat(), temperature, humidity]],
        "sources": sorted(sources),
        "window_at": now.isoformat() if window_open else state.get("window_at"),
    }
    since, last, peak = parse(state.get("since")), parse(state.get("last")), state.get("peak")
    kind = state.get("kind")
    aired = parse(result["window_at"])
    if window_open:
        return result  # the window says it all
    if since is None or now - since > EXTRA_MAX:
        since = last = peak = kind = None
    if aired is None or now - aired > EXTRA_AFTER:
        warm = [row[1] for row in samples if row[1] is not None]
        humid = [row[2] for row in samples if row[2] is not None]
        idle = valve_closed and (valve_open_at is None or now - valve_open_at > EXTRA_AFTER)
        found = None
        if temperature is not None and warm and idle and temperature - min(warm) >= EXTRA_RISE:
            values = [*warm, temperature]
            steps = sum(value > max(values[:index]) for index, value in enumerate(values) if index)
            found = "heat" if steps >= 2 else None
        if found is None and humidity is not None and humid and humidity - min(humid) >= EXTRA_HUMIDITY:
            found = "shower"
        if found:
            since, last, kind = since or now, now, "heat" if "heat" in (found, kind) else found
    if since is None or last is None:
        return result
    if kind == "heat" and valve_closed and temperature is not None and (peak is None or temperature >= peak + EXTRA_STEP):
        peak, last = temperature, now  # still getting warmer, and not by the radiator
    if now - last < EXTRA_HOLD:
        result.update(since=since.isoformat(), last=last.isoformat(), kind=kind, peak=peak)
    return result


# -- more heat than the weather explains ------------------------------------------------------------


def uses_more(days: list[tuple[date, float, float | None, float]], today: date) -> int | None:
    """How many % more heat the house used in its last week with a measurement than the weeks before it say for the
    same weather and room temperature; None unless it is clearly more, on nearly every day.

    days: (day, indoor - outdoor in K, sunshine or None where it is not used, kWh), oldest first."""
    if not days or today - days[-1][0] > MORE_FRESH:
        return None
    split = days[-1][0] - timedelta(days=MORE_WEEK)
    before = [item for item in days if split - timedelta(days=MORE_BEFORE) < item[0] <= split]
    if len(before) < MORE_DAYS_BEFORE:
        return None
    if all(sun is not None for _, _, sun, _ in days):
        fit = fit_heat_loss_sun([(difference, sun, kwh) for _, difference, sun, kwh in before])  # type: ignore[misc]
    else:
        fit = fit_heat_loss([(difference, kwh) for _, difference, _, kwh in before])
    if fit is None:
        return None
    furthest = max(difference for _, difference, _, _ in before) + MORE_COLDER
    week = [(kwh, _predict(fit, difference, sun or 0.0)) for day, difference, sun, kwh in days if day > split and difference <= furthest]
    if len(week) < MORE_DAYS or (expected := sum(item[1] for item in week)) <= 0:
        return None
    more = [kwh - predicted for kwh, predicted in week]
    spread = 1.4826 * median(abs(kwh - _predict(fit, difference, sun or 0.0)) for _, difference, sun, kwh in before)
    share = sum(more) / expected
    # not by one day alone: after an outage the meter's whole use lands on the day before it
    highest = max(range(len(more)), key=more.__getitem__)
    others = sum(more) - more[highest] >= MORE_SHARE * (expected - week[highest][1])
    clear = others and share >= MORE_SHARE and mean(more) >= max(MORE_KWH, MORE_SPREAD * spread) and sum(item > 0 for item in more) >= len(more) - 1
    return round(100 * share) if clear else None


# -- airing -----------------------------------------------------------------------------------


def water(temperature: float, humidity: float) -> float:
    """The water in the air in g/m³."""
    return 2.1667 * humidity / 100 * saturation_pressure(temperature) / (temperature + 273.15)


def airing(temperature: float | None, humidity: float | None, elevated: bool, outdoor_water: float | None) -> dict[str, Any] | None:
    """Whether airing dries a humid room now; None for a room that is not humid or is not known."""
    if temperature is None or humidity is None or outdoor_water is None or not (humidity >= AIRING_HUMIDITY or elevated):
        return None
    drier = water(temperature, humidity) - outdoor_water
    return {"helps": drier >= AIRING_DRIER, "drier": round(drier, 1)}


# -- repeated changes by hand -------------------------------------------------------------------


def suggest(changes: list[list[Any]], now: datetime) -> dict[str, Any] | None:
    """The same temperature set by hand at about the same time on SUGGEST_DATES dates: the plan could do it."""
    groups: dict[tuple[bool, float], list[tuple[int, str, float]]] = {}
    fresh = (now - SUGGEST_FRESH).date().isoformat()
    for stamp, target in changes:
        at = parse(stamp)
        if at is None or not timedelta() <= now - at <= SUGGEST_WITHIN:
            continue
        local = at.astimezone(now.tzinfo)
        key = (local.weekday() >= 5, round(target * 2) / 2)
        groups.setdefault(key, []).append((local.hour * 60 + local.minute, local.date().isoformat(), target))
    best: dict[str, Any] | None = None
    for (weekend, _), rows in groups.items():
        for anchor, _, _ in rows:
            near = [row for row in rows if 0 <= row[0] - anchor <= SUGGEST_MINUTES * 2]
            count = len({day for _, day, _ in near})
            if count >= SUGGEST_DATES and max(day for _, day, _ in near) >= fresh and (best is None or count > best["count"]):
                minutes = round(median(row[0] for row in near) / 5) * 5
                best = {"weekend": weekend, "time": f"{minutes // 60 % 24:02d}:{minutes % 60:02d}", "temperature": round(median(row[2] for row in near), 1), "count": count}
    return best


# -- why nothing is learnt now --------------------------------------------------------------------


def learning_state(
    temperature: float | None,
    setpoint: float | None,
    demand: float | None,
    outdoor: float | None,
    night: bool,
    margin: float,
    window_open: bool,
    extra: bool,
    cooling: dict[str, Any] | None,
    heating: dict[str, Any] | None,
) -> str:
    """What the room's learning measures now, or what it waits for (learning.RoomLearner._update_cooling)."""
    if temperature is None:
        return "no_temperature"
    if window_open:
        return "window"
    if extra:
        return "extra_heat"
    if heating:
        return "measuring_heating"
    if cooling:
        return "warmed_up" if cooling.get("dropped") else "measuring_cooling"
    if setpoint is None:
        return "no_setpoint"
    if demand is None:
        return "no_demand"
    if outdoor is None:
        return "no_outdoor"
    if not night:
        return "night"
    return "setpoint" if temperature <= setpoint + margin else "valve"
