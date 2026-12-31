"""Pure logic of two measurements (shadow mode: nothing is controlled by them).

Comfort: how much of the time a room held the temperature it was meant to have. Every sample (every
5 minutes, live and in the history replay alike) is judged against the room's target, its setpoint as
learnt (under control the room's target, not the thermostat's setpoint with the regulation's offset):
too cold when below it by more than the setpoint margin, too warm when above it by more than
COMFORT_HIGH (a fixed margin), else ok. Not judged, so not counted: an open window (a contact or a fall
of the room), extra heat (stove, sun, shower), heating off or frost, missing data, and the warm-up after
the target was raised (until the room has reached it, or WARM_UP_MAX). The time between two samples
counts as the class of the earlier one, at most COMFORT_GAP_CAP of it, so a gap counts no more than that.

Two more measurements per day are counted the same way, for the suggestions (suggestions.py): the time a room
was too warm while its valve was closed and another room was heated (warm_idle: the heat came from the pipes or
elsewhere), and how far the room's temperature sensors were apart (spread_kh: the spread in K times the hours,
spread_h: the hours with a spread, only from samples with two or more sensors and no open window or extra heat).
Days stored before them have 0. The spread is counted for the room's configured sensors (spread_ids): when they
change, the spread counters of every stored day start again from 0.

Prediction check: every full hour the room's temperature is predicted 1, 3 and 6 hours ahead where it is
predictable: "cool" (the valve is closed and the room cools by itself: outdoor + (T - outdoor) e^(-h/tau)
with the learnt time constant) and "hold" (the target has not changed for COMFORT_SETTLE and the room is
in the band around it: the target). The naive baseline is the temperature unchanged. A prediction is
compared with the temperature at its due time and discarded when its conditions broke in between
(window, extra heat, target change, a data gap, heating for "cool") or the measurement came late.

Stored per room (RoomLearner.comfort): ISO times with an offset; hours per local day. Times are
compared in absolute time (UTC), never by the wall clock of a zone.
"""
from __future__ import annotations

import math
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any

COMFORT_HIGH = 1.0  # K above the target: too warm (fixed, shown separately)
COMFORT_GAP_CAP = timedelta(minutes=15)  # a longer gap between two samples counts this much
COOL_DOWN_MAX = timedelta(hours=24)  # after a lowering: not judged as warm until the room has come down, at most this long
WARM_UP_MAX = timedelta(hours=3)  # after a raise: not judged until the room is there, at most this long
COMFORT_SETTLE = timedelta(hours=3)  # a target unchanged this long is steady (hold predictions)
TARGET_CHANGE = 0.05  # K, smaller changes are rounding
HEATING_DEMAND = 1.0  # % valve: above it the room is heated
COOL_MIN_ABOVE = 5.0  # K above outdoor: a room this close cools too slowly to tell the model apart
COMFORT_DAYS = 60  # days kept per room
SHOWN_SPANS = (7, 30)  # days the dashboard shows
COMFORT_MIN_HOURS = 12.0  # no share is shown with fewer counted hours
HORIZONS = (1, 3, 6)  # hours ahead
PREDICTION_DAYS = 30
PREDICTION_PENDING = 24  # bounded: at most one set of predictions per hour for six hours
PREDICTION_LATE = timedelta(minutes=10)  # a measurement this late after its due time is not used
PREDICTION_MIN = 5  # fewer checked predictions show no error
KINDS = ("cool", "hold")
CLASSES = ("ok", "cold", "warm")
WHEN_KEYS = ("at", "target_at", "rise_at", "fall_at", "broken_at", "heated_at", "next")
COMFORT_KEYS = ("ok", "cold", "warm")
# hours too warm with the valve closed, K·h and hours of the spread of the room's sensors (0 when not stored)
EXTRA_KEYS = ("warm_idle", "spread_kh", "spread_h")
# the checks of a day: [count, |model - measured|, model - measured, |baseline - measured|, baseline - measured]
CHECK_SUMS = 5


def _time(value: Any) -> datetime | None:
    """An ISO time with an offset, in UTC (naive or damaged: None, never a guess)."""
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment.astimezone(UTC) if moment.tzinfo is not None else None


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _day_records(items: Any, limit: int, valid: Any) -> list[dict[str, Any]]:
    """Day records by date, the damaged ones dropped; the newest `limit` days."""
    days: dict[str, dict[str, Any]] = {}
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict) and isinstance(item.get("date"), str) and valid(item):
            days[item["date"]] = item
    return [days[key] for key in sorted(days)][-limit:]


def _valid_hours(item: dict[str, Any]) -> bool:
    """The day's ok/cold/warm hours are usable; the extra keys are not needed (an older day has none)."""
    values = [_number(item.get(key)) for key in COMFORT_KEYS]
    return all(value is not None and value >= 0 for value in values)


def _with_extras(item: dict[str, Any]) -> dict[str, Any]:
    """A day with every extra key: a missing or damaged one is 0 (counts nothing), the day itself is kept."""
    day = dict(item)
    for key in EXTRA_KEYS:
        value = _number(item.get(key))
        day[key] = value if value is not None and value >= 0 else 0.0
    return day


def _valid_checks(item: dict[str, Any]) -> bool:
    checks = item.get("k")
    if not isinstance(checks, dict) or _number(item.get("discarded")) is None:
        return False
    return all(
        isinstance(value, list) and len(value) == CHECK_SUMS and all(_number(part) is not None for part in value)
        for value in checks.values()
    )


def new_store() -> dict[str, Any]:
    return {
        "at": None,
        "cls": None,
        "target": None,
        "target_at": None,
        "rise_at": None,
        "fall_at": None,
        "broken_at": None,
        "heated_at": None,
        "next": None,
        # the last sample: too warm with the valve closed, and the spread of the room's sensors (None: not counted)
        "idle": False,
        "spread": None,
        # the room's temperature sensors (sorted) the spread counters were made with; None: not known
        "spread_ids": None,
        "pending": [],
        "days": [],
        "checks": [],
    }


def load(data: Any) -> dict[str, Any]:
    """What to_dict stored, read back tolerantly: anything damaged is dropped, never read as a favourable value."""
    store = new_store()
    if not isinstance(data, dict):
        return store
    for key in WHEN_KEYS:
        store[key] = data[key] if _time(data.get(key)) is not None else None
    store["cls"] = data.get("cls") if data.get("cls") in CLASSES else None
    store["target"] = _number(data.get("target"))
    store["idle"] = data.get("idle") is True
    spread = _number(data.get("spread"))
    store["spread"] = spread if spread is not None and spread >= 0 else None
    ids = data.get("spread_ids")
    store["spread_ids"] = sorted(ids) if isinstance(ids, list) and all(isinstance(item, str) for item in ids) else None
    pending = []
    for entry in data.get("pending") if isinstance(data.get("pending"), list) else []:
        if (
            isinstance(entry, list)
            and len(entry) == 5
            and _time(entry[0]) is not None
            and entry[1] in HORIZONS
            and entry[2] in KINDS
            and _number(entry[3]) is not None
            and _number(entry[4]) is not None
        ):
            pending.append(entry)
    store["pending"] = pending[-PREDICTION_PENDING:]
    store["days"] = [_with_extras(day) for day in _day_records(data.get("days"), COMFORT_DAYS, _valid_hours)]
    store["checks"] = _day_records(data.get("checks"), PREDICTION_DAYS, _valid_checks)
    return store


def merge(replay: Any, live: Any) -> dict[str, Any]:
    """The store the history replay made, with the live days it does not have, and the live state when it is later."""
    replayed, lived = load(replay), load(live)
    merged = replayed
    for key, limit in (("days", COMFORT_DAYS), ("checks", PREDICTION_DAYS)):
        by_date = {day["date"]: day for day in lived[key]}
        by_date.update({day["date"]: day for day in replayed[key]})  # the replay's own days win
        merged[key] = [by_date[item] for item in sorted(by_date)][-limit:]
    live_at, replay_at = _time(lived["at"]), _time(replayed["at"])
    if live_at is not None and (replay_at is None or live_at > replay_at):
        for key in (*WHEN_KEYS, "cls", "target", "idle", "spread", "spread_ids", "pending"):
            merged[key] = lived[key]
    return merged


def _record(moment: datetime, items: list[dict[str, Any]], comfort: bool) -> dict[str, Any]:
    """The record of the local day of moment (made with zeros when new)."""
    key = moment.date().isoformat()
    for day in items:
        if day["date"] == key:
            return day
    day = {"date": key, **dict.fromkeys((*COMFORT_KEYS, *EXTRA_KEYS), 0.0)} if comfort else {"date": key, "k": {}, "discarded": 0}
    items.append(day)
    items.sort(key=lambda item: item["date"])
    return day


def _next_hour(moment: datetime) -> str:
    # in UTC: a local time with a zone steps wrongly over a change of the clock
    return (moment.astimezone(UTC).replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)).isoformat()


def _resolve(store: dict[str, Any], now: datetime, temperature: float | None) -> None:
    """Check the predictions that are due: the measured temperature against both predictions, or discard."""
    keep = []
    for entry in store["pending"]:
        start = _time(entry[0])
        due = start + timedelta(hours=entry[1]) if start is not None else None
        if due is None or now < due:
            if due is not None:
                keep.append(entry)
            continue
        broken = (_time(store["broken_at"]) or start) > start or (
            entry[2] == "cool" and (_time(store["heated_at"]) or start) > start
        )
        # a check belongs to the local day it was made on (its own offset)
        made = _time_local(entry[0])
        if broken or temperature is None or now - due > PREDICTION_LATE:
            _record(made, store["checks"], comfort=False)["discarded"] += 1
            continue
        _, hours, kind, predicted, baseline = entry
        day = _record(made, store["checks"], comfort=False)
        key = f"{kind}{hours}"
        sums = day["k"].get(key, [0.0] * CHECK_SUMS)
        model_error, base_error = predicted - temperature, baseline - temperature
        day["k"][key] = [
            sums[0] + 1,
            sums[1] + abs(model_error),
            sums[2] + model_error,
            sums[3] + abs(base_error),
            sums[4] + base_error,
        ]
    store["pending"] = keep[-PREDICTION_PENDING:]


def _predict(
    store: dict[str, Any],
    now: datetime,
    temperature: float,
    target: float,
    margin: float,
    outdoor: float | None,
    demand: float | None,
    tau: float | None,
    heating_off: bool,
) -> None:
    """Predict where the room is predictable (see the module's docstring); track calls it once an hour."""
    predictions: list[tuple[str, float]] = []
    if outdoor is not None and tau is not None and tau > 0 and demand is not None and demand <= HEATING_DEMAND:
        if temperature - outdoor >= COOL_MIN_ABOVE:
            predictions.append(("cool", outdoor))
    steady = _time(store["target_at"])
    # held at the target means the heating is working on it now: a room cooling through the band is not held
    # and not at frost or the summer stop (the target is then the frost setpoint, not a held temperature)
    heated = demand is not None and demand > HEATING_DEMAND and not heating_off
    if heated and steady is not None and now.astimezone(UTC) - steady >= COMFORT_SETTLE and target - margin <= temperature <= target + COMFORT_HIGH:
        predictions.append(("hold", target))
    for kind, value in predictions:
        for hours in HORIZONS:
            if kind == "hold":
                predicted = value
            else:
                predicted = value + (temperature - value) * math.exp(-hours / tau)  # type: ignore[operator]
            store["pending"].append([now.isoformat(), hours, kind, round(predicted, 3), round(temperature, 3)])
    store["pending"] = store["pending"][-PREDICTION_PENDING:]


def track(
    store: dict[str, Any],
    now: datetime,
    temperature: float | None,
    target: float | None,
    margin: float,
    *,
    window: bool,
    extra: bool,
    heating_off: bool,
    outdoor: float | None,
    demand: float | None,
    tau: float | None,
    spread: float | None = None,
    spread_ids: list[str] | None = None,
    heated_elsewhere: bool = False,
) -> None:
    """Judge one sample of a room and update its store (in place).

    window / extra / heating_off: as the learning sees them now. outdoor, demand (valve, %) and tau (the
    learnt time constant, h; None until learnt) feed the predictions. margin: the setpoint margin option.
    spread: the highest minus the lowest of the room's temperature sensors now (K), None with fewer than two;
    spread_ids: the room's configured temperature sensors (None: leave the counters as they are). heated_elsewhere:
    another room's valve is open more than HEATING_DEMAND now (the house is heated).
    """
    if spread_ids is not None and store.get("spread_ids") != sorted(spread_ids):
        # other sensors: what the old ones disagreed by says nothing of the new ones
        for day in store["days"]:
            day["spread_kh"] = day["spread_h"] = 0.0
        store["spread"], store["spread_ids"] = None, sorted(spread_ids)
    previous, previous_cls = _time(store["at"]), store["cls"]
    now_utc = now.astimezone(UTC)
    gap = now_utc - previous if previous is not None else None
    gapped = gap is None or gap > COMFORT_GAP_CAP or gap < timedelta(0)
    if gap is not None and gap > timedelta(0) and (previous_cls or store["spread"] is not None):
        counted = min(gap, COMFORT_GAP_CAP).total_seconds() / 3600
        record = _record(_time_local(store["at"]), store["days"], comfort=True)
        if previous_cls:
            record[previous_cls] += counted
            if previous_cls == "warm" and store["idle"]:
                record["warm_idle"] = record.get("warm_idle", 0.0) + counted
        if store["spread"] is not None:
            record["spread_kh"] = record.get("spread_kh", 0.0) + store["spread"] * counted
            record["spread_h"] = record.get("spread_h", 0.0) + counted
    missing = temperature is None or target is None
    # a change of the target breaks the predictions; a raise starts a warm-up
    changed = False
    if target is not None and (store["target"] is None or abs(target - store["target"]) > TARGET_CHANGE):
        changed = store["target"] is not None
        if store["target"] is not None and target > store["target"]:
            store["rise_at"] = now.isoformat()  # one still cooling down from before goes on doing so (fall_at)
        elif store["target"] is not None:
            store["fall_at"] = now.isoformat()
        store["target"], store["target_at"] = target, now.isoformat()
    rise = _time(store["rise_at"])
    if rise is not None and (
        now_utc < rise or now_utc - rise >= WARM_UP_MAX or (not missing and temperature >= target - margin)  # type: ignore[operator]
    ):
        store["rise_at"] = None
    warming = store["rise_at"] is not None
    fall = _time(store["fall_at"])
    if fall is not None and (
        now_utc < fall or now_utc - fall >= COOL_DOWN_MAX or (not missing and temperature <= target + COMFORT_HIGH)  # type: ignore[operator]
    ):
        store["fall_at"] = None
    if missing or window or extra or heating_off or warming or store["fall_at"] is not None:
        cls = None
    elif temperature < target - margin:  # type: ignore[operator]
        cls = "cold"
    elif temperature > target + COMFORT_HIGH:  # type: ignore[operator]
        cls = "warm"
    else:
        cls = "ok"
    store["cls"], store["at"] = cls, now.isoformat()
    # too warm while the valve is closed and another room is heated: the heat comes from elsewhere (the pipes, the plant);
    # in mild weather with every valve closed a warm room says nothing of that
    store["idle"] = cls == "warm" and demand is not None and demand <= HEATING_DEMAND and heated_elsewhere
    # an open window or extra heat near one sensor parts them for a while: not a wrong sensor
    usable = spread is not None and math.isfinite(spread) and spread >= 0 and not (window or extra)
    store["spread"] = float(spread) if usable else None  # type: ignore[arg-type]
    if gapped or changed or missing or window or extra:
        store["broken_at"] = now.isoformat()
    if demand is not None and demand > HEATING_DEMAND:
        store["heated_at"] = now.isoformat()
    _resolve(store, now_utc, temperature)
    clean = not (gapped or changed or missing or window or extra or warming)
    next_at = _time(store["next"])
    if next_at is None or now_utc >= next_at:
        # the hour is tried once: when nothing was predictable in it, the next one is tried
        store["next"] = _next_hour(now)
        if clean:
            _predict(store, now, temperature, target, margin, outdoor, demand, tau, heating_off)  # type: ignore[arg-type]


def _time_local(value: Any) -> datetime:
    """A stored time as it was written, with its own offset: its local day is the record's day."""
    return datetime.fromisoformat(value)


def _day_sums(store_days: Iterable[dict[str, Any]], since: str) -> dict[str, float]:
    totals = {key: 0.0 for key in COMFORT_KEYS}
    for day in store_days:
        if day["date"] >= since:
            for key in COMFORT_KEYS:
                totals[key] += day[key]
    return totals


def _since(today: Any, span: int) -> str:
    return (today - timedelta(days=span - 1)).isoformat()


def comfort_share(day_lists: Iterable[list[dict[str, Any]]], today: Any, span: int) -> dict[str, Any]:
    """Shares of the counted time over the last span days (today included), summed over the rooms.

    Each share is None until COMFORT_MIN_HOURS are counted: a short time says nothing about comfort.
    """
    since = _since(today, span)
    totals = {key: 0.0 for key in COMFORT_KEYS}
    for days in day_lists:
        for key, value in _day_sums(days, since).items():
            totals[key] += value
    counted = sum(totals.values())
    shown = counted >= COMFORT_MIN_HOURS
    result: dict[str, Any] = {"hours": round(counted, 1)}
    for key in COMFORT_KEYS:
        result[key] = round(100 * totals[key] / counted, 1) if shown else None
    return result


def room_signals(days: Iterable[dict[str, Any]], today: Any, span: int) -> dict[str, float]:
    """A room's sums over the last span days (today included): its counted hours, the hours too warm with the
    valve closed, and the hours and K·h of its sensors' spread (suggestions.py). Missing keys count 0."""
    since = _since(today, span)
    totals = dict.fromkeys(("hours", *EXTRA_KEYS), 0.0)
    for day in days:
        if day["date"] < since:
            continue
        totals["hours"] += sum(_number(day.get(key)) or 0.0 for key in COMFORT_KEYS)
        for key in EXTRA_KEYS:
            totals[key] += _number(day.get(key)) or 0.0
    return totals


def prediction_check(day_lists: Iterable[list[dict[str, Any]]], today: Any, span: int) -> dict[str, Any]:
    """Per kind and hour: how many predictions were checked over the span, and the mean absolute error and
    the mean bias (predicted - measured, K) of the model and of the naive baseline. None under PREDICTION_MIN."""
    since = _since(today, span)
    sums: dict[str, list[float]] = {}
    discarded = 0
    for days in day_lists:
        for day in days:
            if day["date"] < since:
                continue
            discarded += int(day["discarded"])
            for key, part in day["k"].items():
                total = sums.setdefault(key, [0.0] * CHECK_SUMS)
                for index, value in enumerate(part):
                    total[index] += value
    result: dict[str, Any] = {"discarded": discarded}
    for kind in KINDS:
        for hours in HORIZONS:
            count, *errors = sums.get(f"{kind}{hours}", [0.0] * CHECK_SUMS)
            shown = count >= PREDICTION_MIN
            result[f"{kind}{hours}"] = {
                "n": int(count),
                "model_mae": round(errors[0] / count, 2) if shown else None,
                "baseline_mae": round(errors[2] / count, 2) if shown else None,
                "model_bias": round(errors[1] / count, 2) if shown else None,
                "baseline_bias": round(errors[3] / count, 2) if shown else None,
            }
    return result


def summary(rooms: list[tuple[str, str, dict[str, Any]]], now: datetime) -> dict[str, Any]:
    """What the sensor publishes: the house's shares and checks, and each room's shares (rooms: area, name, store)."""
    today = now.date()
    stores = [store for _, _, store in rooms]
    house: dict[str, Any] = {}
    for span in SHOWN_SPANS:
        house[str(span)] = comfort_share([store["days"] for store in stores], today, span)
    per_room = []
    for area_id, name, store in rooms:
        row: dict[str, Any] = {"area_id": area_id, "name": name}
        for span in SHOWN_SPANS:
            share = comfort_share([store["days"]], today, span)
            row.update({f"{key}_{span}": value for key, value in share.items()})
        per_room.append(row)
    checks = {str(span): prediction_check([store["checks"] for store in stores], today, span) for span in SHOWN_SPANS}
    return {"house": house, "rooms": per_room, "predictions": checks}
