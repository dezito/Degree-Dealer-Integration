"""Learn from Home Assistant's recorder, as far back as it has data.

1. Long-term statistics (kept forever) give daily means of the room temperature sensors and
   the outdoor sensor and the daily meter reading, for the days before the recorded states.
   They feed the heat loss fit. Climate attributes and sensors without a state class have
   no statistics.
2. Recorded states (the recorder's keep_days) are replayed in 5 minute steps through the
   same snapshot/learn code as the live updates, so the time constant, heat-up rate,
   comfort temperature and the recent days are learnt exactly as they would have been live.
3. The night setback the thermostats had in those states, with the hourly statistics of the room
   temperature sensors, gives what the days before them saved (earlier.py).
"""
from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from functools import partial
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.components.recorder import get_instance, history
from homeassistant.components.recorder.statistics import get_metadata, statistics_during_period
from homeassistant.core import HomeAssistant, State
from homeassistant.util import dt as dt_util

from .const import (
    CONF_HEAT_ENERGY,
    CONF_OUTDOOR,
    CONF_RETURN,
    CONF_ROOMS,
    CONF_SUPPLY,
    CONF_SUN,
    CONF_WEATHER,
    ROOM_AREA,
    ROOM_CLIMATES,
    ROOM_ENTITY_KEYS,
    ROOM_HEATER,
    ROOM_TEMPERATURES,
)
from .earlier import OwnSetpoints, earlier_lowering, usual_levels, usual_setbacks
from .learning import MAX_DAYS, HouseLearner
from .meters import day_energy_kwh
from .nights import merge_nights
from .openings import OpeningMemory
from .savings import TYPICAL_TIME_CONSTANT

if TYPE_CHECKING:
    from .coordinator import DegreeDealerCoordinator

_LOGGER = logging.getLogger(__name__)

STEP = timedelta(minutes=5)
CHUNK = timedelta(days=1)
FULL_DAY = 288  # samples of a day from the statistics count as a full day
STATISTICS_START = datetime(2000, 1, 1, tzinfo=dt_util.UTC)
UNITS = {"energy": "kWh", "temperature": "°C"}


class HistoryReader:
    """The state of each entity at a moment, from recorded state changes (moving forward only)."""

    def __init__(self, states: dict[str, list[State]]) -> None:
        self._states = {entity_id: sorted(items, key=lambda state: state.last_updated) for entity_id, items in states.items()}
        self._index = dict.fromkeys(self._states, -1)

    def advance(self, moment: datetime) -> None:
        for entity_id, items in self._states.items():
            index = self._index[entity_id]
            while index + 1 < len(items) and items[index + 1].last_updated <= moment:
                index += 1
            self._index[entity_id] = index

    def get(self, entity_id: str) -> State | None:
        index = self._index.get(entity_id, -1)
        return self._states[entity_id][index] if index >= 0 else None

    def latest(self) -> dict[str, State]:
        """The last recorded state of each entity."""
        return {entity_id: items[-1] for entity_id, items in self._states.items() if items}


def carry_over(states: dict[str, list[State]], previous: dict[str, State], start: datetime) -> dict[str, list[State]]:
    """The recorded states of a chunk, its start states with their real times where nothing changed.

    The recorder gives the state an entity had at the start of a period the period's start as its
    last_updated and last_changed. Each chunk of the replay starts at midnight, so a weather entity
    that stopped was fresh again for WEATHER_STALE after each midnight, a window open since the
    evening opened at midnight and a motion sensor off since then saw motion. A start state equal to the last state of
    the chunk before (state and attributes) is that state: it keeps its times. Only the start of the
    replay itself has no chunk before."""
    carried: dict[str, list[State]] = {}
    for entity_id, items in states.items():
        before = previous.get(entity_id)
        if (
            items
            and before is not None
            and items[0].last_updated == start
            and before.last_updated < start
            and items[0].state == before.state
            and items[0].attributes == before.attributes
        ):
            items = [before, *items[1:]]
        carried[entity_id] = items
    return carried


def daily_records_from_statistics(
    statistics: dict[str, list[dict[str, Any]]],
    temperature_ids: list[str],
    outdoor_id: str | None,
    meter_id: str | None,
    meter_factor: float = 1.0,
) -> list[dict[str, Any]]:
    """Daily records in the same format as HouseLearner.days."""

    def by_day(statistic_id: str | None) -> dict[date, dict[str, Any]]:
        rows = statistics.get(statistic_id or "", [])
        return {dt_util.as_local(dt_util.utc_from_timestamp(row["start"])).date(): row for row in rows}

    rooms = [by_day(statistic_id) for statistic_id in temperature_ids]
    outdoor = by_day(outdoor_id)
    meter = by_day(meter_id)
    records = []
    for day in sorted(set(outdoor) | set(meter)):
        indoor_values = [room[day]["mean"] for room in rooms if day in room and room[day].get("mean") is not None]
        indoor = sum(indoor_values) / len(indoor_values) if indoor_values else None
        outdoor_mean = outdoor[day].get("mean") if day in outdoor else None
        meter_kwh = meter[day].get("state") if day in meter else None
        full = indoor is not None and outdoor_mean is not None
        records.append(
            {
                "date": day.isoformat(),
                "meter_kwh": None if meter_kwh is None else meter_kwh * meter_factor,
                "samples": FULL_DAY if full else 0,
                "indoor": None if indoor is None else round(indoor, 3),
                "outdoor": None if outdoor_mean is None else round(outdoor_mean, 3),
                "source": "statistics",
            }
        )
    return records


def energy_days_from_statistics(rows: list[dict[str, Any]]) -> dict[str, float]:
    """{ISO date: kWh} from daily rows with a change (the local day the bucket starts)."""
    days: dict[str, float] = {}
    for row in rows:
        change = row.get("change")
        # 0 kWh is a day without data, not a day without heat
        if change is None or change <= 0:
            continue
        days[dt_util.as_local(dt_util.utc_from_timestamp(row["start"])).date().isoformat()] = float(change)
    return days


async def async_energy_days(hass: HomeAssistant, statistic_id: str, start: datetime) -> dict[str, float] | None:
    """Heat used per day from a statistic with a sum (e.g. Dansk Fjernvarme's daily energy).

    None when the recorder has no such statistic.
    """
    instance = get_instance(hass)
    metadata = await instance.async_add_executor_job(partial(get_metadata, hass, statistic_ids={statistic_id}))
    if statistic_id not in metadata:
        return None
    statistics = await instance.async_add_executor_job(
        statistics_during_period, hass, start, None, {statistic_id}, "day", UNITS, {"change"}
    )
    return energy_days_from_statistics(statistics.get(statistic_id, []))


def _entity_ids(options: dict[str, Any]) -> list[str]:
    ids = [options.get(key) for key in (CONF_SUPPLY, CONF_RETURN, CONF_OUTDOOR, CONF_WEATHER, CONF_SUN, CONF_HEAT_ENERGY)]
    for room in options.get(CONF_ROOMS, []):
        for key in ROOM_ENTITY_KEYS:
            ids.extend(room.get(key) or [])
        ids.append(room.get(ROOM_HEATER))
    return sorted({entity_id for entity_id in ids if entity_id})


def drop_statistics_readings(learner: HouseLearner) -> None:
    """Forget the meter values read from the long-term statistics of a per-day meter."""
    for record in learner.days:
        if record.get("source") == "statistics":
            record["meter_kwh"] = None


def replay_moments(start: datetime, end: datetime) -> Iterator[datetime]:
    """The 5 minute samples from start up to end, in real time, as local time with the right fold.

    Adding STEP to a local time walks the wall clock instead: the repeated hour of the autumn change was then sampled once
    (a 25 hour day gave 288 samples, not 300) and the skipped hour of the spring change twice (a 23 hour day gave 288 samples,
    276 of them distinct). Stepping in UTC gives each real five minutes once."""
    if start.tzinfo is None or end.tzinfo is None:
        raise ValueError("replay_moments needs aware datetimes: a naive time is not a real moment")
    moment = start.astimezone(dt_util.UTC)
    last = end.astimezone(dt_util.UTC)
    while moment < last:
        yield dt_util.as_local(moment)
        moment += STEP


async def _async_earlier_lowering(hass: HomeAssistant, learner: HouseLearner, options: dict[str, Any], end: datetime) -> None:
    """What the thermostats' own night setback saved on the days of the statistics, into their records."""
    outdoor_id = options.get(CONF_OUTDOOR)
    sensors = {
        room[ROOM_AREA]: room.get(ROOM_TEMPERATURES) or []
        for room in options.get(CONF_ROOMS, [])
        if room.get(ROOM_TEMPERATURES) or room.get(ROOM_CLIMATES)
    }
    # nobody knows when an extra heat source ran then, and what its room saved may not be the meter's heat
    heated = {room[ROOM_AREA] for room in options.get(CONF_ROOMS, []) if room.get(ROOM_HEATER)}
    setbacks = {area: usual for area, usual in learner.own_setbacks.items() if usual and sensors.get(area) and area not in heated}
    days = [record for record in learner.days if record.get("source") == "statistics" and record.get("samples")]
    if not outdoor_id or not days or not setbacks:
        return
    # from the noon before: the first day has the end of a night too
    start = dt_util.start_of_local_day(date.fromisoformat(days[0]["date"])) - timedelta(hours=12)
    ids = {outdoor_id, *(entity_id for items in sensors.values() for entity_id in items)}
    rows = await get_instance(hass).async_add_executor_job(statistics_during_period, hass, start, end, ids, "hour", UNITS, {"mean"})

    def estimate() -> dict[str, dict[str, float]]:
        hours = {
            entity_id: {dt_util.utc_from_timestamp(row["start"]): row["mean"] for row in items if row.get("mean") is not None}
            for entity_id, items in rows.items()
        }
        rooms: dict[str, dict[datetime, float]] = {}
        for area, items in sensors.items():
            known = [hours[entity_id] for entity_id in items if hours.get(entity_id)]
            # a room with several sensors: only the hours all of them have, or one that stopped would move the mean
            shared = set(known[0]).intersection(*known[1:]) if known else set()
            rooms[area] = {hour: sum(item[hour] for item in known) / len(known) for hour in shared}
        house = learner.time_constant() or TYPICAL_TIME_CONSTANT
        constants = {area: learner.room(area).time_constant or house for area in sensors}
        return earlier_lowering(rooms, hours.get(outdoor_id, {}), setbacks, constants, dt_util.get_default_time_zone())

    estimated = await hass.async_add_executor_job(estimate)
    for record in days:
        if "lowered" not in record and record["date"] in estimated:
            record.update(estimated[record["date"]], estimated=True)


async def async_learn_from_history(hass: HomeAssistant, coordinator: DegreeDealerCoordinator) -> HouseLearner:
    """A new learner built from everything the recorder has."""
    learner = HouseLearner()
    started = dt_util.now()
    learner.last_tariff = coordinator.learner.last_tariff
    learner.meter_factor, learner.meter_entity = coordinator.learner.meter_factor, coordinator.learner.meter_entity
    # the switch and the depth the automation is applying tonight are not learnt: they are kept
    learner.exploring = coordinator.learner.exploring
    learner.night_plan = coordinator.learner.night_plan
    # the nights recorded live are kept (with their plan and comfort verdict)
    kept_nights = list(coordinator.learner.nights)
    learner.nights = kept_nights
    if "recorder" not in hass.config.components:
        learner.history = {"status": "no_recorder", "learnt_at": started.isoformat()}
        return learner
    instance = get_instance(hass)
    if not await instance.async_db_ready:
        learner.history = {"status": "no_recorder", "learnt_at": started.isoformat()}
        return learner
    options = coordinator.options
    states_start = dt_util.start_of_local_day(started - timedelta(days=instance.keep_days))
    # the replay records the nights again; the recorded ones are merged back at the end
    learner.nights = []

    # a meter that gives the heat of each day has no readings to diff: its state statistics are
    # left out. Its days come from its daily energy statistic, else from what the live learner
    # kept plus the current state
    meter_id = options.get(CONF_HEAT_ENERGY)
    if meter_id and coordinator.meter_is_per_day():
        learner.meter_per_day = meter_id
        statistic = coordinator.energy_statistic
        days = await async_energy_days(hass, statistic, STATISTICS_START) if statistic else None
        # the replay must not overwrite these days with the sensor's (its date can be another day's)
        coordinator.statistic_available = days is not None
        if days is None:
            learner.add_meter_days(dict(coordinator.learner.meter_days))
            learner.add_meter_days(day_energy_kwh(hass.states.get(meter_id), coordinator.per_unit))
        else:
            learner.add_meter_days({day: value * learner.meter_factor for day, value in days.items()})
        meter_id = None

    # 1. statistics for the days before the recorded states
    temperature_ids = sorted({entity_id for room in options.get(CONF_ROOMS, []) for entity_id in room.get(ROOM_TEMPERATURES) or []})
    statistic_ids = {*temperature_ids, *(entity_id for entity_id in (options.get(CONF_OUTDOOR), meter_id) if entity_id)}
    statistics_days = 0
    if statistic_ids:
        statistics = await instance.async_add_executor_job(
            statistics_during_period, hass, STATISTICS_START, states_start, statistic_ids, "day", UNITS, {"mean", "state"}
        )
        records = daily_records_from_statistics(statistics, temperature_ids, options.get(CONF_OUTDOOR), meter_id, learner.meter_factor)
        learner.days = records[-MAX_DAYS:]
        statistics_days = sum(1 for record in learner.days if record["samples"])

    # 2. replay the recorded states
    # the rooms' own climate entities hold the targets of the time Degree Dealer was in control
    entity_ids = sorted({*_entity_ids(options), *coordinator.room_climates().values()})
    state_days = 0
    first_day: date | None = date.fromisoformat(learner.days[0]["date"]) if learner.days else None
    moment = states_start
    previous: dict[str, State] = {}
    # the contacts' memory runs through the whole replay, as it did live (openings.py), not the learner's
    openings = OpeningMemory()
    own = OwnSetpoints()
    while moment < started and entity_ids:
        chunk_end = min(moment + CHUNK, started)
        states = await instance.async_add_executor_job(
            partial(
                history.get_significant_states,
                hass,
                moment,
                chunk_end,
                entity_ids,
                include_start_time_state=True,
                significant_changes_only=False,
            )
        )
        if any(states.values()):
            reader = HistoryReader(carry_over(states, previous, moment))  # type: ignore[arg-type]
            for step in replay_moments(moment, chunk_end):
                reader.advance(step)
                snapshot = coordinator.snapshot(reader.get, step, openings=openings)
                coordinator.learn(learner, step, snapshot)
                for room, reading in snapshot.rooms:
                    own.add(step, room[ROOM_AREA], reading.setpoint, reading.controlled)
            previous = reader.latest()
            state_days += 1
            first_day = first_day or moment.date()
        moment = chunk_end
        await asyncio.sleep(0)  # let Home Assistant work between the days

    # 3. the days before the recorded states: a room that was not seen without Degree Dealer keeps what was known of it
    learner.own_setbacks = {**coordinator.learner.own_setbacks, **usual_setbacks(own, started)}
    learner.own_levels = {**coordinator.learner.own_levels, **usual_levels(own, started)}
    await _async_earlier_lowering(hass, learner, options, states_start)

    if learner.meter_per_day:
        # found to be per-day only during the replay: its statistics were amounts, not readings
        drop_statistics_readings(learner)
    # a recorded night keeps its plan and comfort verdict (the replay does not know a past plan)
    learner.nights = merge_nights(kept_nights, learner.nights)

    learner.history = {
        "status": "done",
        "learnt_at": dt_util.now().isoformat(),
        "first_day": first_day.isoformat() if first_day else None,
        "statistics_days": statistics_days,
        "state_days": state_days,
    }
    _LOGGER.info(
        "Learnt from the history: %s days of statistics and %s days of recorded states (from %s)",
        statistics_days,
        state_days,
        first_day,
    )
    return learner
