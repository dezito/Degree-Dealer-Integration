"""Pure logic of the thermostat control: each room's target and what is sent to its thermostats.

Two temperatures are kept apart. The *target* is what the room should be (the weekly plan, the
night setback, away, holiday or a change by hand). The *setpoint* is what the thermostat is told, so
that the room gets there: the target plus the offset the room regulation has learnt. The house model
learns from the target only; the offset would read as a warmer comfort or a shallower night.
Everything is in °C.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timedelta
import math
from typing import TYPE_CHECKING, Any

from .valves import ValveState

if TYPE_CHECKING:
    from .weekly import Level

MODE_AUTO = "auto"
MODE_HOME = "home"
MODE_AWAY = "away"
MODE_HOLIDAY = "holiday"
HOUSE_MODES = (MODE_AUTO, MODE_HOME, MODE_AWAY, MODE_HOLIDAY)

RECOVERY_DIRECT = "direct"
RECOVERY_STEPS = "steps"
RECOVERY_MODES = (RECOVERY_STEPS, RECOVERY_DIRECT)

# how long a change by hand holds
OVERRIDE_CHANGE = "next_change"
OVERRIDE_HOURS = "hours"
OVERRIDE_KEEP = "until_resumed"
OVERRIDE_MODES = (OVERRIDE_CHANGE, OVERRIDE_HOURS, OVERRIDE_KEEP)
# plans (the first part of Plan.key) with nobody to heat for, or no heating: a change by hand from before waits while they last
HOUSE_REASONS = ("away", "room_away", "holiday", "summer", "off")

FROST = 7.0  # °C sent while a window is open or the room is switched off
TARGET_MIN, TARGET_MAX = 5.0, 30.0

# heat-up in steps: the next step once the room is this close to the last one, or after this long
STEP = 0.5  # K
STEP_REACHED = 0.2  # K
STEP_MAX_TIME = timedelta(minutes=30)

# room regulation: a slow integral of the room's error, and a small direct part
KI = 0.4  # K per K·h
KP = 0.8  # K per K
OFFSET_LIMIT = 3.0  # K
REGULATE_AFTER = timedelta(hours=1)  # the target has stood this long: not a setback or a recovery
REGULATE_WITHIN = 1.5  # K: further off is a room heating up, cooling down or starved
DEADBAND = 0.1  # K
MAX_TICK_HOURS = 0.25  # a gap (Home Assistant stopped) counts as at most this
DEMAND_OPEN, DEMAND_CLOSED = 95.0, 5.0  # %: the valve cannot open or close further

# writing
REGULATION_INTERVAL = timedelta(minutes=15)  # at most one regulating write per thermostat in this time
RESEND_AFTER = timedelta(minutes=10)
MIN_CHANGE = 0.3  # a regulating write moves the setpoint at least this much (thermostats with 0.1 steps)
MAX_TRIES = 3  # then the thermostat is reported, and only tried again every RETRY_AFTER
RETRY_AFTER = timedelta(hours=1)
HAND_BACK_KEEP = timedelta(days=1)  # a hand-back that does not succeed is given up after this

AWAY_DELAY = timedelta(minutes=30)
# after a holiday's end the house counts as home this long, though nobody has arrived yet
ARRIVAL_GRACE = timedelta(hours=12)
# a presence entity that has not answered for this long no longer keeps the house away
PRESENCE_SILENT = timedelta(hours=6)
FLOOR_KEEP = timedelta(hours=6)  # a mould limit that cannot be worked out now stays this long
# after a thermostat has taken a setpoint its integration may show an old one for a moment (polling)
SETTLE = timedelta(minutes=2)
FROST_LATE = timedelta(hours=1)  # FROST shown this long after it was sent is Degree Dealer's own, taken late
HOLIDAY_LEAD_MAX = 48.0  # h


def _parse(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None


def _load(cls: type, data: Any) -> Any:
    """A dataclass from stored data: unknown fields (another version's) are left out."""
    known = {item.name for item in fields(cls)}
    return cls(**{key: value for key, value in data.items() if key in known}) if isinstance(data, dict) else cls()


@dataclass
class ThermostatState:
    """What was last sent to one thermostat."""

    sent: float | None = None
    # the room's target it was sent for (°C): another one is sent at once, the regulation's moves seldom
    target: float | None = None
    sent_at: str | None = None
    # the thermostat has shown what was sent: another value after that is a change by hand
    confirmed: bool = False
    confirmed_at: str | None = None
    frost_at: str | None = None
    # sent for a window its contact no longer tells about, not as the room's target: a change from it is the
    # temperature wished for, and the target is sent at once when the window is closed
    held: bool = False
    # what it may still show until it has taken what was sent: the setpoints before it
    pending: list[float] = field(default_factory=list)
    tries: int = 0
    # what was asked for when it settled on another value (it holds whole degrees): not asked for again
    asked: float | None = None
    # how many times FROST was replaced again, taken late (FROST_LATE)
    frost_tries: int = 0
    # the last setpoint sent opened the valve for its exercise: whatever it shows now is no wish
    exercise: bool = False
    # that setpoint and when it was sent: a sleeping thermostat may take it long after it was over
    opened: float | None = None
    opened_at: str | None = None

    @property
    def rejecting(self) -> bool:
        return self.tries >= MAX_TRIES and not self.confirmed


@dataclass
class HandBack:
    """A thermostat no longer controlled that has not got the day temperature yet."""

    temperature: float  # °C
    since: str
    # what it may still show: another setpoint means somebody has set it meanwhile
    shown: list[float] = field(default_factory=list)
    on_the_way: bool = False  # it had not taken the last setpoint sent
    tries: int = 0
    tried_at: str | None = None
    sent: bool = False  # the last call went through; the thermostat may still have missed it

    @classmethod
    def from_dict(cls, data: Any) -> HandBack | None:
        if not isinstance(data, dict) or not isinstance(data.get("temperature"), (int, float)) or not data.get("since"):
            return None
        item: HandBack = _load(cls, data)
        return item

    def due(self, now: datetime) -> bool:
        tried = _parse(self.tried_at)
        wait = RETRY_AFTER if self.tries >= MAX_TRIES else RESEND_AFTER if self.sent else SETTLE
        return tried is None or now - tried >= wait

    def expired(self, now: datetime) -> bool:
        since = _parse(self.since)
        return since is None or now - since > HAND_BACK_KEEP


@dataclass
class RoomControl:
    """One room's settings and running state (stored)."""

    # K from the weekly plan's temperatures; None until the room's own temperature is known
    offset: float | None = None
    # the room's day temperature now (the plan's with the offset): what its thermostats are handed back at
    comfort: float | None = None
    enabled: bool = True
    # a change by hand holds while the plan's key is the same (Plan.key)
    override: float | None = None
    override_key: str | None = None
    override_at: str | None = None
    # its own end (the action hold_temperature); None: as chosen for changes by hand
    override_until: str | None = None
    # extra heat for a while: goes before the plan and a change by hand
    boost: float | None = None
    boost_until: str | None = None
    # the change of the weekly plan that is acted on ahead of time (weekly.act_ahead), and which way
    ahead: str | None = None
    ahead_at: str | None = None
    # the valve exercise (automation.exercise)
    exercise_since: str | None = None
    exercised_at: str | None = None
    # the mould limit in use, in whole steps (hold_floor)
    floor: float | None = None
    floor_at: str | None = None
    target: float | None = None
    target_since: str | None = None
    step: float | None = None
    step_at: str | None = None
    integral: float = 0.0
    regulated_at: str | None = None
    paused_at: str | None = None  # the regulation's last pause (a window)
    thermostats: dict[str, ThermostatState] = field(default_factory=dict)
    # K below the target each thermostat is set while an extra heat source heats the room (heat_source.hold_back)
    backup: dict[str, float] = field(default_factory=dict)
    # the changes by hand: [ISO time, °C] (health.suggest)
    manual: list[list[Any]] = field(default_factory=list)
    # the room's own presence entities say nobody is in it (presence_state); stored, so a restart keeps it
    room_away: bool = False
    room_silent_since: str | None = None
    # the valves set directly (valves.py): what was sent to each, the opening the room needs at its target (%), whether they are
    # set now, the opening, why not, and those that did not keep it
    valves: dict[str, ValveState] = field(default_factory=dict)
    valve_integral: float | None = None
    valve_at: str | None = None
    valve_driven: bool = False
    valve_opening: float | None = None
    valve_reason: str | None = None
    valve_failed_at: str | None = None
    valve_failed: list[str] = field(default_factory=list)

    @property
    def usual(self) -> float | None:
        """What the room would have without the plan's lower temperatures (savings.py): its day temperature, or a
        lower one somebody chose by hand."""
        return self.comfort if self.comfort is None or self.override is None else min(self.comfort, self.override)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Any) -> RoomControl:
        room: RoomControl = _load(cls, data)
        stored = room.thermostats if isinstance(room.thermostats, dict) else {}
        room.thermostats = {entity_id: _load(ThermostatState, item) for entity_id, item in stored.items()}
        valves = room.valves if isinstance(room.valves, dict) else {}
        room.valves = {entity_id: _load(ValveState, item) for entity_id, item in valves.items()}
        return room


@dataclass(frozen=True, slots=True)
class Night:
    """The night now running: its depth (0 without a fixed setback) and when heating starts."""

    start: datetime
    end: datetime
    depth: float = 0.0
    recovery_start: datetime | None = None
    # the plan's night temperature, before the room's offset: never set back below it
    temperature: float | None = None


@dataclass(frozen=True, slots=True)
class Plan:
    """A room's planned target, and which part of the plan it comes from."""

    target: float
    reason: str
    # a change by hand lasts until this changes
    key: str
    recovering: bool = False


MANUAL_KEEP = 60


def note_manual(room: RoomControl, now: datetime, target: float, reason: str) -> None:
    """Remember a change by hand while somebody lives in the house as planned, outside the night: the
    weekly plan waits until the night ends, so it could not make the change."""
    if reason not in ("away", "room_away", "cold_snap", "holiday", "off", "night", "recovery", "night_no_setback"):
        room.manual = [*room.manual, [now.isoformat(), round(target, 2)]][-MANUAL_KEEP:]


def clamp(value: float, low: float, high: float) -> float:
    return min(max(value, low), high)


def set_override(room: RoomControl, now: datetime, target: float, key: str | None) -> None:
    """A change by hand: it ends a boost too."""
    room.override, room.override_key, room.override_at = clamp(target, TARGET_MIN, TARGET_MAX), key, now.isoformat()
    room.override_until = None
    room.boost = room.boost_until = None


def clear_override(room: RoomControl) -> None:
    room.override = room.override_key = room.override_at = room.override_until = None
    room.boost = room.boost_until = None


def hold_override(room: RoomControl, plan: Plan, now: datetime, mode: str, hours: float, empty: bool = False) -> float | None:
    """The temperature set by hand while it holds: until the plan's next change, for some hours or until the
    plan is chosen again, or its own end (hold_temperature). The longer ones wait while the plan is for the whole house (nobody home).
    empty: nobody is home; one with its own end waits then also when it was set meanwhile, as an automation may do it every day."""
    if room.override is None:
        return None
    if room.override_key is None:
        room.override_key = plan.key  # just set: until this plan's next change
    if room.override_at is None:
        room.override_at = now.isoformat()
    if room.override_until is not None:
        until = _parse(room.override_until)
        ended = until is None or now >= until
    elif mode == OVERRIDE_CHANGE:
        ended = room.override_key != plan.key
    else:
        since = _parse(room.override_at)
        ended = mode == OVERRIDE_HOURS and (since is None or now - since >= timedelta(hours=hours))
    if ended:
        room.override = room.override_key = room.override_at = room.override_until = None
        return None
    if empty and room.override_until is not None:
        return None
    # set while the heating rested or nobody was home: meant for then
    now_for = plan.key.partition(":")[0]
    if room.override_key.partition(":")[0] != now_for and now_for in HOUSE_REASONS:
        return None
    return room.override


def hold_boost(room: RoomControl, now: datetime) -> float | None:
    """The boost's temperature while it lasts."""
    until = _parse(room.boost_until)
    if room.boost is None or until is None or now >= until or not room.enabled:
        room.boost = room.boost_until = None
    return room.boost


def plan_temperature(room: RoomControl, level: Level, floor: float | None, cold: float | None = None) -> float:
    """The weekly plan's temperature in this room; the away one never below the mould limit, and during a
    cold spell (cold: the cold snap's setback, K) not further below that day's own temperature."""
    offset = room.offset or 0.0
    day, temperature = (clamp(value + offset, TARGET_MIN, TARGET_MAX) for value in (level.day, level.temperature))
    if level.away and floor is not None:
        temperature = max(temperature, min(floor, day))
    if level.away and cold is not None:
        temperature = max(temperature, day - cold)
    return temperature


def hold_floor(room: RoomControl, floor: float | None, now: datetime, keep: bool = False) -> float | None:
    """The mould limit rounded up to a step. Up at once, down only when it is clearly lower: it is worked
    out anew every 5 minutes, and each small move would be a new target written to the thermostats. keep: a night is running, whose
    limit must not go away with a sensor."""
    if floor is None:
        known = _parse(room.floor_at)
        if known is None or (now - known > FLOOR_KEEP and not keep):
            room.floor = None
        return room.floor
    room.floor_at = now.isoformat()
    if room.floor is None or floor > room.floor or floor < room.floor - 1.5 * STEP:
        room.floor = math.ceil(round(floor / STEP, 3)) * STEP
    return room.floor


def plan_room(
    room: RoomControl,
    now: datetime,
    level: Level,
    night: Night | None,
    away: float | None,
    away_reason: str,
    floor: float | None,
    min_room: float,
    ahead: tuple[Level, str] | None = None,
    summer: bool = False,
    morning: Level | None = None,
    cold: float | None = None,
) -> Plan:
    """The target the plan gives a room now.

    level: what the weekly plan gives now; in the night the evening's day temperature. morning:
    what it gives when the night ends. away: the room's temperature while nobody is home, else None.
    floor: the lowest temperature without mould. ahead: what the weekly plan gives next, and why it is
    used before its time. summer: the heating is stopped.
    The night sets back from what the evening had, so its economics and its start of heating are the
    ones that were worked out. cold: during a cold spell the most an away period (weekly or presence) is lowered, K;
    None without one (and during a holiday).
    """
    if not room.enabled:
        return Plan(FROST, "off", "off")
    if summer:
        # a change by hand ends with the plan's next change, as at any other time
        return Plan(FROST, "summer", f"summer:{_day_key(level) if night is None else night.start.isoformat()}")
    plain = plan_temperature(room, level, floor)
    base = plan_temperature(room, level, floor, cold)
    cold_raised = base > plain + 1e-9
    setback = night is not None and night.depth > 0 and night.recovery_start is not None
    night_low = base
    if setback:
        # the depth was fixed for the rooms' setpoints then: never below the plan's night temperature, the
        # lowest room temperature or the mould limit; a room already kept lower is not set back further
        limits = [min_room, base - night.depth]
        if floor is not None:
            limits.append(floor)
        if night.temperature is not None:
            limits.append(night.temperature + (room.offset or 0.0))
        night_low = min(base, max(limits))
    lowered = night_low if setback and now < night.recovery_start else base
    if away is not None:
        # never warmer than the plan with somebody home, the night's setback included; a cold spell keeps it
        # within the setback of the day temperature
        reason = away_reason
        if cold is not None and away < (kept := clamp(level.day + (room.offset or 0.0), TARGET_MIN, TARGET_MAX) - cold):
            away, reason = kept, "cold_snap"
        return Plan(min(lowered, max(away, floor) if floor is not None else away), reason, away_reason)
    if ahead is not None:
        # the key of what comes next: a change by hand now lasts through the change itself
        following, reason = ahead
        return Plan(plan_temperature(room, following, floor, cold), reason, _day_key(following), recovering=reason == "preheat")
    if night is not None:
        key = f"night:{night.start.isoformat()}"
        if not setback:
            return Plan(base, "night_no_setback", key)
        if now < night.recovery_start:
            return Plan(lowered, "night", key)
        # to what the morning is meant to be, which may be more or less than the evening had, but not below the night's
        wanted = base if morning is None else max(night_low, plan_temperature(room, morning, floor, cold))
        return Plan(wanted, "recovery", key, recovering=True)
    if cold_raised:
        return Plan(base, "cold_snap", _day_key(level))
    return Plan(base, "away_period" if level.away else "day", _day_key(level))


def _day_key(level: Level) -> str:
    return "day:away" if level.away else "day"


def step_up(room: RoomControl, plan: Plan, now: datetime, temperature: float | None, steps: bool) -> float:
    """The target while heating up after the night: the planned one at once, or half a degree at a
    time as the room follows, so the valves do not all open fully and lift the return. The night's
    end always gets the full target: plan.recovering is false then."""
    if not steps or not plan.recovering:
        room.step = room.step_at = None
        return plan.target
    if room.step is None:
        start = room.target if room.target is not None else plan.target
        if temperature is not None:
            # a room that has not cooled to the night's target starts from where it is
            start = max(start, math.floor(temperature / STEP) * STEP)
        room.step, room.step_at = min(start + STEP, plan.target), now.isoformat()
    elif room.step < plan.target:
        since = _parse(room.step_at)
        reached = temperature is not None and temperature >= room.step - STEP_REACHED
        if reached or since is None or now - since >= STEP_MAX_TIME:
            room.step, room.step_at = min(room.step + STEP, plan.target), now.isoformat()
    return min(room.step, plan.target)


def set_target(room: RoomControl, target: float, now: datetime) -> None:
    target = round(clamp(target, TARGET_MIN, TARGET_MAX), 2)
    if room.target is None or abs(target - room.target) > 0.01:
        room.target, room.target_since = target, now.isoformat()


def regulate(
    room: RoomControl, now: datetime, temperature: float | None, demand: float | None, paused: bool
) -> float:
    """The offset between the target and the thermostats' setpoint, from the room's own sensor.

    temperature: None without a sensor besides the thermostats' or while it is not trusted. The
    integral only learns near a target that has stood for a while, and not further than the valve
    can go; a setback, a recovery, an open window and a starved room teach nothing.
    """
    last, room.regulated_at = _parse(room.regulated_at), now.isoformat()
    if temperature is None or room.target is None:
        return room.integral
    error = room.target - temperature
    since = _parse(room.target_since)
    if paused:
        room.paused_at = now.isoformat()
    # after a pause the room recovers, as after a new target
    rested = _parse(room.paused_at)
    steady = since is not None and now - since >= REGULATE_AFTER and (rested is None or now - rested >= REGULATE_AFTER)
    if paused or not steady or abs(error) > REGULATE_WITHIN:
        return room.integral
    stuck = demand is not None and ((error > 0 and demand >= DEMAND_OPEN) or (error < 0 and demand <= DEMAND_CLOSED))
    if last is not None and abs(error) > DEADBAND and not stuck:
        hours = clamp((now - last).total_seconds() / 3600, 0.0, MAX_TICK_HOURS)
        room.integral = round(clamp(room.integral + KI * error * hours, -OFFSET_LIMIT, OFFSET_LIMIT), 4)
    return clamp(room.integral + KP * error, -OFFSET_LIMIT, OFFSET_LIMIT)


def to_step(value: float, step: float, low: float, high: float) -> float:
    """A setpoint the thermostat can hold (all in the thermostat's unit)."""
    return round(clamp(round(value / step) * step, low, high), 2)


@dataclass(frozen=True, slots=True)
class Decision:
    send: bool = False
    manual: bool = False


def changed_by_hand(thermostat: ThermostatState, now: datetime, reported: float, step: float) -> bool:
    """The thermostat shows a setpoint that is neither what was sent nor, while that is on its way, one
    from before it."""
    close = step / 2 + 0.01
    if thermostat.sent is None or abs(reported - thermostat.sent) < close:
        return False
    if thermostat.confirmed:
        taken = _parse(thermostat.confirmed_at)
        settling = taken is not None and now - taken < SETTLE
        return not (settling and any(abs(reported - value) < close for value in thermostat.pending))
    if step <= STEP and abs(reported - thermostat.sent) <= STEP:
        return False  # one that holds coarser steps than it says
    return bool(thermostat.pending) and all(abs(reported - value) >= close for value in thermostat.pending)


def confirm(thermostat: ThermostatState, now: datetime) -> None:
    if not thermostat.confirmed:
        thermostat.confirmed_at = now.isoformat()
    thermostat.confirmed, thermostat.tries = True, 0


def note_reported(thermostat: ThermostatState, now: datetime, reported: float, step: float) -> None:
    """The thermostat has just changed its setpoint: to what was sent, or rounded to its own steps."""
    if thermostat.sent is None or thermostat.confirmed:
        return
    difference = abs(reported - thermostat.sent)
    rounded = step <= STEP and difference <= STEP and all(abs(reported - value) >= step / 2 for value in thermostat.pending)
    if difference < step / 2 + 0.01 or rounded:
        thermostat.asked = thermostat.sent if rounded and difference >= step / 2 + 0.01 else None
        thermostat.sent = reported
        confirm(thermostat, now)


def decide(
    thermostat: ThermostatState, now: datetime, wanted: float, exact: float, reported: float, step: float, planned: bool
) -> Decision:
    """Whether to write to a thermostat now, or whether somebody changed it by hand.

    wanted: the setpoint in the thermostat's steps, exact: before rounding, reported: what the
    thermostat shows. planned: the room's target changed (sent at once); otherwise only the
    regulation moved, which is sent seldom and only for a clear change: thermostats run on
    batteries and some store each setpoint.
    """
    close = step / 2 + 0.01
    sent_at = _parse(thermostat.sent_at)
    waited = now - sent_at if sent_at is not None else RETRY_AFTER
    # it showed this before the last write too: it may not have taken that yet
    stale = not thermostat.confirmed and waited < RESEND_AFTER and any(abs(reported - value) < close for value in thermostat.pending)
    if abs(reported - wanted) < close:
        if thermostat.sent is not None and not thermostat.confirmed and abs(thermostat.sent - wanted) >= close:
            return Decision(send=True)  # another setpoint is on its way to it
        if stale:
            return Decision()
        if thermostat.sent is None or abs(thermostat.sent - wanted) >= close:
            thermostat.sent, thermostat.sent_at = wanted, now.isoformat()
        thermostat.asked = None
        confirm(thermostat, now)
        return Decision()
    if thermostat.sent is None:
        return Decision(send=True)  # taking over
    if not stale:
        note_reported(thermostat, now, reported, step)
        # one that holds coarser steps than it says is asked twice: a lost command looks the same
        nearest = STEP if step <= STEP and thermostat.tries > 1 else STEP / 2 if step < STEP else 0.0
        if not thermostat.confirmed and nearest and waited >= RESEND_AFTER and abs(reported - thermostat.sent) <= nearest + 0.01:
            # rounded back to what it showed before: as close as it gets
            thermostat.asked, thermostat.sent = thermostat.sent, reported
            confirm(thermostat, now)
    if abs(reported - thermostat.sent) < close:
        if thermostat.asked is not None and abs(wanted - thermostat.asked) < close:
            return Decision()  # asked for already: this is what it makes of it
        if planned:
            return Decision(send=True)
        return Decision(send=waited >= REGULATION_INTERVAL and abs(exact - thermostat.sent) >= max(0.75 * step, MIN_CHANGE))
    if changed_by_hand(thermostat, now, reported, step):
        return Decision(manual=True)
    if thermostat.confirmed:
        return Decision()  # settling
    if planned and abs(wanted - thermostat.sent) >= close:
        return Decision(send=True)
    return Decision(send=waited >= (RETRY_AFTER if thermostat.rejecting else RESEND_AFTER))


def mark_sent(thermostat: ThermostatState, now: datetime, setpoint: float, step: float, reported: float | None = None) -> None:
    before = [] if thermostat.confirmed or thermostat.sent is None else [*thermostat.pending, thermostat.sent]
    if reported is not None:
        before = [*(value for value in before if value != reported), reported]
    thermostat.pending = [value for value in dict.fromkeys(before) if abs(value - setpoint) >= step / 2 or value == reported][-6:]
    again = thermostat.sent is not None and abs(thermostat.sent - setpoint) < step / 2
    thermostat.tries = thermostat.tries + 1 if again and not thermostat.confirmed else 1
    thermostat.sent, thermostat.sent_at, thermostat.confirmed, thermostat.asked = setpoint, now.isoformat(), False, None


def is_away(entity_id: str, state: str) -> bool | None:
    """Whether a presence entity says nobody is home; None when it does not answer."""
    if state in ("unknown", "unavailable", ""):
        return None
    if entity_id.startswith("zone."):
        try:
            return float(state) <= 0
        except ValueError:
            return None
    if entity_id.startswith(("person.", "device_tracker.")):
        return state != "home"
    return state in ("off", "not_home")


def presence_state(
    was_away: bool, silent_since: datetime | None, flags: list[bool | None], changed: datetime | None, now: datetime
) -> tuple[bool, datetime | None, bool]:
    """The rule for the house and for a room alike: one at home is enough; away only when every presence
    entity answers away and has been so for AWAY_DELAY; no answer keeps the last state, and for
    PRESENCE_SILENT it counts as home. flags: is_away of each entity (None: no answer); changed: the newest
    change of the answering ones. Returns (away, silent_since, somebody answers home)."""
    if not flags:
        return False, None, False
    gone = False if False in flags else None if None in flags else True
    away = was_away
    if gone is False:
        away = False
    elif gone and changed is not None and now - changed >= AWAY_DELAY:
        away = True
    # no answer, or not gone for long: as it was (a restart must not call the house home or away)
    silent = (silent_since or now) if gone is None else None
    if silent is not None and now - silent >= PRESENCE_SILENT:
        away = False
    return away, silent, gone is False
