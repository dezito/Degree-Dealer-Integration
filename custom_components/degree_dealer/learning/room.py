"""What is learnt about one room: its valve, cooling, heat-up, usual level, humidity and open windows."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from statistics import quantiles
from typing import Any

from .. import comfort
from ..health import EXTRA_HOLD, PROGRESS_RISE, PROGRESS_WAIT, SAMPLE_GAP, VALVE_CLOSED, add_heat_up, extra_heat, parse, watch_valve
from ..model import cooling_time_constant, fit_cooling_curve
from ..mould import MAX_AGE_HOURS, MEAN_HOURS, MIN_HOURS, plausible_humidity, vapour_pressure
from ..savings import LOWERED, Lowering, track_lowering

DEMAND_SMOOTHING = 0.3  # weight of a new valve demand sample (one per update)
LEARN_SMOOTHING = 0.2  # weight of a new time constant / heat-up rate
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

HEATING_MIN_DEMAND = 50.0  # %
HEATING_MIN_HOURS = 0.5
HEATING_MIN_RISE = 0.3  # K
HEAT_UP_RATE_RANGE = (0.05, 10.0)  # K/h

# a room within this margin below its setpoint has reached it (the user can change it)
DEFAULT_SETPOINT_MARGIN = 0.3  # K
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
# a room whose thermostat has been off or at a setpoint below DROP_SETPOINT_MIN for this long is
# kept unheated (a guest room at frost, a thermostat switched off): it counts from how warm it
# usually is, as a room without a thermostat (RoomLearner.kept_unheated). Its offset to the
# setpoint is not learnt: the neighbours heat it, not its thermostat. A thermostat's own window
# mode is over sooner
UNHEATED_STEADY = timedelta(hours=3)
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

# a room's day setpoint stands in for the window mode of an open window or a thermostat that does
# not answer for this long (RoomLearner.day_value): an airing or a dropped radio link
DAY_SETPOINT_KEEP = timedelta(hours=1)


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
