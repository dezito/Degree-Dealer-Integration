"""What is learnt about the house: the daily means and meter readings, the nights, the comfort temperature and its rooms."""
from __future__ import annotations

from dataclasses import dataclass, field
import math
from datetime import date, datetime, timedelta
from statistics import median
from typing import Any

from .. import comfort
from ..nights import (
    NIGHT_START_GRACE,
    PLAN_LEAD,
    RoomSample,
    finish_night,
    house_sample,
    new_night,
    observe_night,
    start_rooms,
    trim_nights,
)
from ..openings import OpeningMemory
from .room import COMFORT_STEADY, SETPOINT_CHANGE, RoomLearner, _blend, _time

COMFORT_SMOOTHING = 0.05

NIGHT_PLAN_KEYS = ("start", "end", "depth", "mode", "recovery_start", "decided_at")


def _night_plan(value: Any) -> dict[str, Any] | None:
    """A stored night plan, if it has what the sensor reads."""
    if not isinstance(value, dict) or any(key not in value for key in NIGHT_PLAN_KEYS):
        return None
    return value if isinstance(value["depth"], (int, float)) else None


HEATER_SHARE_MAX = 0.01  # of the day with an extra heat source on (a quarter of an hour): the day's heat is not known
MAX_DAYS = 1100  # about three years: the history goes as far back as the recorder has data
MIN_DAY_SAMPLES = 200  # a day needs this many samples: 276 to 300 at one per 5 minutes (23 to 25 hours of a clock change)
# and its outdoor mean this share of them: the mean of part of a day (a weather entity that stopped
# in the afternoon) has no evening in it
OUTDOOR_SHARE_MIN = 0.8
# without an outdoor temperature now the last one of at most this long ago counts for the fall
# (HouseLearner.drop_outdoor): the outdoor temperature changes a few K in an hour, a gap of a
# sensor or a weather entity must not stop the detection
DROP_OUTDOOR_KEEP = timedelta(hours=1)
# the changes of Home Assistant's temperature unit kept (HouseLearner.unit_at): far more than a
# recorder keeps in its days
UNIT_CHANGES_MAX = 10
# while the house is not heated the rooms' usual levels do not age (HouseLearner.hold_levels), so
# a holiday or a summer longer than OFFSET_DAYS does not leave a room without one; a gap between
# two such samples longer than this (Home Assistant stopped) is not known to be unheated
LEVEL_HOLD_GAP = timedelta(hours=1)

# warmer days are left out of the heat loss fit: sun and people heat the house, so the
# energy no longer follows the indoor-outdoor difference
HEATING_LIMIT = 12.0  # °C daily mean outdoor temperature
# the day's sun (for the heat loss fit with the sun): its sum, the clear-sky sun of the samples
# that had a value and of the whole day, and the share of the day's clear-sky sun that may lack
# a value (filled in from the rest of the day)
SUN_KEYS = ("sun", "_clear_have", "_clear_day")
SUN_MISSING_MAX = 0.1
SAMPLES_PER_DAY = 288  # 5 minute samples in 24 hours


def day_setpoint(values: list[float | None]) -> float | None:
    """The mean of the rooms' day setpoints (RoomLearner.day_value)."""
    known = [value for value in values if value is not None]
    return sum(known) / len(known) if known else None


def whole_day(record: dict[str, Any]) -> bool:
    """The day's indoor and outdoor means are of the whole day, not of a part of it."""
    if record.get("samples", 0) < MIN_DAY_SAMPLES or record.get("indoor") is None or record.get("outdoor") is None:
        return False
    # the statistics' days and days stored by an earlier version have no count
    outdoor_samples = record.get("outdoor_samples")
    return outdoor_samples is None or outdoor_samples >= max(MIN_DAY_SAMPLES, OUTDOOR_SHARE_MIN * record["samples"])


def _house_sensor_gone(data: Any) -> dict[str, list[Any]]:
    """The stored meter fault time, or nothing: a damaged entry is dropped, it must not stop the integration."""
    if not isinstance(data, dict) or not isinstance(data.get("meter"), list) or len(data["meter"]) != 2:
        return {}
    entity_id, seconds = data["meter"]
    if not isinstance(entity_id, str) or not entity_id or isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        return {}
    if not math.isfinite(seconds) or seconds < 0:
        return {}
    return {"meter": [entity_id, float(seconds)]}


@dataclass
class HouseLearner:
    """Daily means and meter readings (for the heat loss fit) plus the rooms."""

    rooms: dict[str, RoomLearner] = field(default_factory=dict)
    days: list[dict[str, Any]] = field(default_factory=list)
    day: str | None = None
    sums: dict[str, float] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)
    # where today's sun comes from ("cloud" or "sensor:<entity>"): a day of one source is never
    # fitted with another's
    sun_source: str | None = None
    comfort: float | None = None
    # result of learning from the recorder history (None = not done yet)
    history: dict[str, Any] | None = None
    # heat used per day (ISO date -> kWh) from a meter sensor with dated daily values
    meter_days: dict[str, float] = field(default_factory=dict)
    # the meter entity that gives the heat of each day (its state must never be diffed as a reading)
    meter_per_day: str | None = None
    # the return tariff last read (model.ReturnTariff fields): when the tariff is missing its rates
    # and volume factor are still charged on the whole rise, so a missing tariff never makes a
    # setback cheaper
    last_tariff: dict[str, Any] | None = None
    # the heat meter's fault time observed so far (house_sensors.py): {"meter": [entity_id, seconds]}, kept over restarts
    house_sensor_gone: dict[str, list[Any]] = field(default_factory=dict)
    # trying setbacks of different depths (the switch), the plan fixed for the coming night and
    # the nights recorded (nights/)
    exploring: bool = False
    night_plan: dict[str, Any] | None = None
    # the plan of a night that has ended while it heats up after it (no preheat; coordinator data.heat_after), until
    # its warm_at: stored, so a restart in the heat-up keeps it
    heat_after_plan: dict[str, Any] | None = None
    night: dict[str, Any] | None = None
    nights: list[dict[str, Any]] = field(default_factory=list)
    # the mean setpoint last seen and when it last changed (for the comfort temperature)
    setpoint_last: float | None = None
    setpoint_changed: str | None = None
    # the mean day setpoint at the last sample outside the night and when (night_comfort)
    day_setpoint: float | None = None
    day_setpoint_at: str | None = None
    # the last outdoor temperature and when (drop_outdoor)
    outdoor_last: float | None = None
    outdoor_last_at: str | None = None
    # Home Assistant's temperature unit and from when, the oldest first (note_unit, unit_at), and
    # when the last one was last seen
    unit_changes: list[list[str]] = field(default_factory=list)
    unit_seen_at: str | None = None
    # the last sample at which the house was not heated (hold_levels)
    level_held_at: str | None = None
    # the last known state of each window or door contact (openings.py), kept across restarts
    openings: OpeningMemory = field(default_factory=OpeningMemory)
    # the night setback the thermostats had without Degree Dealer (earlier.usual_setbacks), from the last replay that saw it
    own_setbacks: dict[str, dict[str, list[float]]] = field(default_factory=dict)
    own_levels: dict[str, float] = field(default_factory=dict)  # earlier.usual_levels
    # the kWh of heat per unit of the meter the stored readings were converted with
    meter_factor: float = 1.0
    meter_entity: str | None = None  # the meter that factor is for

    def room(self, entity_id: str) -> RoomLearner:
        return self.rooms.setdefault(entity_id, RoomLearner())

    def use_meter_factor(self, factor: float, meter: str | None) -> None:
        """The kWh of heat a unit on the meter gives now: what the same meter was stored with is converted, or its readings
        would jump. Another meter's days are heat already."""
        if factor <= 0:
            return
        same, ratio = meter == self.meter_entity, factor / self.meter_factor
        self.meter_factor, self.meter_entity = factor, meter
        if not same or ratio == 1.0:
            return
        self.meter_days = {day: value * ratio for day, value in self.meter_days.items()}
        for record in self.days:
            if record.get("meter_kwh") is not None:
                record["meter_kwh"] *= ratio

    def add_meter_days(self, series: dict[str, float]) -> None:
        """Dated daily energy; a later value for a day replaces the earlier one (utilities correct data)."""
        if not series:
            return
        self.meter_days.update(series)
        if len(self.meter_days) > MAX_DAYS:
            self.meter_days = dict(sorted(self.meter_days.items())[-MAX_DAYS:])

    def add_sample(
        self, now: datetime, values: dict[str, float | None], meter_kwh: float | None, sun_source: str | None = None
    ) -> None:
        """Add one sample to today's means; the first sample of a new day closes the previous one.

        values may hold the sun (W/m² or W), _clear_have (the clear-sky W/m² now, for a sample with
        a value of the sun) and _clear_day (the clear-sky W/m² summed over the day's samples): they
        decide whether the day has its sun (_day_sun). A sample with the sun from another source
        starts the day's sun again.
        """
        today = now.date().isoformat()
        if self.day != today:
            if self.day is not None:
                self._close_day(meter_kwh)
            self.day = today
            self.sums = {}
            self.counts = {}
            self.sun_source = sun_source
        if sun_source is not None and sun_source != self.sun_source:
            for key in SUN_KEYS:
                self.sums.pop(key, None)
                self.counts.pop(key, None)
            self.sun_source = sun_source
        for key, value in values.items():
            if value is not None:
                self.sums[key] = self.sums.get(key, 0.0) + value
                self.counts[key] = self.counts.get(key, 0) + 1

    def _close_day(self, meter_kwh: float | None) -> None:
        # the first reading of the new day is the reading at the end of the closed day
        record: dict[str, Any] = {"date": self.day, "meter_kwh": meter_kwh, "samples": self.counts.get("indoor", 0)}
        for key, total in self.sums.items():
            if key.startswith("_") or key == "sun":
                continue
            record[key] = round(total / self.counts[key], 3)
        # how much colder than its day temperature the house was: the mean of a whole day, and the K heated back up
        if self.counts.get("lowered", 0) < MIN_DAY_SAMPLES:
            record.pop("lowered", None)
            record.pop("recovering", None)
        else:
            record["regained"] = round(self.sums.get("_regained", 0.0), 3)
            # nothing is known of the hours without samples: they count as nothing lowered
            share = min(self.counts["lowered"] / SAMPLES_PER_DAY, 1.0)
            for key in ("lowered", "recovering"):
                record[key] = round(self.sums.get(key, 0.0) / self.counts["lowered"] * share, 3)
        # the outdoor mean of part of a day (a weather entity that stopped) is not the day's
        record["outdoor_samples"] = self.counts.get("outdoor", 0)
        if (sun := self._day_sun()) is not None and self.sun_source is not None:
            record["sun"], record["sun_source"] = round(sun, 3), self.sun_source
        self.days = [day for day in self.days if day["date"] != self.day] + [record]
        self.days = self.days[-MAX_DAYS:]

    def observe_night(
        self,
        now: datetime,
        window: tuple[datetime, datetime] | None,
        indoor: float | None,
        setpoint: float | None,
        return_temperature: float | None,
        outdoor: float | None,
        window_open: bool,
        margin: float,
        setpoint_median: float | None = None,
        rooms: dict[str, RoomSample] | None = None,
    ) -> None:
        """Record what the night does: window is the night now running or just ended (with its watch).

        rooms: each room's temperature, setpoint and open window or door; with them a room with a
        window open is left out of the night instead of the whole night (nights.house_sample).
        """
        night = self.night
        if night is not None and (window is None or night.get("start") != window[0].isoformat()):
            self._finish_night()
            night = None
        if window is None:
            return
        start, end = window
        if night is None:
            # only from the start of the night: the house must still be at its day temperature
            comfort = self.night_comfort(start)
            if now >= end or now - start > NIGHT_START_GRACE or indoor is None or comfort is None:
                return
            plan = self.night_plan if self.night_plan and self.night_plan.get("start") == start.isoformat() else None
            night = self.night = new_night(
                start,
                end,
                comfort,
                indoor,
                plan.get("mode") if plan else None,
                plan.get("recovery_start") if plan else None,
                plan.get("rate_learnt") if plan else None,
                plan.get("predicted") if plan else None,
                plan.get("outdoor") if plan else None,
                plan.get("outdoor_source") if plan else None,
                curve=plan.get("curve") if plan else None,
                warm_at=plan.get("warm_at") if plan else None,
                heat_after=bool(plan.get("heat_after")) if plan else False,
                heat_cut=bool(plan.get("heat_cut")) if plan else False,
            )
            if rooms:
                start_rooms(night, self._standing_in(now, rooms))
        invalidating = None
        live = setpoint
        try:
            if rooms:
                indoor, setpoint, setpoint_median, window_open, invalidating, live = house_sample(night, now, rooms)
            observe_night(
                night, now, indoor, setpoint, return_temperature, outdoor, window_open, margin, setpoint_median, invalidating, live
            )
        except (KeyError, TypeError, ValueError):
            self.night = None  # stored by another version

    def heating_after(self, now: datetime) -> bool:
        """The night being recorded heats up after its end (no preheat) and is not warm again by its plan yet: it is
        still the night's, for the learning as for the control."""
        night = self.night
        if not night or not night.get("warm_at"):
            return False
        try:
            return datetime.fromisoformat(night["end"]) <= now < datetime.fromisoformat(night["warm_at"])
        except (KeyError, TypeError, ValueError):
            return False  # stored by another version

    def night_tail(self, tail: timedelta) -> timedelta:
        """How long the night being recorded is watched after its end: tail, after the heat-up its plan has after the
        night."""
        night = self.night
        try:
            extra = datetime.fromisoformat(night["warm_at"]) - datetime.fromisoformat(night["end"]) if night and night.get("warm_at") else timedelta()
        except (KeyError, TypeError, ValueError):
            extra = timedelta()
        return tail + max(extra, timedelta())

    def _standing_in(self, now: datetime, rooms: dict[str, RoomSample]) -> dict[str, RoomSample]:
        """The rooms as the night starts, with the setpoint they count with in the comfort
        (RoomLearner.day_value): a thermostat that does not answer or in its window mode starts
        the night from its day setpoint, so the night's setpoint is the same house as its comfort;
        its next value is then a change from it."""
        standing = {}
        for area, (temperature, setpoint, window_open, opening_on) in rooms.items():
            room = self.rooms.get(area)
            if room is not None:
                setpoint = room.day_value(now, setpoint, window_open)
            standing[area] = (temperature, setpoint, window_open, opening_on)
        return standing

    def _finish_night(self) -> None:
        night, self.night = self.night, None
        if not night:
            return
        try:
            record = finish_night(night)
        except (KeyError, TypeError, ValueError):
            return  # stored by another version
        kept = [old for old in self.nights if old.get("start") != record["start"]]
        # the curves are kept on the newest night only, so the stored nights do not grow with each one
        for old in kept:
            old.pop("curve", None)
        self.nights = trim_nights(kept + [record])

    def drop_outdoor(self, now: datetime, outdoor: float | None) -> float | None:
        """The outdoor temperature a fall of a room temperature is judged with (RoomLearner.detect_drop):
        the one now, else the last one of at most DROP_OUTDOOR_KEEP ago, else none."""
        if outdoor is not None:
            self.outdoor_last, self.outdoor_last_at = outdoor, now.isoformat()
            return outdoor
        try:
            at = _time(self.outdoor_last_at)
            last = float(self.outdoor_last)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None  # none yet, or stored by another version
        return last if at is not None and now - DROP_OUTDOOR_KEEP <= at <= now else None

    def hold_levels(self, now: datetime, heated: bool) -> None:
        """While the house is not heated, the rooms' level samples (RoomLearner.track_level) do not
        age: each is moved later by the time since the sample before, at most LEVEL_HOLD_GAP. The
        OFFSET_DAYS of typical_level then count heated days only, and a holiday or a summer with
        every thermostat off or at frost keeps the level learnt before it."""
        if heated:
            self.level_held_at = None
            return
        try:
            before = _time(self.level_held_at)
        except (TypeError, ValueError):
            before = None  # stored by another version
        if before is not None and before <= now and now - before <= LEVEL_HOLD_GAP:
            for room in self.rooms.values():
                if room.level_samples:
                    room.shift_level(now - before)
        self.level_held_at = now.isoformat()

    def keep_levels(self, live: HouseLearner, now: datetime, areas: set[str]) -> None:
        """After a replay of the history (self): a room's level the replay could not learn, but
        the live learner has, is kept (one held over a holiday longer than the recorder keeps).
        Only for areas, the rooms that count from their level now: not a room removed."""
        for area in areas:
            room = live.rooms.get(area)
            if room is not None and room.typical_level(now) is not None and self.room(area).typical_level(now) is None:
                self.room(area).level_samples = list(room.level_samples)

    def note_unit(self, now: datetime, unit: str, since: datetime | None = None) -> None:
        """Note Home Assistant's temperature unit now, when it is another than the last one noted.

        since: when it changed (the configuration's event). Without it the change is dated when
        the last unit was last seen: a change not seen as it happened (a unit system set in YAML
        and a restart, or one while Degree Dealer was not loaded) may be older than this update,
        and the thermostats set up before it wrote their states in the new unit already.
        """
        unit = str(unit)  # Home Assistant's is an enum
        if not self.unit_changes or self.unit_changes[-1][1] != unit:
            at = since
            if at is None and self.unit_changes:
                try:
                    seen = _time(self.unit_seen_at)
                    at = seen if seen is not None and datetime.fromisoformat(self.unit_changes[-1][0]) <= seen <= now else None
                except (TypeError, ValueError):
                    at = None  # stored by another version
            self.unit_changes = [*self.unit_changes, [(at or now).isoformat(), unit]][-UNIT_CHANGES_MAX:]
        self.unit_seen_at = now.isoformat()

    def unit_at(self, moment: datetime, current: str) -> str:
        """Home Assistant's temperature unit at moment (a climate entity's temperatures are in it).

        Before the first unit noted, that one: nothing is known of a change before it. With none
        noted (or stored by another version), current.
        """
        unit = current
        try:
            changes = [(datetime.fromisoformat(at), str(value)) for at, value in self.unit_changes]
            for index, (at, value) in enumerate(changes):
                if index and at > moment:
                    break
                unit = value
        except (TypeError, ValueError):
            return current
        return unit

    def track_setpoint(self, now: datetime, setpoint: float | None) -> None:
        """Note when the mean setpoint changed (every sample, day and night)."""
        if setpoint is None:
            return
        if self.setpoint_last is not None and abs(setpoint - self.setpoint_last) > SETPOINT_CHANGE:
            self.setpoint_changed = now.isoformat()
        self.setpoint_last = setpoint

    def setpoint_steady(self, now: datetime) -> bool:
        """The setpoints have not changed for COMFORT_STEADY (a gradual heat-up is over)."""
        try:
            changed = _time(self.setpoint_changed)
        except (TypeError, ValueError):
            return True  # stored by another version
        return changed is None or now - changed >= COMFORT_STEADY

    def track_day_setpoint(self, now: datetime, setpoint: float | None, night: bool) -> None:
        """The mean day setpoint of each sample outside the night (day_setpoint of learn())."""
        if not night and setpoint is not None:
            self.day_setpoint, self.day_setpoint_at = setpoint, now.isoformat()

    def night_comfort(self, start: datetime) -> float | None:
        """The temperature a night starting at start sets back from: the mean day setpoint of the last
        sample before it, at most PLAN_LEAD before it (what the owner's automation lowers), and not
        below the comfort the night's plan was fixed with (setpoints lowered before the night window
        must not lower the morning's target), else the learnt comfort. The learnt comfort lags the
        setpoints by hours: an evening raised from 22 to 23 °C at 20:00 still had about 22 °C, so a
        night set back to 21 °C counted as 1 K deep. The replay has no plan for a past night: the
        day setpoint alone."""
        try:
            at = _time(self.day_setpoint_at)
        except (TypeError, ValueError):
            at = None  # stored by another version
        known = []
        if self.day_setpoint is not None and at is not None and start - PLAN_LEAD <= at < start:
            known.append(self.day_setpoint)
        plan = self.night_plan
        if plan is not None and plan.get("start") == start.isoformat() and isinstance(plan.get("comfort"), int | float):
            known.append(float(plan["comfort"]))
        return max(known) if known else self.comfort

    def update_comfort(self, setpoint: float) -> None:
        self.comfort = _blend(self.comfort, setpoint, COMFORT_SMOOTHING)

    def heat_loss_samples(self, lag_days: int = 0) -> list[tuple[float, float]]:
        """(indoor - outdoor, kWh) per full day (heat_loss_days without the dates)."""
        return [(difference, energy) for _, difference, energy in self.heat_loss_days(lag_days)]

    def _day_sun(self) -> float | None:
        """The day's sun as a mean over 24 hours (so W/m² × 24 h is the day's sunshine, also on a day
        of a clock change), or None when the samples with a value miss more than SUN_MISSING_MAX of
        the day's clear-sky sun: the nights alone would read as a dull day, and a gap is weighed by
        how much sun it could have had (an inverter waking up after sunrise misses little)."""
        if self.counts.get("sun", 0) < MIN_DAY_SAMPLES or not self.counts.get("_clear_day"):
            return None
        expected = self.sums["_clear_day"] / self.counts["_clear_day"]
        if expected <= 0:
            return 0.0  # the sun never rose
        have = self.sums.get("_clear_have", 0.0)
        if have < (1 - SUN_MISSING_MAX) * expected:
            return None
        return self.sums["sun"] * expected / have / SAMPLES_PER_DAY

    def heat_loss_days(self, lag_days: int = 0) -> list[tuple[date, float, float]]:
        """(day, indoor - outdoor, kWh) per full day, oldest first.

        A dated daily value from the meter belongs to its own day. Without one the energy is the
        difference of the meter readings at the day's end; lag_days: readings that arrive days late.
        """
        return [(day, record["indoor"] - record["outdoor"], energy) for day, record, energy in self._heat_loss_records(lag_days)]

    def lowering_days(self, lag_days: int = 0) -> list[tuple[date, dict[str, Any], float]]:
        """(day, record, kWh) of the heat_loss_days on which the lowering is known (savings.saved_days)."""
        return [item for item in self._heat_loss_records(lag_days) if "lowered" in item[1]]

    def keep_lowering(self, live: HouseLearner) -> None:
        """After a replay of the history (self): the lowering measured live is kept. The history does not always
        know the day temperature of a room, and it is gone after the recorder's days."""
        days = {day["date"]: day for day in self.days}
        for known in live.days:
            if "lowered" not in known:
                continue
            day = days.get(known["date"], {})
            if known.get("estimated") and "lowered" in day:
                continue  # estimated again, or replayed: the new one
            day.pop("estimated", None)
            if day.get("samples", 0) >= MIN_DAY_SAMPLES and None not in (day.get("indoor"), day.get("outdoor")):
                day.update({key: known[key] for key in ("lowered", "recovering", "regained", "estimated", "setpoint_mean", "setpoint_drop") if key in known})
            else:
                # the statistics do not have the whole day: the one measured is the better one
                read = {key: day[key] for key in ("setpoint_mean", "setpoint_drop") if key in day}  # an earlier version did not measure them
                days[known["date"]] = {**read, **known, **({"meter_kwh": day["meter_kwh"]} if day.get("meter_kwh") is not None else {})}
        self.days = [day for _, day in sorted(days.items())][-MAX_DAYS:]

    def heat_loss_sun_days(self, lag_days: int = 0, source: str = "cloud") -> list[tuple[date, float, float, float]]:
        """(day, indoor - outdoor, sunshine in kWh/m² or kWh of solar power, kWh) of the
        heat_loss_days with the sun of this source all day."""
        return [
            (day, record["indoor"] - record["outdoor"], record["sun"] * 24 / 1000, energy)
            for day, record, energy in self._heat_loss_records(lag_days)
            # a day without its source was judged by an earlier rule: not used
            if isinstance(record.get("sun"), int | float) and record["sun"] >= 0 and record.get("sun_source") == source
        ]

    def _heat_loss_records(self, lag_days: int) -> list[tuple[date, dict[str, Any], float]]:
        by_date = {date.fromisoformat(day["date"]): day for day in self.days}
        samples = []
        for day, record in sorted(by_date.items()):
            if not whole_day(record):
                continue
            if record["outdoor"] >= HEATING_LIMIT:
                continue
            # heat that is not on the meter would make the house look better insulated than it is
            if (record.get("heater") or 0.0) > HEATER_SHARE_MAX:
                continue
            if (energy := self._day_energy(by_date, day, lag_days)) is not None:
                samples.append((day, record, energy))
        return samples

    def _day_energy(self, by_date: dict[date, dict[str, Any]], day: date, lag_days: int) -> float | None:
        """The meter's kWh of a day: its dated value, else the difference of the readings at the day's end."""
        if (dated := self.meter_days.get(day.isoformat())) is not None:
            return dated
        end = by_date.get(day + timedelta(days=lag_days))
        previous = by_date.get(day + timedelta(days=lag_days - 1))
        if not end or not previous or end.get("meter_kwh") is None or previous.get("meter_kwh") is None:
            return None
        energy = end["meter_kwh"] - previous["meter_kwh"]
        return energy if energy >= 0 else None

    def metered_days(self, lag_days: int = 0) -> dict[date, float]:
        """The kWh of every day the meter has, also the warm days and those the heat loss fit leaves out."""
        by_date = {date.fromisoformat(day["date"]): day for day in self.days}
        dated = {date.fromisoformat(day) for day in self.meter_days}
        return {day: energy for day in {*by_date, *dated} if (energy := self._day_energy(by_date, day, lag_days)) is not None}

    def time_constant(self) -> float | None:
        values = [room.time_constant for room in self.rooms.values() if room.time_constant is not None]
        return median(values) if values else None

    def _median_of(self, name: str) -> float | None:
        values = [value for room in self.rooms.values() if (value := getattr(room, name)) is not None]
        return median(values) if values else None

    def fast_drop(self) -> float | None:
        return self._median_of("fast_drop")

    def fast_time_constant(self) -> float | None:
        return self._median_of("fast_time_constant")

    def fast_drop_ratio(self) -> float | None:
        return self._median_of("fast_drop_ratio")

    def slow_time_constant(self) -> float | None:
        return self._median_of("slow_time_constant")

    def keep_comfort(self, live: HouseLearner) -> None:
        """The comfort days and checks the live learner made while a history replay ran (comfort.merge)."""
        for entity_id, known in live.rooms.items():
            room = self.room(entity_id)
            room.comfort = comfort.merge(room.comfort, known.comfort)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rooms": {entity_id: room.to_dict() for entity_id, room in self.rooms.items()},
            "days": self.days,
            "day": self.day,
            "sums": self.sums,
            "counts": self.counts,
            "comfort": self.comfort,
            "history": self.history,
            "meter_days": self.meter_days,
            "meter_per_day": self.meter_per_day,
            "sun_source": self.sun_source,
            "last_tariff": self.last_tariff,
            "house_sensor_gone": self.house_sensor_gone,
            "exploring": self.exploring,
            "night_plan": self.night_plan,
            "heat_after_plan": self.heat_after_plan,
            "night": self.night,
            "nights": self.nights,
            "setpoint_last": self.setpoint_last,
            "setpoint_changed": self.setpoint_changed,
            "day_setpoint": self.day_setpoint,
            "day_setpoint_at": self.day_setpoint_at,
            "outdoor_last": self.outdoor_last,
            "outdoor_last_at": self.outdoor_last_at,
            "unit_changes": self.unit_changes,
            "unit_seen_at": self.unit_seen_at,
            "own_setbacks": self.own_setbacks,
            "own_levels": self.own_levels,
            "meter_factor": self.meter_factor,
            "meter_entity": self.meter_entity,
            "level_held_at": self.level_held_at,
            "openings": self.openings.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> HouseLearner:
        """Read back what to_dict stored; a night plan stored by another version is dropped."""
        return cls(
            rooms={entity_id: RoomLearner.from_dict(room) for entity_id, room in data.get("rooms", {}).items()},
            days=list(data.get("days", [])),
            day=data.get("day"),
            sums=dict(data.get("sums", {})),
            counts=dict(data.get("counts", {})),
            sun_source=data["sun_source"] if isinstance(data.get("sun_source"), str) else None,
            comfort=data.get("comfort"),
            # a status that is no dictionary is damaged: not done yet, so the replay runs again
            history=data["history"] if isinstance(data.get("history"), dict) else None,
            meter_days={str(day): float(value) for day, value in (data.get("meter_days") or {}).items()},
            meter_per_day=data.get("meter_per_day"),
            last_tariff=data.get("last_tariff"),
            house_sensor_gone=_house_sensor_gone(data.get("house_sensor_gone")),
            exploring=bool(data.get("exploring", False)),
            own_setbacks=data["own_setbacks"] if isinstance(data.get("own_setbacks"), dict) else {},
            own_levels=data["own_levels"] if isinstance(data.get("own_levels"), dict) else {},
            meter_factor=float(data.get("meter_factor") or 1.0),
            meter_entity=data.get("meter_entity"),
            night_plan=_night_plan(data.get("night_plan")),
            heat_after_plan=_night_plan(data.get("heat_after_plan")),
            night=data.get("night") if isinstance(data.get("night"), dict) else None,
            nights=[night for night in data.get("nights") or [] if isinstance(night, dict)],
            setpoint_last=data["setpoint_last"] if isinstance(data.get("setpoint_last"), (int, float)) else None,
            setpoint_changed=data["setpoint_changed"] if isinstance(data.get("setpoint_changed"), str) else None,
            day_setpoint=data["day_setpoint"] if isinstance(data.get("day_setpoint"), (int, float)) else None,
            day_setpoint_at=data["day_setpoint_at"] if isinstance(data.get("day_setpoint_at"), str) else None,
            outdoor_last=data["outdoor_last"] if isinstance(data.get("outdoor_last"), (int, float)) else None,
            outdoor_last_at=data["outdoor_last_at"] if isinstance(data.get("outdoor_last_at"), str) else None,
            unit_changes=[
                change
                for change in data.get("unit_changes") or []
                if isinstance(change, list) and len(change) == 2 and all(isinstance(value, str) for value in change)
            ],
            unit_seen_at=data["unit_seen_at"] if isinstance(data.get("unit_seen_at"), str) else None,
            level_held_at=data["level_held_at"] if isinstance(data.get("level_held_at"), str) else None,
            openings=OpeningMemory.from_dict(data.get("openings")),
        )
