"""Controls the heating plant, each part behind a switch of its own that is off by default: the controller's return limit
or highest supply temperature after the advice, and a boiler's relay after the rooms' need.

The plant's limit is changed slowly and seldom: a heating plant answers in hours, and a controller may keep its settings in
flash memory. Nothing is ever left lower than it was with nobody watching: the value from before is given back when
Degree Dealer stops or has no advice. A boiler's relay is left as chosen (boiler_fallback).
"""
from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timedelta
import logging
import math
from typing import TYPE_CHECKING, Any

from homeassistant.const import ATTR_ENTITY_ID, ATTR_UNIT_OF_MEASUREMENT, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util.unit_conversion import TemperatureConverter

from .const import (
    CONF_BOILER,
    CONF_BOILER_CONTROL,
    CONF_BOILER_FALLBACK,
    CONF_BOILER_PAUSE,
    CONF_BOILER_RUN,
    CONF_CONTROL_MODE,
    CONF_PLANT_CONTROL,
    CONF_RETURN,
    CONF_RETURN_LIMIT,
    CONF_RETURN_LIMIT_MAX,
    CONF_RETURN_LIMIT_MIN,
    CONF_SETPOINT_MARGIN,
    CONF_SUPPLY_MAX,
    CONF_SUPPLY_MIN,
    CONF_SUPPLY_REFERENCE,
    CONTROL_RETURN,
    CONTROL_SUPPLY,
    FALLBACK_ON,
    ROOM_AREA,
    ROOM_CLIMATES,
    ROOM_EXCLUDE,
)
from .model import DEMAND_HIGH, STARVED_MINUTES
from .temperature_units import CELSIUS, temperature_unit

if TYPE_CHECKING:
    from .controller import ThermostatController
    from .coordinator import DegreeDealerData, RoomReading

_LOGGER = logging.getLogger(__name__)

CALL_TIMEOUT = 20  # seconds
STOP_TIMEOUT = 8  # seconds: Home Assistant gives everything that has to end 20 together

RAISE_EVERY = timedelta(hours=1)
LOWER_EVERY = timedelta(hours=3)
SETTLED = timedelta(hours=2)  # after a night, an absence or the summer stop: until then the valves say nothing of the plant
RECOVERED = timedelta(hours=1)  # rooms that are cold just after the night are heating up, not short of water
FLOOR_KEEP = timedelta(days=7)  # a value the rooms were too cold below is not tried again this long
NO_ADVICE = timedelta(hours=2)
CHECK_AFTER = timedelta(minutes=4)  # the plant's integration reads the value back meanwhile
RESEND = timedelta(minutes=10)
TRIES = 3
PAUSE = timedelta(days=1)  # after a change by hand, or a value the controller did not keep
DEMAND_NONE = 5.0  # %: no room wants heat, so the valves say nothing of the water
LOWER_STEP = 2.0  # K at a time, also down to a limit that was set far below
OUTDOOR_DROP = 3.0  # K colder than at the last change: hotter water is needed before the rooms notice
CLOSE = 0.3  # K: as good as what was sent

WARM_UP = timedelta(hours=3)  # a room whose setpoint went up is heating up, not short of water, until it is warm or this has passed
WARM_UP_AWAY = timedelta(hours=6)  # the same after an absence or the summer stop
EXERCISED = timedelta(minutes=10)  # after a valve exercise the valve is still read as open

CALL_ON, CALL_OFF = 15.0, 5.0  # %: valve demand at which a room wants the boiler, and no longer does
BOILER_HAND = timedelta(hours=3)
BOILER_SILENT = timedelta(hours=24)  # as coordinator.THERMOSTAT_SILENT: some only report a change


def _parse(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None


def night_plan_now(data: DegreeDealerData, night: bool) -> tuple[dict[str, Any], str | None]:
    """The plan of the night the control runs now, and when that night ends (None: not in a night). While a night heats
    up after its end (no preheat; coordinator data.heat_after) the ended night's, which ends when its plan has the
    house warm again: its heat-up is a recovery, not a room short of water."""
    if night and data.heat_after:
        return data.heat_after, data.heat_after.get("warm_at")
    return data.night_plan or {}, data.window[1].isoformat() if night and data.window is not None else None


def _load(kind: type, data: Any) -> Any:
    known = {item.name for item in fields(kind)}
    return kind(**{key: value for key, value in data.items() if key in known}) if isinstance(data, dict) else kind()


def plant_entity(options: dict[str, Any]) -> str | None:
    """The controller's setting the advice is about, when it can be written."""
    key = {CONTROL_RETURN: CONF_RETURN_LIMIT, CONTROL_SUPPLY: CONF_SUPPLY_REFERENCE}.get(options[CONF_CONTROL_MODE])
    entity_id = options.get(key) if key else None
    return entity_id if entity_id and entity_id.startswith(("number.", "input_number.")) else None


def plant_limits(options: dict[str, Any]) -> tuple[float, float]:
    low, high = (
        (CONF_RETURN_LIMIT_MIN, CONF_RETURN_LIMIT_MAX)
        if options[CONF_CONTROL_MODE] == CONTROL_RETURN
        else (CONF_SUPPLY_MIN, CONF_SUPPLY_MAX)
    )
    return float(options[low]), float(options[high])


@dataclass
class PlantState:
    """What was done to the controller's setting (stored)."""

    entity_id: str | None = None
    before: float | None = None  # °C, the owner's own value
    sent: float | None = None
    sent_at: str | None = None
    changed_at: str | None = None  # the last new value: how often it changes goes by this
    was: float | None = None  # °C, what the setting showed when it was sent
    shown: bool = False  # the setting has shown what was sent
    tries: int = 0
    resume: float | None = None  # given back while Degree Dealer stops: where it goes on from
    given_at: str | None = None  # when that was
    pause_until: str | None = None
    reason: str | None = None  # why nothing is sent now
    floor: float | None = None  # °C, the rooms were too cold below this
    floor_until: str | None = None
    outdoor: float | None = None  # °C, the mildest since the last change
    coldest: float | None = None  # °C, since the last raise for the cold
    for_cold: float = 0.0  # K raised for the cold outdoors: taken off again when it gets milder
    unsettled_at: str | None = None
    away_at: str | None = None  # the last moment of an absence or the summer stop
    night_end: str | None = None
    advised_at: str | None = None
    setpoints: dict[str, float] = field(default_factory=dict)  # °C by area id: a room set higher is heating up
    warming: dict[str, str] = field(default_factory=dict)  # {area id: until when it is taken to be heating up}


@dataclass(frozen=True, slots=True)
class PlantNow:
    """What the next change is judged by."""

    action: str  # the advice: raise / lower / hold
    target: float
    demand: float | None  # % of the most demanding room
    lowest: float
    highest: float
    outdoor: float | None = None
    recovering: bool = False  # heating up after the night
    follows_outdoor: bool = False  # a supply temperature
    all_read: bool = True  # every room's thermostat answers
    short: int | None = None  # rooms read now that are cold with an open valve and not heating up; None: as the advice says


def next_value(state: PlantState, now: datetime, current: float, seen: PlantNow) -> tuple[float | None, str | None]:
    """The new value to send, or why there is none."""
    changed, unsettled = _parse(state.changed_at), _parse(state.unsettled_at)
    waited = now - changed if changed is not None else LOWER_EVERY
    if current < seen.lowest:
        return seen.lowest, None  # the limits in the settings hold for the plant's own value too
    follows = seen.follows_outdoor and seen.outdoor is not None
    colder = state.outdoor - seen.outdoor if follows and state.outdoor is not None else 0.0  # type: ignore[operator]
    # not while no room wants heat: nothing would lower it again
    if colder >= OUTDOOR_DROP and (seen.demand or 0.0) >= DEMAND_NONE and waited >= RAISE_EVERY:
        wanted = min(current + colder, seen.highest)
        if wanted > current:
            state.for_cold, state.coldest = state.for_cold + wanted - current, seen.outdoor
            return wanted, None
    if seen.action == "raise":
        if seen.recovering:
            return None, "recovering"
        if seen.short == 0:
            return None, "heating_up"
        if waited < RAISE_EVERY:
            return None, "waiting"
        state.floor = min(seen.target, seen.highest, current + (1.0 if seen.short == 1 else 2.0))
        state.floor_until = (now + FLOOR_KEEP).isoformat()
        return state.floor, None
    milder = seen.outdoor - state.coldest if follows and state.coldest is not None else 0.0  # type: ignore[operator]
    back = min(state.for_cold, milder) if milder >= OUTDOOR_DROP and state.for_cold > 0 else 0.0
    if seen.action != "lower" and not back:
        return None, "in_band"
    if unsettled is not None and now - unsettled < SETTLED:
        return None, "not_settled"
    if not seen.all_read:
        return None, "room_not_read"
    if seen.demand is None or seen.demand < DEMAND_NONE:
        return None, "no_heat_needed"
    if seen.demand >= DEMAND_HIGH:
        return None, "valves_open"  # a room already gets all it can
    if waited < LOWER_EVERY:
        return None, "waiting"
    floor = floor_now(state, now)
    # what the cold added comes off whole; the advice only a step at a time
    wanted = max(current - back if back else max(seen.target, current - LOWER_STEP), seen.lowest, seen.lowest if floor is None else floor)
    if wanted >= current:
        return None, "rooms_were_cold" if floor is not None else "in_band"
    if back:
        state.coldest = seen.outdoor
    state.for_cold = max(state.for_cold - (current - wanted), 0.0)
    return wanted, None


def floor_now(state: PlantState, now: datetime) -> float | None:
    """The value the rooms were too cold below, while it holds."""
    until = _parse(state.floor_until)
    return state.floor if until is not None and now < until else None


def _plant_unit(state: State) -> str | None:
    """The plant's temperature unit: as for sensors, but a lone degree sign is °C here (as it was before units were read)."""
    raw = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
    if isinstance(raw, str) and raw.strip() == "°":
        return CELSIUS
    return temperature_unit(raw)


def to_entity(state: State, value: float, up: bool, low: float | None = None, high: float | None = None) -> float:
    """The value in the entity's own unit and step, on the side of the change: a whole step may be more than the change.
    Rounding never takes it outside low and high (°C)."""
    unit = _plant_unit(state)

    def native(celsius_value: float) -> float:
        # every unit other than °C (°F, K): the entity takes its own unit
        return celsius_value if unit in (None, CELSIUS) else TemperatureConverter.convert(celsius_value, CELSIUS, unit)

    value, least, most = native(value), None if low is None else native(low), None if high is None else native(high)

    def number(key: str, default: float) -> float:
        try:
            return float(state.attributes[key])
        except (KeyError, TypeError, ValueError):
            return default

    step = number("step", 1.0)
    if step > 0:
        parts = round(value / step, 4)
        value = (math.ceil(parts) if up else math.floor(parts)) * step
        if least is not None and value < least - 0.001:
            value += step
        elif most is not None and value > most + 0.001 and (least is None or value - step >= least - 0.001):
            value -= step
    return round(min(max(value, number("min", value)), number("max", value)), 2)


def celsius(state: State | None) -> float | None:
    if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        return None
    try:
        value = float(state.state)
    except ValueError:
        return None
    if not math.isfinite(value):
        return None
    # a unit that is no temperature gives no value (the plant is then not written, as when it is unavailable)
    unit = _plant_unit(state)
    if unit is None:
        return None
    return value if unit == CELSIUS else TemperatureConverter.convert(value, unit, CELSIUS)


def _celsius_of(state: State, native: float) -> float:
    unit = _plant_unit(state)
    if unit in (None, CELSIUS):
        return native
    return TemperatureConverter.convert(native, unit, CELSIUS)


def _is_on(state: State | None) -> bool | None:
    return None if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN) else state.state == STATE_ON


@dataclass
class BoilerState:
    """What was last asked of the boiler's relay (stored)."""

    entity_id: str | None = None
    on: bool | None = None  # None: not Degree Dealer's now
    changed_at: str | None = None
    confirmed: bool = False
    tries: int = 0
    hand_until: str | None = None
    reason: str | None = None
    rooms: list[str] = field(default_factory=list)  # area ids that want heat


def wants_heat(reading: RoomReading, before: bool, margin: float) -> bool:
    """Whether a room needs the boiler. One that cannot be read does: the thermostats still close when it is warm."""
    if reading.demand is not None:
        return reading.demand >= (CALL_OFF if before else CALL_ON)
    if reading.temperature is None or reading.setpoint is None:
        return True
    return reading.temperature < reading.setpoint - (0.0 if before else margin)


def next_relay(state: BoilerState, now: datetime, running: bool | None, wanted: bool, run: timedelta, pause: timedelta) -> bool:
    """On or off now, with the shortest run and pause."""
    is_on, changed = running if state.on is None else state.on, _parse(state.changed_at)
    if is_on is None or is_on == wanted or changed is None:
        return wanted
    return is_on if now - changed < (run if is_on else pause) else wanted


class PlantControl:
    """Both parts, for one entry; used by its ThermostatController, under its lock."""

    def __init__(self, control: ThermostatController) -> None:
        self.control = control
        self.hass = control.hass
        self.plant = PlantState()
        self.boiler = BoilerState()
        # {entity id: what it is to get back}: until it shows it, or something else because somebody set it; one that answers
        # but does not take it is given up after a day
        self.leaving: dict[str, dict[str, Any]] = {}
        self.timeout = CALL_TIMEOUT

    @property
    def options(self) -> dict[str, Any]:
        return self.control.coordinator.options

    def load(self, data: Any) -> None:
        data = data if isinstance(data, dict) else {}
        self.plant, self.boiler = _load(PlantState, data.get("plant")), _load(BoilerState, data.get("boiler"))
        self.leaving = {key: item for key, item in (data.get("leaving") or {}).items() if isinstance(item, dict)}

    def to_dict(self) -> dict[str, Any]:
        return {"plant": asdict(self.plant), "boiler": asdict(self.boiler), "leaving": self.leaving}

    @property
    def holds(self) -> bool:
        """Something is still to be given back."""
        return self.plant.before is not None or self.boiler.on is not None or bool(self.leaving)

    def update(self, now: datetime, data: DegreeDealerData, readings: dict[str, RoomReading], night: bool, unsettled: bool) -> list[Any]:
        # a change its listener missed: Home Assistant was stopped
        for entity_id in {self.plant.entity_id, self.boiler.entity_id, *self.leaving} - {None}:
            self.note(now, self.hass.states.get(entity_id))
        return [*self._update_plant(now, data, readings, night, unsettled), *self._update_boiler(now, readings), *self._give_back(now)]

    def entities(self) -> set[str]:
        """What to listen to (note)."""
        return {item for item in (plant_entity(self.options), self.options.get(CONF_BOILER), *self.leaving) if item}

    def note(self, now: datetime, shown: State | None) -> None:
        """A setting or relay shows something: at the moment it does, or a change by hand would be written over."""
        if shown is None:
            return
        self._note_leaving(now, shown)
        if shown.entity_id == self.plant.entity_id and (current := celsius(shown)) is not None:
            self._note_plant(now, shown, current)
        if shown.entity_id == self.boiler.entity_id:
            self._note_boiler(now, _is_on(shown))

    def _note_plant(self, now: datetime, shown: State, current: float) -> None:
        state = self.plant
        if state.sent is None:
            # given back (or on its way): anything else is the owner's new value
            if state.before is not None and shown.entity_id not in self.leaving and not self._shows(shown, state.before):
                if state.resume is None or abs(current - state.resume) > CLOSE:
                    self._by_hand(now)
            return
        fresh = now - (_parse(state.sent_at) or now) < CHECK_AFTER
        if abs(current - state.sent) <= CLOSE:
            state.shown = True
            if not fresh:
                state.tries = 0
        elif state.was is not None and abs(current - state.was) <= CLOSE and (fresh or not state.shown):
            state.shown = False  # not taken yet, or read back as it was: the controller did not keep it
        elif not state.shown and abs(current - state.sent) < 1.0:
            state.sent, state.shown = current, True  # the controller rounds it
        else:
            self._by_hand(now)

    def _by_hand(self, now: datetime) -> None:
        """The owner's own value from now."""
        state = self.plant
        state.before = state.sent = state.resume = state.floor = state.floor_until = None
        state.for_cold, state.tries = 0.0, 0
        state.pause_until, state.reason = (now + PAUSE).isoformat(), "by_hand"

    def _note_boiler(self, now: datetime, running: bool | None) -> None:
        state = self.boiler
        if state.on is None:
            return
        if running is None:
            state.confirmed = False  # a relay may come back off after a power cut: nobody switched it
        elif running == state.on:
            state.confirmed, state.tries = True, 0
        elif state.confirmed:
            state.on, state.confirmed, state.reason = None, False, "by_hand"
            state.hand_until = (now + BOILER_HAND).isoformat()

    def _note_leaving(self, now: datetime, shown: State) -> None:
        if (item := self.leaving.get(shown.entity_id)) is None:
            return
        if isinstance(item["value"], bool):
            if _is_on(shown) == item["value"] and not (item["force"] and not item["tries"]):
                del self.leaving[shown.entity_id]  # switched after this, it is by hand
            return
        if (has := celsius(shown)) is None:
            return
        seen, was = _parse(item["seen"]), item["was"]
        if self._shows(shown, item["value"]):
            if item["force"] and not item["tries"]:
                return  # what was sent last may still be on its way
            if seen is None:
                item["seen"] = now.isoformat()
            elif now - seen >= CHECK_AFTER:
                del self.leaving[shown.entity_id]
        elif any(abs(has - value) <= CLOSE for value in was) and (seen is None or now - seen < CHECK_AFTER):
            item["seen"] = None  # not taken yet, or not kept
        else:
            del self.leaving[shown.entity_id]  # somebody has set it since

    @staticmethod
    def _shows(shown: State, value: float) -> bool:
        """The setting shows the value, or what it becomes in its own step."""
        has = celsius(shown)
        return has is not None and (abs(has - value) <= CLOSE or abs(has - _celsius_of(shown, to_entity(shown, value, up=True))) <= CLOSE)

    def _leave(self, now: datetime, entity_id: str, value: float | bool) -> None:
        shown = self.hass.states.get(entity_id)
        # what it may show until it has taken this, also when it cannot be read now
        was = [] if isinstance(value, bool) else [item for item in (celsius(shown), self.plant.sent) if item is not None]
        # the last call may not have landed yet: this one is sent even if the value is what is shown
        relay = isinstance(value, bool)
        landed = self.boiler.confirmed if relay else self.plant.sent is None or self.plant.shown
        last = _parse(self.boiler.changed_at if relay else self.plant.sent_at)
        force = not landed and last is not None and now - last < RESEND
        self.leaving[entity_id] = {"value": value, "since": now.isoformat(), "tries": 0, "last": None, "was": was, "seen": None, "force": force}

    def settle(self) -> None:
        """Nobody listens after this: what has been taken back is done."""
        for entity_id, item in list(self.leaving.items()):
            shown = self.hass.states.get(entity_id)
            if shown is not None and not item["force"] and (_is_on(shown) == item["value"] if isinstance(item["value"], bool) else self._shows(shown, item["value"])):
                del self.leaving[entity_id]

    def _heating_up(self, now: datetime, readings: dict[str, RoomReading], unsettled: bool, recovering: bool) -> None:
        """Which rooms are cold because their setpoint went up, until they are warm: not for want of water."""
        state, margin = self.plant, float(self.options[CONF_SETPOINT_MARGIN])
        away = _parse(state.away_at)
        if unsettled:
            state.away_at = now.isoformat()
        areas = {room[ROOM_AREA] for room in self.options["rooms"]}
        state.setpoints = {area: value for area, value in state.setpoints.items() if area in areas}
        for area in areas:
            reading, until = readings.get(area), _parse(state.warming.get(area))
            setpoint = reading.setpoint if reading is not None else None
            before = state.setpoints.get(area)
            if reading is not None and reading.heating_off:
                setpoint = 0.0  # switched on again, its setpoint has gone up
            raised = None not in (setpoint, before) and setpoint > before + 0.4  # type: ignore[operator]
            # while nobody is home the rooms are held at their lower temperature: a room colder than that is short of water
            back = away is not None and now - away < SETTLED
            more = (WARM_UP_AWAY if back else WARM_UP) if raised else WARM_UP if recovering else None
            if setpoint is not None:
                state.setpoints[area] = setpoint
            if more is not None:
                until = max(until or now, now + more)
            elif reading is not None and None not in (reading.temperature, setpoint) and reading.temperature >= setpoint - margin:  # type: ignore[operator]
                until = None
            if until is None or until <= now:
                state.warming.pop(area, None)
            else:
                state.warming[area] = until.isoformat()

    def _is_read(self, now: datetime, room: dict[str, Any], reading: RoomReading | None) -> bool:
        """The room's thermostat or valve says something, and is not a hanging one that says the same for ever."""
        return reading is not None and reading.demand is not None and self.control.coordinator.room_reports(room, now)

    # -- the controller's limit -------------------------------------------------------

    def _update_plant(self, now: datetime, data: DegreeDealerData, readings: dict[str, RoomReading], night: bool, unsettled: bool) -> list[Any]:
        entity_id = plant_entity(self.options) if self.options[CONF_PLANT_CONTROL] else None
        if self.plant.entity_id != entity_id:
            self._leave_plant(now)
            self.plant = PlantState(entity_id=entity_id)
        state = self.plant
        if entity_id is None:
            return []
        if night or unsettled:
            state.unsettled_at = now.isoformat()
        shown = self.hass.states.get(entity_id)
        current = celsius(shown)
        if shown is None or current is None:
            state.reason = "unavailable"
            return []
        plan, night_end = night_plan_now(data, night)
        recovery = _parse(plan.get("recovery_start"))
        if night_end is not None:
            state.night_end = night_end
        end = _parse(state.night_end)
        recovering = night and recovery is not None and now >= recovery
        self._heating_up(now, readings, unsettled, recovering)
        recovering = recovering or (not night and end is not None and end <= now < end + RECOVERED)
        # the advice goes by smoothed values, which stay when a thermostat stops answering; and without the return nobody
        # sees that the limit holds the water back
        rooms = [room for room in self.options["rooms"] if room.get(ROOM_CLIMATES) and not room.get(ROOM_EXCLUDE)]
        read = {room[ROOM_AREA] for room in rooms if self._is_read(now, room, readings.get(room[ROOM_AREA]))}
        coordinator = self.control.coordinator
        blind = not read or (
            self.options[CONF_CONTROL_MODE] == CONTROL_RETURN
            and (data.return_temperature is None or not coordinator._reporting([self.options[CONF_RETURN]], now))  # noqa: SLF001
        )
        if data.advice is None or blind:
            self._without_advice(now)
            return []
        state.advised_at = now.isoformat()
        pause = _parse(state.pause_until)
        if pause is not None and now < pause:
            return []
        state.pause_until = None
        if (left := self.leaving.pop(entity_id, None)) is not None and state.before is None and not self._shows(shown, left["value"]):
            # taken over again before it got the owner's value back: what it shows is what was sent
            state.before, state.sent, state.sent_at, state.shown = left["value"], current, now.isoformat(), True
        if state.resume is not None:
            # it was given back while Degree Dealer was stopped: on from where it was, unless somebody has set it since
            resume, state.resume = state.resume, None
            given = _parse(state.given_at)
            if state.before is not None and self._shows(shown, state.before):
                if given is not None and now - given < PAUSE:
                    return self._send(now, shown, resume, up=False)
                state.before = None  # too long ago: from the owner's value
            elif abs(current - resume) <= CLOSE:
                state.sent, state.shown = resume, True  # it never got its own value back
            else:
                self._by_hand(now)
                return []
        if state.sent is not None and not state.shown:
            if now - (_parse(state.sent_at) or now) < RESEND:
                return []
            if state.tries >= TRIES:
                _LOGGER.warning("%s does not keep the value sent (%s): left alone for a day", entity_id, state.sent)
                self._leave_plant(now)
                state.before = state.sent = None
                state.tries, state.pause_until, state.reason = 0, (now + PAUSE).isoformat(), "not_kept"
                return []
            return self._send(now, shown, state.sent, up=state.sent > current)
        lowest, highest = plant_limits(self.options)
        outdoor = self.control._outdoor(data, now)  # noqa: SLF001
        short = [
            room
            for room in data.rooms
            if not room.exclude and room.cold_minutes >= STARVED_MINUTES and (room.demand or 0.0) >= DEMAND_HIGH
            and room.area_id in read and room.area_id not in state.warming and readings[room.area_id].temperature is not None
        ]
        seen = PlantNow(
            data.advice.action, data.advice.target, data.advice.key_demand, lowest, highest, outdoor, recovering,
            self.options[CONF_CONTROL_MODE] == CONTROL_SUPPLY, len(read) == len(rooms), len(short),
        )
        if state.outdoor is None or (outdoor is not None and outdoor > state.outdoor):
            state.outdoor = outdoor  # the mildest since the last change
        if state.coldest is not None and outdoor is not None:
            state.coldest = min(state.coldest, outdoor)
        for_cold, coldest = state.for_cold, state.coldest
        wanted, state.reason = next_value(state, now, current, seen)
        if wanted is None:
            return []
        least = max(lowest, floor_now(state, now) or lowest)
        written = to_entity(shown, wanted, wanted > current, least, max(highest, least))
        if abs(_celsius_of(shown, written) - current) <= 0.05:
            state.reason, state.outdoor = "in_band", outdoor  # as close as the setting can show it
            state.for_cold, state.coldest = for_cold, coldest
            return []
        state.changed_at, state.outdoor, state.tries = now.isoformat(), outdoor, 0
        return self._write(now, shown, written)

    def _without_advice(self, now: datetime) -> None:
        """The sensors are missing: nobody sees whether the rooms get cold."""
        state = self.plant
        state.reason = "no_advice"
        advised = _parse(state.advised_at)
        if advised is None or now - advised >= NO_ADVICE:
            self._suspend_plant(now)

    def _suspend_plant(self, now: datetime) -> None:
        """Degree Dealer stops watching: the owner's own value when it is higher. A lower one is not given back, the rooms
        would get colder; the value sent stays."""
        state = self.plant
        if state.entity_id is not None:
            self.note(now, self.hass.states.get(state.entity_id))
        if state.sent is None or state.before is None or state.before <= state.sent or state.entity_id is None:
            return
        self._leave(now, state.entity_id, state.before)
        state.resume, state.given_at, state.sent, state.tries = state.sent, now.isoformat(), None, 0

    def _leave_plant(self, now: datetime) -> None:
        """Not Degree Dealer's any more: the owner's own value, whatever it is."""
        state = self.plant
        if state.entity_id is not None:
            self.note(now, self.hass.states.get(state.entity_id))
        if state.entity_id is not None and state.before is not None:
            self._leave(now, state.entity_id, state.before)

    def _send(self, now: datetime, shown: State, value: float, up: bool) -> list[Any]:
        return self._write(now, shown, to_entity(shown, value, up))

    def _write(self, now: datetime, shown: State, written: float) -> list[Any]:
        state = self.plant
        state.was = celsius(shown)
        if state.before is None:
            state.before = state.was
        state.sent, state.sent_at, state.shown = _celsius_of(shown, written), now.isoformat(), False
        state.tries, state.reason = state.tries + 1, None
        return [self._async_set(shown.entity_id, written)]

    # -- the boiler -------------------------------------------------------------------

    def _update_boiler(self, now: datetime, readings: dict[str, RoomReading]) -> list[Any]:
        options, state = self.options, self.boiler
        entity_id = options.get(CONF_BOILER) if options[CONF_BOILER_CONTROL] else None
        if state.entity_id != entity_id:
            self._leave_boiler(now)
            state = self.boiler = BoilerState(entity_id=entity_id)
        if entity_id is None:
            return []
        heated = [room for room in options["rooms"] if room.get(ROOM_CLIMATES)]
        if not heated:
            # nothing says whether the house needs heat: not Degree Dealer's to switch off
            self._leave_boiler(now)
            state.rooms, state.reason = [], "no_thermostats"
            return []
        margin = float(options[CONF_SETPOINT_MARGIN])

        def wants(room: dict[str, Any]) -> bool:
            area_id = room[ROOM_AREA]
            known = self.control.rooms.get(area_id)
            if known is not None:
                exercised = _parse(known.exercised_at)
                if known.exercise_since is not None or (exercised is not None and now - exercised < EXERCISED):
                    return area_id in state.rooms  # its valves are open for the exercise only
            reading = readings.get(area_id)
            if reading is None or not reading.heating_off and not self.control.coordinator.room_reports(room, now, BOILER_SILENT):
                return True  # a hanging thermostat says closed for ever
            return wants_heat(reading, area_id in state.rooms, margin)

        state.rooms = rooms = [room[ROOM_AREA] for room in heated if wants(room)]
        self.leaving.pop(entity_id, None)
        running = _is_on(self.hass.states.get(entity_id))
        hand = _parse(state.hand_until)
        if hand is not None and now < hand:
            return []
        state.hand_until = None
        wanted = next_relay(state, now, running, bool(rooms), timedelta(minutes=float(options[CONF_BOILER_RUN])), timedelta(minutes=float(options[CONF_BOILER_PAUSE])))
        state.reason = "heat_needed" if rooms else "no_heat_needed"
        if wanted != bool(rooms):
            state.reason = "shortest_run" if wanted else "shortest_pause"
        if wanted != state.on:
            if running != wanted:
                state.changed_at = now.isoformat()
            state.on, state.confirmed, state.tries = wanted, False, 0
        if running is None:
            state.reason = "unavailable"
        if running == wanted:
            state.confirmed, state.tries = True, 0
            return []
        state.tries += 1
        return [self._async_switch(entity_id, wanted)] if running is not None else []

    def _leave_boiler(self, now: datetime) -> None:
        state = self.boiler
        if state.entity_id is not None and state.on is not None:
            fallback = self.options[CONF_BOILER_FALLBACK] == FALLBACK_ON
            self._leave(now, state.entity_id, fallback)
            if fallback != state.on:
                state.changed_at = now.isoformat()
        state.on, state.confirmed, state.tries = None, False, 0

    # -- the ways out -----------------------------------------------------------------

    def suspend(self, now: datetime, stopping: bool = True) -> list[Any]:
        """Nobody watches from now: Home Assistant stops, the entry is unloaded, or (stopping False) an update failed."""
        advised = _parse(self.plant.advised_at)
        if stopping or advised is None or now - advised >= NO_ADVICE:
            self._suspend_plant(now)
        self._leave_boiler(now)
        return self._give_back(now, stopping)

    def release(self, now: datetime) -> list[Any]:
        """The entry is removed: everything as it was."""
        self._leave_plant(now)
        self._leave_boiler(now)
        self.plant, self.boiler = PlantState(), BoilerState()
        return self._give_back(now)

    def _give_back(self, now: datetime, at_once: bool = False) -> list[Any]:
        calls: list[Any] = []
        for entity_id, item in list(self.leaving.items()):
            value, tries, started, sent_at = item["value"], item["tries"], _parse(item["since"]), _parse(item["last"])
            shown, relay = self.hass.states.get(entity_id), isinstance(value, bool)
            if shown is None or (_is_on(shown) if relay else celsius(shown)) is None:
                continue
            force = item["force"] and not tries
            if relay and _is_on(shown) == value and not force or started is None or (tries >= TRIES and now - started > PAUSE):
                del self.leaving[entity_id]
            elif not relay and self._shows(shown, value) and not force:
                item["seen"] = item["seen"] or now.isoformat()  # until note has seen that it stays
            elif at_once or sent_at is None or now - sent_at >= (RESEND if tries < TRIES else RAISE_EVERY):
                item["tries"], item["last"] = tries + 1, now.isoformat()
                calls.append(self._async_switch(entity_id, value) if relay else self._async_set(entity_id, to_entity(shown, value, up=True)))
        return calls

    # -- calls ------------------------------------------------------------------------

    @property
    def not_kept(self) -> str | None:
        """The controller's setting that does not keep what it is sent."""
        return self.plant.entity_id if self.plant.reason == "not_kept" else None

    @property
    def not_answering(self) -> str | None:
        """The boiler's relay that does not do what it is asked."""
        return self.boiler.entity_id if self.boiler.tries >= TRIES else None

    async def _async_set(self, entity_id: str, value: float) -> None:
        await self._async_call(entity_id, "set_value", {"value": value})

    async def _async_switch(self, entity_id: str, on: bool) -> None:
        await self._async_call(entity_id, "turn_on" if on else "turn_off", {})

    async def _async_call(self, entity_id: str, service: str, data: dict[str, Any]) -> None:
        try:
            async with asyncio.timeout(self.timeout):
                await self.hass.services.async_call(entity_id.split(".")[0], service, {ATTR_ENTITY_ID: entity_id, **data}, blocking=True)
        except TimeoutError:
            _LOGGER.warning("%s did not answer within %s seconds", entity_id, self.timeout)
        except (HomeAssistantError, ValueError) as err:
            _LOGGER.warning("Could not control %s: %s", entity_id, err)
        except Exception:  # noqa: BLE001 - the plant's integration must not stop the thermostats
            _LOGGER.exception("Could not control %s", entity_id)
