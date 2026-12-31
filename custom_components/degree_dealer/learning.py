"""What Degree Dealer learns about the house over time (stored between restarts)."""
from __future__ import annotations

from dataclasses import dataclass, field
import math
from datetime import date, datetime, timedelta
from statistics import median, quantiles
from typing import Any

from . import comfort
from .health import EXTRA_HOLD, PROGRESS_RISE, PROGRESS_WAIT, SAMPLE_GAP, VALVE_CLOSED, add_heat_up, extra_heat, parse, watch_valve
from .model import cooling_time_constant, fit_cooling_curve
from .mould import MAX_AGE_HOURS, MEAN_HOURS, MIN_HOURS, plausible_humidity, vapour_pressure
from .nights import (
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
from .openings import OpeningMemory
from .savings import LOWERED, Lowering, track_lowering

DEMAND_SMOOTHING = 0.3  # weight of a new valve demand sample (one per update)
LEARN_SMOOTHING = 0.2  # weight of a new time constant / heat-up rate
COMFORT_SMOOTHING = 0.05
# the comfort temperature is only learnt from setpoints that have not changed for this long: a
# gradual heat-up (and its fallback after three hours) passes the lower steps on its way up
COMFORT_STEADY = timedelta(hours=3)
# a change of the mean setpoint smaller than this is rounding, not a change
SETPOINT_CHANGE = 0.05  # K

# cooling: the thermostat sits next to the radiator, which is still warm right after the valve closes
COOLING_SETTLE_HOURS = 0.5
COOLING_MIN_HOURS = 2.0
COOLING_MAX_HOURS = 8.0
COOLING_MIN_DROP = 0.3  # K
COOLING_MIN_ABOVE_OUTDOOR = 5.0  # K
TIME_CONSTANT_RANGE = (5.0, 1000.0)  # h
# a larger drop right after the valve closes is a draught, a sensor in the sun or a moved
# thermostat, not the radiator cooling down
MAX_FAST_DROP = 5.0  # K
# a room that warms up more than this above the lowest temperature of the episode is heated by
# something (sun, people, a neighbouring room, the radiator after all): the whole episode is
# dropped. A little more than one 0.1 K step of the sensors
COOLING_MAX_RISE = 0.15  # K

# a cooling curve starts at the valve closing only when the valve was seen open this recently
# (a sensor gap or a restart would otherwise put hour 0 somewhere after the fast stage)
VALVE_CLOSED_WITHIN = timedelta(minutes=15)

NIGHT_PLAN_KEYS = ("start", "end", "depth", "mode", "recovery_start", "decided_at")


def _night_plan(value: Any) -> dict[str, Any] | None:
    """A stored night plan, if it has what the sensor reads."""
    if not isinstance(value, dict) or any(key not in value for key in NIGHT_PLAN_KEYS):
        return None
    return value if isinstance(value["depth"], (int, float)) else None


HEATING_MIN_DEMAND = 50.0  # %
HEATING_MIN_HOURS = 0.5
HEATING_MIN_RISE = 0.3  # K
HEAT_UP_RATE_RANGE = (0.05, 10.0)  # K/h

# a room within this margin below its setpoint has reached it (the user can change it)
DEFAULT_SETPOINT_MARGIN = 0.3  # K
HEATER_SHARE_MAX = 0.01  # of the day with an extra heat source on (a quarter of an hour): the day's heat is not known
MAX_DAYS = 1100  # about three years: the history goes as far back as the recorder has data
MIN_DAY_SAMPLES = 200  # a day needs this many samples: 276 to 300 at one per 5 minutes (23 to 25 hours of a clock change)
# and its outdoor mean this share of them: the mean of part of a day (a weather entity that stopped
# in the afternoon) has no evening in it
OUTDOOR_SHARE_MIN = 0.8
# an open window seen from the room temperature (RoomLearner.detect_drop), for rooms without a
# contact or with a window that has none: the room fell this much within DROP_WINDOW, to at
# least as much below its setpoint and below its level of the DROP_WINDOW before, while it was
# at least DROP_MIN_DIFFERENCE warmer than outdoors. Below the setpoint because a setback's start
# can fall as fast (the radiator and the air at the thermostat, the fast stage): it stays above
# the lowered setpoint. Below the level before because a room falls back as fast from a short
# peak (a shower, the sun), also while it heats up below its setpoint. A sensor's noise is
# about 0.3 K
DROP_K = 1.0
DROP_WINDOW = timedelta(minutes=15)
DROP_MIN_DIFFERENCE = 5.0  # K indoor - outdoor
# a thermostat that sees the window itself goes off or to a frost setpoint: the setpoint before
# it counts (one of DROP_WINDOW)
DROP_SETPOINT_MIN = 10.0  # °C
# a room without a thermostat counts from how warm it usually is (typical_level), and its fall
# must come in this many readings of DROP_WINDOW that each fell below all before them (a sensor in
# whole degrees steps 1 K)
DROP_LEVEL_STEPS = 2
# the room counts as open for this long after the last such fall
DROP_HOLD = timedelta(minutes=30)
# without an outdoor temperature now the last one of at most this long ago counts for the fall
# (HouseLearner.drop_outdoor): the outdoor temperature changes a few K in an hour, a gap of a
# sensor or a weather entity must not stop the detection
DROP_OUTDOOR_KEEP = timedelta(hours=1)
# a room whose thermostat has been off or at a setpoint below DROP_SETPOINT_MIN for this long is
# kept unheated (a guest room at frost, a thermostat switched off): it counts from how warm it
# usually is, as a room without a thermostat (RoomLearner.kept_unheated). Its offset to the
# setpoint is not learnt: the neighbours heat it, not its thermostat. A thermostat's own window
# mode is over sooner
UNHEATED_STEADY = timedelta(hours=3)
# the changes of Home Assistant's temperature unit kept (HouseLearner.unit_at): far more than a
# recorder keeps in its days
UNIT_CHANGES_MAX = 10
# while the house is not heated the rooms' usual levels do not age (HouseLearner.hold_levels), so
# a holiday or a summer longer than OFFSET_DAYS does not leave a room without one; a gap between
# two such samples longer than this (Home Assistant stopped) is not known to be unheated
LEVEL_HOLD_GAP = timedelta(hours=1)
# how much warmer than its setpoint a room is kept (its thermostat follows another room's sensor
# or has a temperature correction, a neighbour or the kitchen heats it): the fall of an open window
# counts from the setpoint plus this, else a room above its setpoint must fall that much more. One
# sample an hour, outside the night, without an open window and once the setpoint has stood for
# COMFORT_STEADY (a setback, a heat-up or an aired room is not how warm the room is kept); the
# lower quartile of the last OFFSET_DAYS (hours of sun, cooking or a room still cooling down to a
# lowered setpoint do not raise it) once there are OFFSET_MIN_SAMPLES, between 0 (a room below its
# setpoint is capped by the setpoint) and OFFSET_MAX. It counts only once the setpoint has stood
# for OFFSET_STEADY, and not while the thermostat has none of its own (missing, or its window mode:
# the setpoint before may have changed meanwhile): the start of a setback counts from the lowered
# setpoint alone, and from then
# on its fast stage (MAX_FAST_DROP at most, a time constant from 0.25 h) falls less than DROP_K
# below the level of the DROP_WINDOW before (about 0.8 K at most)
OFFSET_DAYS = timedelta(days=7)
OFFSET_MIN_SAMPLES = 24
OFFSET_MAX = 3.0  # K
OFFSET_STEADY = 3 * DROP_WINDOW

# warmer days are left out of the heat loss fit: sun and people heat the house, so the
# energy no longer follows the indoor-outdoor difference
HEATING_LIMIT = 12.0  # °C daily mean outdoor temperature
# the day's sun (for the heat loss fit with the sun): its sum, the clear-sky sun of the samples
# that had a value and of the whole day, and the share of the day's clear-sky sun that may lack
# a value (filled in from the rest of the day)
SUN_KEYS = ("sun", "_clear_have", "_clear_day")
SUN_MISSING_MAX = 0.1
SAMPLES_PER_DAY = 288  # 5 minute samples in 24 hours


# a room's day setpoint stands in for the window mode of an open window or a thermostat that does
# not answer for this long (RoomLearner.day_value): an airing or a dropped radio link
DAY_SETPOINT_KEEP = timedelta(hours=1)


def day_setpoint(values: list[float | None]) -> float | None:
    """The mean of the rooms' day setpoints (RoomLearner.day_value)."""
    known = [value for value in values if value is not None]
    return sum(known) / len(known) if known else None


def _time(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _blend(old: float | None, new: float, weight: float) -> float:
    return new if old is None else old * (1 - weight) + new * weight


@dataclass
class RoomLearner:
    """Valve demand, cooling time constant and heat-up rate of one room."""

    demand: float | None = None
    cold_since: str | None = None
    cooling: dict[str, Any] | None = None
    heating: dict[str, Any] | None = None
    time_constant: float | None = None
    time_constant_samples: int = 0
    heat_up_rate: float | None = None
    heat_up_rate_samples: int = 0
    # the two stages of cooling (fit_cooling_curve), measured from the moment the valve closed
    fast_drop: float | None = None
    fast_time_constant: float | None = None
    # the fast drop per K the room was above outdoor: it scales with the night's difference
    fast_drop_ratio: float | None = None
    curve_samples: int = 0
    slow_time_constant: float | None = None
    slow_time_constant_samples: int = 0
    # when the valve was last seen open: a cooling episode starting soon after starts at the
    # moment it closed, so its curve holds the fast stage
    valve_open_at: str | None = None
    # mould (mould.py): about a day's mean of the room's vapour pressure (Pa), its temperature and
    # the outdoor temperature, the hours the means hold (at most a day) and the last sample
    vapour_pressure: float | None = None
    humidity_temperature: float | None = None
    humidity_outdoor: float | None = None
    humidity_hours: float = 0.0
    humidity_at: str | None = None
    # an open window seen from a fall of the room temperature: the readings of the last
    # DROP_WINDOW ([ISO time, °C]), the sensors they came from, and until when the room is open
    drop_samples: list[list[Any]] = field(default_factory=list)
    drop_sources: list[str] | None = None
    drop_until: str | None = None
    # the thermostat's last setpoint (not its window mode) and since when it has stood
    drop_setpoint: float | None = None
    drop_setpoint_since: str | None = None
    # how much warmer than its setpoint the room is kept (track_offset): [ISO hour, K] of the last
    # OFFSET_DAYS, the setpoint they are measured from and when it last changed
    offset_samples: list[list[Any]] = field(default_factory=list)
    offset_setpoint: float | None = None
    offset_changed: str | None = None
    # how warm a room without a thermostat usually is (track_level): [ISO hour, °C] of the last
    # OFFSET_DAYS; its lower quartile stands in for the setpoint in detect_drop
    level_samples: list[list[Any]] = field(default_factory=list)
    # since when the thermostat has been off or below DROP_SETPOINT_MIN (kept_unheated)
    unheated_since: str | None = None
    # the thermostat's last setpoint of at least DROP_SETPOINT_MIN outside the night and when
    day_setpoint: float | None = None
    day_setpoint_at: str | None = None
    # health.py: the radiators and valves (watch_valve), a stove or a shower heating the room
    # (extra_heat), and the last heat-ups (add_heat_up)
    valve: dict[str, Any] = field(default_factory=dict)
    extra: dict[str, Any] = field(default_factory=dict)
    # when the room's extra heat source last gave heat (track_heater)
    heater_at: str | None = None
    heat_ups: list[list[Any]] = field(default_factory=list)
    # the running lowering of the room's temperature (savings.track_lowering)
    lowering: dict[str, Any] = field(default_factory=dict)
    # comfort.py (shadow mode): the time the room held its target, and the predictions checked against it
    comfort: dict[str, Any] = field(default_factory=comfort.new_store)

    def track_lowering(
        self, now: datetime, temperature: float | None, setpoint: float | None, day: float | None, night: bool, paused: bool, cooling: float | None = None
    ) -> tuple[bool, Lowering]:
        """What the room is below its day temperature, and whether that is known.

        day: the weekly plan's, with the room's offset (a room under control). Without it (the user's own
        automation, a time before Degree Dealer was in control) only the night counts, from the setpoint before it."""
        if day is None and night:
            at = parse(self.day_setpoint_at)
            if at is not None and timedelta(0) <= now - at <= timedelta(days=1):
                day = self.day_setpoint
        state = self.lowering if isinstance(self.lowering, dict) else {}
        self.lowering, sample = track_lowering(state, now, temperature, setpoint, day, paused, cooling)
        return temperature is not None and (day is not None or self.day_setpoint is not None), sample

    def setpoint_drop(self) -> float | None:
        """K the setpoint is below the day temperature now; None while it is not lowered."""
        day, setpoint = (self.lowering.get(key) if isinstance(self.lowering, dict) else None for key in ("day", "setpoint"))
        return day - setpoint if day is not None and setpoint is not None and setpoint < day - LOWERED else None

    def track_valve(self, now: datetime, *args: Any) -> None:
        self.valve = watch_valve(self.valve if isinstance(self.valve, dict) else {}, now, *args)

    def track_extra_heat(self, now: datetime, temperature: float | None, humidity: float | None, demand: float | None, window_open: bool, sources: list[str]) -> bool:
        self.extra = extra_heat(
            self.extra if isinstance(self.extra, dict) else {},
            now,
            temperature,
            humidity,
            demand is not None and demand <= VALVE_CLOSED,
            _time(self.valve_open_at),
            window_open,
            sources,
        )
        return self.extra_heated

    @property
    def extra_heated(self) -> bool:
        return bool(self.extra.get("since"))

    def track_heater(self, now: datetime, on: bool) -> bool:
        """Whether the room's extra heat source heats it, or has done so within EXTRA_HOLD."""
        if on:
            self.heater_at = now.isoformat()
        at = parse(self.heater_at)
        return at is not None and timedelta(0) <= now - at < EXTRA_HOLD

    def no_progress(self, now: datetime) -> bool:
        """The room has been heated for PROGRESS_WAIT without getting warmer."""
        heating = self.heating or {}
        since, seen = parse(heating.get("mark_at")), parse(heating.get("seen"))
        return since is not None and seen is not None and now - seen <= SAMPLE_GAP and now - since >= PROGRESS_WAIT

    def track_day_setpoint(self, now: datetime, setpoint: float | None, night: bool, heating_off: bool = False) -> None:
        """The last setpoint of at least DROP_SETPOINT_MIN outside the night (day_value). A room
        whose heating is switched off has none at once: it is left out of the comfort, as it is
        out of the night's own setpoint (no setpoint)."""
        if heating_off:
            self.day_setpoint = self.day_setpoint_at = None
        elif not night and setpoint is not None and setpoint >= DROP_SETPOINT_MIN:
            self.day_setpoint, self.day_setpoint_at = setpoint, now.isoformat()

    def track_unheated(self, now: datetime, unheated: bool) -> None:
        """Note since when the room's thermostat has been off or below DROP_SETPOINT_MIN; a
        thermostat that heats or does not answer starts the wait again."""
        if not unheated:
            self.unheated_since = None
        elif self.unheated_since is None:
            self.unheated_since = now.isoformat()

    def kept_unheated(self, now: datetime) -> bool:
        """The thermostat has been off or below DROP_SETPOINT_MIN for UNHEATED_STEADY."""
        try:
            since = _time(self.unheated_since)
        except (TypeError, ValueError):
            return False  # stored by another version
        return since is not None and since <= now and now - since >= UNHEATED_STEADY

    def day_value(self, now: datetime, setpoint: float | None, window_open: bool = False) -> float | None:
        """What the room counts with in the comfort: its setpoint, or for one below
        DROP_SETPOINT_MIN while its window is open (a contact or a fall: the thermostat's window
        mode) or none (the thermostat does not answer) its day setpoint of at most
        DAY_SETPOINT_KEEP before, else the setpoint itself. A room put to frost counts at it, as in
        the night's own setpoint (nights.start_rooms), so it does not make the nights look deeper by
        its distance below the others; an airing at the plan's time does not move the night's
        comfort."""
        if setpoint is not None and (setpoint >= DROP_SETPOINT_MIN or not window_open):
            return setpoint
        try:
            at = _time(self.day_setpoint_at)
            kept = float(self.day_setpoint) if at is not None and now - DAY_SETPOINT_KEEP <= at <= now else None
        except (TypeError, ValueError):
            kept = None  # stored by another version
        return kept if kept is not None else setpoint

    def detect_drop(
        self,
        now: datetime,
        temperature: float | None,
        sources: list[str],
        outdoor: float | None,
        setpoint: float | None,
        level: float | None = None,
    ) -> bool:
        """Whether a window is open by the room temperature: it fell DROP_K within DROP_WINDOW, to
        DROP_K below its setpoint and below its lowest reading of the DROP_WINDOW before, while the
        room was DROP_MIN_DIFFERENCE warmer than outdoors (then open for DROP_HOLD after the last
        such fall).

        level: for a room without a thermostat, how warm it usually is (typical_level); it stands
        in for the setpoint, which such a room never has, and the fall must come in DROP_LEVEL_STEPS
        readings that each fell below all before them in the window.

        The fall counts from the highest reading of DROP_WINDOW, but from no higher than the
        setpoint (plus how much warmer the room is kept, setpoint_offset, once the thermostat's own
        setpoint has stood for OFFSET_STEADY) or the level before. A setpoint missing or below DROP_SETPOINT_MIN (the
        thermostat's own window mode) is the last one of DROP_WINDOW. Other sensors than before
        (one gone or back) move the mean without the room changing: the readings start again.
        Without the outdoor temperature, a setpoint or the readings of the DROP_WINDOW before,
        nothing is detected.
        """
        if temperature is None:
            return self.drop_open(now)
        if sorted(sources) != self.drop_sources:
            self.drop_sources, self.drop_samples = sorted(sources), []
        if setpoint is not None and setpoint < DROP_SETPOINT_MIN:
            setpoint = None
        stored = setpoint  # the thermostat's own, so another is kept for DROP_WINDOW only
        if stored is not None:
            try:
                same = abs(stored - float(self.drop_setpoint)) <= SETPOINT_CHANGE  # type: ignore[arg-type]
                same = same and datetime.fromisoformat(self.drop_setpoint_since) <= now  # type: ignore[arg-type]
            except (TypeError, ValueError):
                same = False  # none yet, or stored by another version
            if not same:
                self.drop_setpoint, self.drop_setpoint_since = stored, now.isoformat()
        try:
            samples = [
                (datetime.fromisoformat(at), float(value), None if wanted is None else float(wanted))
                for at, value, wanted in self.drop_samples
            ]
            samples = [sample for sample in samples if now - 2 * DROP_WINDOW <= sample[0] < now]
        except (TypeError, ValueError):
            samples = []  # stored by another version
        recent = [sample for sample in samples if sample[0] >= now - DROP_WINDOW]
        before = [value for at, value, _ in samples if at < now - DROP_WINDOW]
        if setpoint is None:
            setpoint = next((wanted for _, _, wanted in reversed(recent) if wanted is not None), None)
        steps = 1
        if setpoint is None and level is not None:
            # a stairwell's sensor may read in whole degrees, where one step is DROP_K while the room
            # crept across it: the fall from its usual level must come in DROP_LEVEL_STEPS readings
            setpoint, steps = level, DROP_LEVEL_STEPS
        values = [value for _, value, _ in recent] + [temperature]
        if (
            recent
            and before
            and outdoor is not None
            and setpoint is not None
            and temperature - outdoor >= DROP_MIN_DIFFERENCE
            and (top := min(max(value for _, value, _ in recent), min(before))) - temperature >= DROP_K
            # readings that each fell below all before them: a sensor flapping across one boundary
            # (21.1, 20.1, 21.1, 20.1) is one step
            and (steps == 1 or sum(value < min(values[:index]) for index, value in enumerate(values) if index) >= steps)
        ):
            cap = setpoint
            try:
                steady = now - datetime.fromisoformat(self.drop_setpoint_since) >= OFFSET_STEADY  # type: ignore[arg-type]
            except (TypeError, ValueError):
                steady = False
            if steady and stored is not None:  # not with the setpoint before: it may have changed meanwhile
                cap += self.setpoint_offset(now) or 0.0
            if min(top, cap) - temperature >= DROP_K:
                self.drop_until = (now + DROP_HOLD).isoformat()
        self.drop_samples = [[at.isoformat(), value, wanted] for at, value, wanted in samples] + [
            [now.isoformat(), temperature, stored]
        ]
        return self.drop_open(now)

    def track_offset(
        self,
        now: datetime,
        temperature: float | None,
        setpoint: float | None,
        night: bool,
        paused: bool = False,
    ) -> None:
        """One sample an hour of how much warmer than its setpoint the room is (setpoint_offset).

        Not at night and only once the setpoint has stood for COMFORT_STEADY. An open window, or a
        setpoint missing or below DROP_SETPOINT_MIN (off, the thermostat's window mode), starts the
        wait again.
        """
        if paused or setpoint is None or setpoint < DROP_SETPOINT_MIN:
            self.offset_setpoint = self.offset_changed = None
            return
        try:
            changed = abs(setpoint - float(self.offset_setpoint)) > SETPOINT_CHANGE  # type: ignore[arg-type]
            steady = now - datetime.fromisoformat(self.offset_changed) >= COMFORT_STEADY  # type: ignore[arg-type]
        except (TypeError, ValueError):
            changed = True  # none yet, or stored by another version
        if changed:
            self.offset_setpoint, self.offset_changed = setpoint, now.isoformat()
            return
        if night or temperature is None or not steady:
            return
        hour = now.replace(minute=0, second=0, microsecond=0)
        try:
            if self.offset_samples[-1][0] == hour.isoformat():
                return  # this hour's sample is taken
        except (IndexError, KeyError, TypeError):
            pass
        try:
            samples = [(datetime.fromisoformat(at), float(value)) for at, value in self.offset_samples]
            samples = [sample for sample in samples if now - OFFSET_DAYS <= sample[0] <= now]
        except (TypeError, ValueError):
            samples = []  # stored by another version
        if not samples or samples[-1][0] < hour:
            samples.append((hour, round(temperature - setpoint, 2)))
            self.offset_samples = [[at.isoformat(), value] for at, value in samples]

    def track_level(self, now: datetime, temperature: float | None, night: bool, paused: bool = False) -> None:
        """One sample an hour of the temperature of a room without a thermostat or kept unheated
        (typical_level).

        Not at night (the house's setback) and not with a window open (contact or drop).
        """
        if paused or night or temperature is None:
            return
        hour = now.replace(minute=0, second=0, microsecond=0)
        try:
            samples = [(datetime.fromisoformat(at), float(value)) for at, value in self.level_samples]
            samples = [sample for sample in samples if now - OFFSET_DAYS <= sample[0] <= now]
        except (TypeError, ValueError):
            samples = []  # stored by another version
        if not samples or samples[-1][0] < hour:
            samples.append((hour, round(temperature, 2)))
        self.level_samples = [[at.isoformat(), value] for at, value in samples]

    def shift_level(self, delta: timedelta) -> None:
        """Move the level samples later by delta (HouseLearner.hold_levels)."""
        try:
            self.level_samples = [[(datetime.fromisoformat(at) + delta).isoformat(), float(value)] for at, value in self.level_samples]
        except (TypeError, ValueError):
            self.level_samples = []  # stored by another version

    def level_count(self, now: datetime) -> int:
        """The samples of the last OFFSET_DAYS typical_level has (it needs OFFSET_MIN_SAMPLES)."""
        try:
            return sum(1 for at, _ in self.level_samples if now - OFFSET_DAYS <= datetime.fromisoformat(at) <= now)
        except (TypeError, ValueError):
            return 0  # stored by another version

    def typical_level(self, now: datetime) -> float | None:
        """How warm a room without a thermostat (or kept unheated) usually is: the lower quartile of the samples of the
        last OFFSET_DAYS (track_level); None with fewer than OFFSET_MIN_SAMPLES. The lower quartile,
        as for setpoint_offset: hours of sun or a warm neighbour do not raise it."""
        try:
            values = [
                float(value) for at, value in self.level_samples if now - OFFSET_DAYS <= datetime.fromisoformat(at) <= now
            ]
        except (TypeError, ValueError):
            return None
        if len(values) < OFFSET_MIN_SAMPLES:
            return None
        return quantiles(values, n=4, method="inclusive")[0]

    def setpoint_offset(self, now: datetime) -> float | None:
        """How much warmer than its setpoint the room is kept: the lower quartile of the samples of the
        last OFFSET_DAYS (track_offset), between 0 and OFFSET_MAX; None with fewer than OFFSET_MIN_SAMPLES."""
        try:
            values = [
                float(value) for at, value in self.offset_samples if now - OFFSET_DAYS <= datetime.fromisoformat(at) <= now
            ]
        except (TypeError, ValueError):
            return None
        if len(values) < OFFSET_MIN_SAMPLES:
            return None
        return min(max(quantiles(values, n=4, method="inclusive")[0], 0.0), OFFSET_MAX)

    def drop_open(self, now: datetime) -> bool:
        """A window is open by the room temperature (detect_drop)."""
        try:
            return self.drop_until is not None and now < datetime.fromisoformat(self.drop_until)
        except (TypeError, ValueError):
            return False

    def update(
        self,
        now: datetime,
        temperature: float | None,
        setpoint: float | None,
        raw_demand: float | None,
        outdoor: float | None,
        night: bool,
        paused: bool = False,
        margin: float = DEFAULT_SETPOINT_MARGIN,
        extra: bool = False,
        how: str = "own",
    ) -> None:
        """paused: a window or door is open, so nothing the room does now says anything about the house.

        extra: a stove or a shower heats the room: its temperature says nothing about the heating or the
        house. how: who heats it up (add_heat_up).

        margin: within this many K below the setpoint the room has reached it.
        """
        if paused:
            self.cooling = None
            self.heating = None
            self.cold_since = None
            self.valve_open_at = None
            return
        if raw_demand is not None:
            self.demand = _blend(self.demand, raw_demand, DEMAND_SMOOTHING)
            if raw_demand > 1.0:
                self.valve_open_at = now.isoformat()
        if temperature is None:
            return
        cold = setpoint is not None and temperature < setpoint - margin
        if not cold:
            self.cold_since = None
        elif self.cold_since is None:
            self.cold_since = now.isoformat()
        if extra:
            self.cooling = self.heating = None
            return
        self._update_cooling(now, temperature, setpoint, raw_demand, outdoor, night, margin)
        self._update_heating(now, temperature, setpoint, raw_demand, margin, outdoor, how)

    def track_comfort(
        self,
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
        """Comfort and the predictions of one sample (comfort.track). tau: the learnt time constant, None until learnt;
        spread: how far the room's temperature sensors are apart now (K), None with fewer than two, spread_ids: its
        configured temperature sensors; heated_elsewhere: another room's valve is open now."""
        comfort.track(
            self.comfort,
            now,
            temperature,
            target,
            margin,
            window=window,
            extra=extra,
            heating_off=heating_off,
            outdoor=outdoor,
            demand=demand,
            tau=tau,
            spread=spread,
            spread_ids=spread_ids,
            heated_elsewhere=heated_elsewhere,
        )

    def update_humidity(
        self,
        now: datetime,
        temperature: float | None,
        humidity: float | None,
        outdoor: float | None,
        paused: bool = False,
    ) -> None:
        """The day's mean of the room's humidity and temperatures, for the mould risk.

        An exponential mean over about MEAN_HOURS: a shower or a meal lifts it a little, a humid
        day a lot. A sample with a window open is outdoor air, not the room's; a gap (a restart, a
        sensor away) counts as at most an hour.
        """
        if paused or temperature is None or outdoor is None or humidity is None or not plausible_humidity(humidity):
            return
        vapour = vapour_pressure(temperature, humidity)
        last = _time(self.humidity_at)
        self.humidity_at = now.isoformat()
        if (
            last is None
            or None in (self.vapour_pressure, self.humidity_temperature, self.humidity_outdoor)
            or (now - last).total_seconds() / 3600 > MEAN_HOURS
        ):
            self.vapour_pressure, self.humidity_temperature, self.humidity_outdoor = vapour, temperature, outdoor
            self.humidity_hours = 0.0
            return
        hours = min(max((now - last).total_seconds() / 3600, 0.0), 1.0)
        weight = hours / MEAN_HOURS
        self.vapour_pressure = _blend(self.vapour_pressure, vapour, weight)
        self.humidity_temperature = _blend(self.humidity_temperature, temperature, weight)
        self.humidity_outdoor = _blend(self.humidity_outdoor, outdoor, weight)
        self.humidity_hours = min(self.humidity_hours + hours, MEAN_HOURS)

    def humidity_mean(self, now: datetime, max_age_hours: float = MAX_AGE_HOURS) -> tuple[float, float, float] | None:
        """The day's (vapour pressure, room temperature, outdoor temperature), once it holds MIN_HOURS.

        Only when its last sample is at most max_age_hours old: the risk now needs a current one,
        the night may use one up to a day old.
        """
        last = _time(self.humidity_at)
        if (
            last is None
            or self.humidity_hours < MIN_HOURS - 1e-6  # 72 samples of 5 minutes sum to a hair under 6 h
            or (now - last).total_seconds() / 3600 > max_age_hours
            or self.vapour_pressure is None
            or self.humidity_temperature is None
            or self.humidity_outdoor is None
        ):
            return None
        return self.vapour_pressure, self.humidity_temperature, self.humidity_outdoor

    def cold_minutes(self, now: datetime) -> float:
        since = _time(self.cold_since)
        return (now - since).total_seconds() / 60 if since else 0.0

    def _update_cooling(
        self,
        now: datetime,
        temperature: float,
        setpoint: float | None,
        raw_demand: float | None,
        outdoor: float | None,
        night: bool,
        margin: float = DEFAULT_SETPOINT_MARGIN,
    ) -> None:
        # only while the setpoint lets the room cool (above it by more than the margin): a room
        # held at its setpoint is heated on and off and would look far better insulated than it
        # is. Only at night: sun and cooking would do the same
        idle = (
            raw_demand is not None
            and raw_demand <= 1.0
            and setpoint is not None
            and temperature > setpoint + margin
        )
        if not (idle and night and outdoor is not None):
            self._finish_cooling()
            return
        episode = self.cooling
        if episode is None:
            self.cooling = {
                "start": now.isoformat(),
                "t0": None,
                "temp0": None,
                "outdoor_sum": 0.0,
                "outdoor_count": 0,
            }
            if (opened := _time(self.valve_open_at)) is not None and now - opened <= VALVE_CLOSED_WITHIN:
                # every sample (hours, °C, outdoor °C) from the moment the valve closed: the first
                # hour holds the fast stage. An episode that starts later (the night starts, a
                # window closes, a long night goes on) has no fast stage to fit.
                self.cooling["curve"] = [[0.0, round(temperature, 2), round(outdoor, 2)]]
            return
        if episode.get("dropped"):
            # the room warmed up in this episode: nothing is learnt until it ends
            return
        start = _time(episode["start"])
        if start is None or (now - start).total_seconds() / 3600 > COOLING_MAX_HOURS:
            self._finish_cooling()
            return
        hours = (now - start).total_seconds() / 3600
        # an episode stored before curves were recorded gets none: it would not start at hour 0
        if "curve" in episode:
            episode["curve"].append([round(hours, 4), round(temperature, 2), round(outdoor, 2)])
        if episode["t0"] is None:
            if hours >= COOLING_SETTLE_HOURS:
                episode["t0"] = now.isoformat()
                episode["temp0"] = temperature
                episode["low"] = round(temperature, 2)
            return
        # a rise is only judged after the settling time: the radiator's after-heat can still lift
        # the sensor right after the setpoint drops
        low = episode.get("low", round(episode["temp0"], 2))
        if round(temperature - low, 2) > COOLING_MAX_RISE:
            self.cooling = {"start": episode["start"], "dropped": True}
            return
        episode["low"] = min(low, round(temperature, 2))
        # the single time constant uses the outdoor mean after the settling time
        episode["outdoor_sum"] += outdoor
        episode["outdoor_count"] += 1
        episode["t1"] = now.isoformat()
        episode["temp1"] = temperature

    def _finish_cooling(self) -> None:
        episode, self.cooling = self.cooling, None
        if not episode:
            return
        self._learn_curve(episode)
        if episode.get("t1") is None or not episode.get("outdoor_count"):
            return
        hours = (datetime.fromisoformat(episode["t1"]) - datetime.fromisoformat(episode["t0"])).total_seconds() / 3600
        temp0, temp1 = episode["temp0"], episode["temp1"]
        outdoor = episode["outdoor_sum"] / episode["outdoor_count"]
        if hours < COOLING_MIN_HOURS or temp0 - temp1 < COOLING_MIN_DROP or temp0 - outdoor < COOLING_MIN_ABOVE_OUTDOOR:
            return
        tau = cooling_time_constant(temp0, temp1, outdoor, hours)
        if tau is None or not TIME_CONSTANT_RANGE[0] <= tau <= TIME_CONSTANT_RANGE[1]:
            return
        self.time_constant = _blend(self.time_constant, tau, LEARN_SMOOTHING)
        self.time_constant_samples += 1

    def _learn_curve(self, episode: dict[str, Any]) -> None:
        """The fast drop and, when enough of it was seen, the slow time constant of one episode."""
        points = [point for point in episode.get("curve") or [] if len(point) == 3]
        if not points or points[0][0] != 0.0 or points[-1][0] < COOLING_MIN_HOURS:
            return
        curve = [(float(hours), float(temp)) for hours, temp, _ in points]
        outdoor = sum(float(point[2]) for point in points) / len(points)
        if curve[0][1] - curve[-1][1] < COOLING_MIN_DROP or curve[0][1] - outdoor < COOLING_MIN_ABOVE_OUTDOOR:
            return
        fit = fit_cooling_curve(curve, outdoor)
        if fit is None or fit.fast_drop > MAX_FAST_DROP:
            return
        self.fast_drop = _blend(self.fast_drop, fit.fast_drop, LEARN_SMOOTHING)
        self.fast_drop_ratio = _blend(self.fast_drop_ratio, fit.fast_drop / (curve[0][1] - outdoor), LEARN_SMOOTHING)
        self.fast_time_constant = _blend(self.fast_time_constant, fit.fast_time_constant, LEARN_SMOOTHING)
        self.curve_samples += 1
        if fit.slow_time_constant is not None:
            self.slow_time_constant = _blend(self.slow_time_constant, fit.slow_time_constant, LEARN_SMOOTHING)
            self.slow_time_constant_samples += 1

    def _update_heating(
        self,
        now: datetime,
        temperature: float,
        setpoint: float | None,
        raw_demand: float | None,
        margin: float = DEFAULT_SETPOINT_MARGIN,
        outdoor: float | None = None,
        how: str = "own",
    ) -> None:
        heating = (
            raw_demand is not None
            and raw_demand >= HEATING_MIN_DEMAND
            and setpoint is not None
            and temperature < setpoint - margin
        )
        if heating:
            if self.heating is None:
                self.heating = {"start": now.isoformat(), "temp0": temperature}
            seen = parse(self.heating.get("seen"))
            if seen is None or now - seen > SAMPLE_GAP:
                self.heating.pop("mark", None)  # what the room did meanwhile is not known
            self.heating["seen"] = now.isoformat()
            if temperature >= self.heating.get("mark", float("-inf")) + PROGRESS_RISE:
                self.heating.update(mark=temperature, mark_at=now.isoformat())
            return
        episode, self.heating = self.heating, None
        if not episode:
            return
        # the sample that ends the episode is the one that reached the setpoint
        hours = (now - datetime.fromisoformat(episode["start"])).total_seconds() / 3600
        rise = temperature - episode["temp0"]
        if hours < HEATING_MIN_HOURS or rise < HEATING_MIN_RISE:
            return
        rate = rise / hours
        if HEAT_UP_RATE_RANGE[0] <= rate <= HEAT_UP_RATE_RANGE[1]:
            self.heat_up_rate = _blend(self.heat_up_rate, rate, LEARN_SMOOTHING)
            self.heat_up_rate_samples += 1
            self.heat_ups = add_heat_up(self.heat_ups, now, rate, outdoor, how)

    def to_dict(self) -> dict[str, Any]:
        return {
            "demand": self.demand,
            "cold_since": self.cold_since,
            "cooling": self.cooling,
            "heating": self.heating,
            "time_constant": self.time_constant,
            "time_constant_samples": self.time_constant_samples,
            "heat_up_rate": self.heat_up_rate,
            "heat_up_rate_samples": self.heat_up_rate_samples,
            "fast_drop": self.fast_drop,
            "fast_time_constant": self.fast_time_constant,
            "fast_drop_ratio": self.fast_drop_ratio,
            "curve_samples": self.curve_samples,
            "slow_time_constant": self.slow_time_constant,
            "slow_time_constant_samples": self.slow_time_constant_samples,
            "valve_open_at": self.valve_open_at,
            "vapour_pressure": self.vapour_pressure,
            "humidity_temperature": self.humidity_temperature,
            "humidity_outdoor": self.humidity_outdoor,
            "humidity_hours": self.humidity_hours,
            "humidity_at": self.humidity_at,
            "drop_samples": self.drop_samples,
            "drop_sources": self.drop_sources,
            "drop_until": self.drop_until,
            "drop_setpoint": self.drop_setpoint,
            "drop_setpoint_since": self.drop_setpoint_since,
            "offset_samples": self.offset_samples,
            "offset_setpoint": self.offset_setpoint,
            "offset_changed": self.offset_changed,
            "level_samples": self.level_samples,
            "unheated_since": self.unheated_since,
            "day_setpoint": self.day_setpoint,
            "day_setpoint_at": self.day_setpoint_at,
            "valve": self.valve,
            "extra": self.extra,
            "heater_at": self.heater_at,
            "heat_ups": self.heat_ups,
            "lowering": self.lowering,
            "comfort": self.comfort,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RoomLearner:
        known = {key: data[key] for key in cls().to_dict() if key in data and key != "comfort"}
        room = cls(**known)
        # damaged comfort data starts afresh (comfort.load), never as a value
        room.comfort = comfort.load(data.get("comfort"))
        return room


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
    # the nights recorded (nights.py)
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
