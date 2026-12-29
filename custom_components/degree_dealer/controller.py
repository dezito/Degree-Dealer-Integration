"""Thermostat control: works out each room's target and writes it to the room's thermostats.

Nothing is written until the *Control thermostats* switch is on. The coordinator runs it after each
calculation (every 5 minutes); a change by the user (a room's temperature, the house mode, the
switch) runs it at once. The targets go back into the learning (coordinator._room).
"""
from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from dataclasses import asdict
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.components.climate import (
    ATTR_HVAC_MODE,
    ATTR_HVAC_MODES,
    ATTR_MAX_TEMP,
    ATTR_MIN_TEMP,
    ATTR_TARGET_TEMP_STEP,
    DOMAIN as CLIMATE_DOMAIN,
    SERVICE_SET_TEMPERATURE,
    HVACMode,
)
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_TEMPERATURE,
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfLength,
    UnitOfTemperature,
)
from homeassistant.core import CALLBACK_TYPE, Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import DistanceConverter, TemperatureConverter

from .const import (
    CONF_BOOST_MINUTES,
    CONF_BOOST_RAISE,
    CONF_DAY_OFF_PLAN,
    CONF_DISTANCE,
    CONF_DROP_LOWERS,
    CONF_EARLY_STOP,
    CONF_EXERCISE,
    CONF_HOLIDAY_TEMPERATURE,
    CONF_HOME_DISTANCE,
    CONF_LEARN_RETURN,
    CONF_MIN_ROOM_TEMP,
    CONF_OUTDOOR,
    CONF_OVERRIDE_HOURS,
    CONF_OVERRIDE_MODE,
    CONF_PREHEAT,
    CONF_RECOVERY_MODE,
    CONF_REGULATION,
    CONF_ROOMS,
    CONF_SUMMER_STOP,
    CONF_SUMMER_TEMPERATURE,
    CONF_WORKDAY,
    DOMAIN,
    ROOM_AREA,
    ROOM_HEATER,
    ROOM_CLIMATES,
    ROOM_CONTROL,
    ROOM_OPENINGS,
    ROOM_PRESENCE,
    SAVE_DELAY,
    WEEKDAYS,
    presence_entities,
)
from .automation import EXERCISE_RAISE, Approach, SummerStop, exercise
from .control import (
    ARRIVAL_GRACE,
    TARGET_MAX,
    FROST,
    FROST_LATE,
    MAX_TRIES,
    HOLIDAY_LEAD_MAX,
    HOUSE_MODES,
    MODE_AUTO,
    MODE_AWAY,
    MODE_HOLIDAY,
    RECOVERY_STEPS,
    Night,
    Plan,
    HandBack,
    RoomControl,
    ThermostatState,
    changed_by_hand,
    clamp,
    clear_override,
    decide,
    hold_boost,
    hold_floor,
    hold_override,
    is_away,
    mark_sent,
    presence_state,
    note_manual,
    note_reported,
    plan_room,
    plan_temperature,
    regulate,
    set_override,
    set_target,
    step_up,
    to_step,
)
from .learning import DROP_SETPOINT_MIN
from .model import in_window, recovery_lead
from .outlook import HouseMode, PlannedNight, outlook
from .heater_control import STOP_TIMEOUT, HeaterControl, heater_rooms
from .returns import Absences
from .plant_control import STOP_TIMEOUT as PLANT_STOP_TIMEOUT, PlantControl
from .valves import VALVE_MARGIN, VALVE_SILENT, ValveControl
from .weekly import EARLY_STOP, PREHEAT, PREHEAT_MAX, Change, HousePlan, Level, act_ahead, house_plan, level_at, next_change, night_base, plan_date

if TYPE_CHECKING:
    from .coordinator import DegreeDealerCoordinator, DegreeDealerData, RoomReading, RoomStatus

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
CALL_TIMEOUT = 20  # seconds
# nobody back this long after the usual time: the away temperature again
RETURN_GRACE = timedelta(hours=1)
DEFAULT_COMFORT = 21.0  # °C, only for the lead of a holiday's end
OFFSET_MAX = 10.0  # K from the weekly plan
# a room sensor that has not reported for this long does not regulate: a value that hangs would
# drive the offset to its limit
SENSOR_SILENT = timedelta(hours=6)
ISSUE = "thermostat_not_accepting"
ISSUE_VALVE = "valve_not_keeping"
ISSUE_PLANT = "plant_not_keeping"
ISSUE_BOILER = "boiler_not_answering"


def controlled_rooms(options: dict[str, Any]) -> list[dict[str, Any]]:
    """The rooms Degree Dealer controls once the switch is on."""
    return [room for room in options.get(CONF_ROOMS, []) if room.get(ROOM_CLIMATES) and room.get(ROOM_CONTROL, True)]


def has_thermostats(options: dict[str, Any]) -> bool:
    """The control's own entities are there with any thermostat: with every room taken out, the switch must
    still be there to turn off."""
    return any(room.get(ROOM_CLIMATES) for room in options.get(CONF_ROOMS, []))


def room_unique_id(entry_id: str, area_id: str, key: str) -> str:
    return f"{entry_id}_room_{area_id}_{key}"


def heating_after(plan: dict[str, Any] | None, now: datetime, house: HousePlan, special: dict[date, int]) -> Night | None:
    """The night that has ended while it heats up after it (no preheat; coordinator data.heat_after): still the night,
    in its heat-up (control.plan_room's recovery, in steps), until the plan's warm_at or until the weekly plan gives
    something else than at the night's end (an away period)."""
    if not plan or not plan.get("depth"):
        return None
    start, end = dt_util.parse_datetime(plan.get("start") or ""), dt_util.parse_datetime(plan.get("end") or "")
    until, recovery = dt_util.parse_datetime(plan.get("warm_at") or ""), dt_util.parse_datetime(plan.get("recovery_start") or "")
    if start is None or end is None or until is None or recovery is None or not end <= now < until:
        return None
    if level_at(house, now, special) != level_at(house, end, special):
        return None
    return Night(start, end, float(plan["depth"]), recovery, night_base(house, start, special))


def control_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    return Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.control")


class ThermostatController:
    """The thermostats of one entry."""

    def __init__(self, hass: HomeAssistant, coordinator: DegreeDealerCoordinator) -> None:
        self.hass = hass
        self.coordinator = coordinator
        self.entry_id = coordinator.entry.entry_id
        self._store = control_store(hass, self.entry_id)
        self._lock = asyncio.Lock()
        self.enabled = False
        self.mode = MODE_AUTO
        self.holiday_end: datetime | None = None
        # the house's plan for the next 3 days, worked out with each update (outlook)
        self.ahead: dict[str, Any] = {"rows": [], "nobody_home": False}
        # home though the presence entity says nobody is: after a holiday's end
        self.home_until: datetime | None = None
        self.away = False
        self.rooms: dict[str, RoomControl] = {}
        self.plans: dict[str, Plan] = {}
        # per room: what set its target at the last update: "boost", "manual" or "plan" (read by llm_tools)
        self.target_sources: dict[str, str] = {}
        # thermostats taken out of the control that have not got the day temperature yet
        self.handing: dict[str, HandBack] = {}
        self.heaters = HeaterControl(self)
        self.valves = ValveControl(self)
        self.plant = PlantControl(self)
        self.summer = SummerStop()
        self.approach = Approach()
        self.absences = Absences()
        # when somebody is usually back from the absence now running, (Absences.heated_for: the absence that is heated up for)
        self.expected_return: datetime | None = None
        self.days_off: set[date] = set()
        # nothing is written before the entry is set up: the thermostats may not be there yet
        self.ready = False
        self.closed = False
        # since when the presence entity has not answered
        self._silent_since: datetime | None = None
        self._readings: dict[str, RoomReading] = {}

    # -- storage ----------------------------------------------------------------------

    async def async_load(self) -> None:
        data = await self._store.async_load()
        if not data:
            return
        self.enabled = bool(data.get("enabled"))
        self.mode = data.get("mode") if data.get("mode") in HOUSE_MODES else MODE_AUTO
        self.away = bool(data.get("away"))
        self.holiday_end = dt_util.parse_datetime(data.get("holiday_end") or "")
        self.home_until = dt_util.parse_datetime(data.get("home_until") or "")
        self.summer = SummerStop.from_dict(data.get("summer"))
        self.absences = Absences.from_dict(data.get("absences"))
        self.heaters.load(data.get("heaters"))
        self.plant.load(data.get("plant"))
        self.days_off = {day for item in data.get("days_off") or [] if (day := dt_util.parse_date(item)) is not None}
        self.rooms = {area: RoomControl.from_dict(room) for area, room in (data.get("rooms") or {}).items()}
        self.handing = {
            entity_id: known for entity_id, item in (data.get("handing") or {}).items() if (known := HandBack.from_dict(item)) is not None
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "mode": self.mode,
            "away": self.away,
            "holiday_end": self.holiday_end.isoformat() if self.holiday_end else None,
            "home_until": self.home_until.isoformat() if self.home_until else None,
            "summer": self.summer.to_dict(),
            "absences": self.absences.to_dict(),
            "heaters": self.heaters.to_dict(),
            "plant": self.plant.to_dict(),
            "days_off": sorted(day.isoformat() for day in self.days_off),
            "rooms": {area: room.to_dict() for area, room in self.rooms.items()},
            "handing": {entity_id: asdict(item) for entity_id, item in self.handing.items()},
        }

    async def async_save(self) -> None:
        await self._store.async_save(self.to_dict())

    async def async_close(self) -> None:
        """Unloading: let a running update finish, then store; nothing is written or stored after."""
        async with self._lock:
            self.ready, self.closed = False, True
            await self.heaters.async_stop_all()
            await self._async_give_back()
            await self._async_leave_plant()
            await self.async_save()

    async def async_stop_heaters(self) -> None:
        """Home Assistant stops: nothing watches a heater that is on until it is back."""
        async with self._lock:
            self.ready = False
            self.heaters.timeout, self.plant.timeout = STOP_TIMEOUT, PLANT_STOP_TIMEOUT
            # at the same time: one that does not answer must not cost the rooms their heat
            await asyncio.gather(self.heaters.async_stop_all(), self._async_give_back(), self._async_leave_plant())
            await self.async_save()

    async def async_fail_safe(self) -> None:
        """An update failed before the control was reached: no extra heat source runs without somebody watching it."""
        async with self._lock:
            await self.heaters.async_stop_all()
            await self._async_give_back()
            await self._async_leave_plant(stopping=False)

    async def _async_leave_plant(self, stopping: bool = True) -> None:
        """Nobody watches the heating plant from now."""
        if calls := self.plant.suspend(dt_util.now(), stopping):
            await asyncio.gather(*calls)
        if stopping:
            self.plant.settle()

    async def async_release_plant(self) -> None:
        """The entry is removed: the heating plant as it was."""
        async with self._lock:
            if calls := self.plant.release(dt_util.now()):
                await asyncio.gather(*calls)

    async def _async_give_back(self) -> None:
        if calls := self._give_back(set(self.rooms)):
            await self.async_save()
            await asyncio.gather(*calls)

    def _give_back(self, area_ids: set[str]) -> list[Any]:
        """The thermostats that were set lower for an extra heat source, or higher for a valve set directly, get the room
        back: nobody is there to do it later."""
        driven = {area_id for area_id in area_ids if self.rooms[area_id].valve_driven}
        # the valves themselves too: they would stay at the last opening
        calls, now = self.valves.give_back_all(set(self.rooms) - area_ids), dt_util.now()
        for area_id in area_ids:
            room = self.rooms[area_id]
            for entity_id in list(room.thermostats) if area_id in driven else list(room.backup):
                backup = room.backup.get(entity_id, 0.0)
                thermostat, state = room.thermostats.get(entity_id), self.hass.states.get(entity_id)
                if not self.enabled or not (backup or area_id in driven) or thermostat is None or thermostat.sent is None or state is None or not self._heats(state):
                    continue
                unit, step, low, high = self._limits(state)
                reported = self._reported(state)
                if reported is None or abs(reported - thermostat.sent) >= step / 2 + 0.01:
                    continue  # changed by hand, or not taken yet: the next start sorts it out
                if area_id in driven and not thermostat.exercise:
                    # the setpoint without the margin that kept the thermostat from closing the valve
                    goal, more = thermostat.target if thermostat.target is not None else room.target, 0.0
                    if goal is None:
                        continue
                    goal += room.integral if self.coordinator.options[CONF_REGULATION] else 0.0
                    before = TemperatureConverter.convert(goal, UnitOfTemperature.CELSIUS, unit)
                    if not backup and thermostat.sent <= before:
                        continue  # at frost for a window, or already there
                elif thermostat.exercise:
                    # its valve is open for the exercise: the room's target, not that and a bit more
                    goal, more, thermostat.exercise = thermostat.target if thermostat.target is not None else room.target, 0.0, False
                    if goal is None:
                        continue
                    before = TemperatureConverter.convert(goal, UnitOfTemperature.CELSIUS, unit)
                else:
                    before, more = thermostat.sent, backup * (1.8 if unit == UnitOfTemperature.FAHRENHEIT else 1.0)
                wanted = to_step(before + more, step, low, high)
                mark_sent(thermostat, now, wanted, step, reported)
                calls.append(self._async_send(entity_id, wanted, unit, state))
            room.backup = {}
        return calls

    def room_is_away(self, area_id: str) -> bool:
        """Under control and at the away temperature because nobody uses the room."""
        if not self.enabled or all(config[ROOM_AREA] != area_id for config in controlled_rooms(self.coordinator.options)):
            return False
        return (room := self.room(area_id)).enabled and self._room_away(room)

    @callback
    def async_track(self) -> CALLBACK_TYPE:
        """Note when a thermostat takes what was sent, at the moment it does: a change by hand before the
        next update would otherwise look like a setpoint it has not taken yet."""
        entity_ids = [entity_id for room in controlled_rooms(self.coordinator.options) for entity_id in self._thermostats(room)]
        sources = [room[ROOM_HEATER] for room in heater_rooms(self.coordinator.options)]

        @callback
        def switched(event: Event[EventStateChangedData]) -> None:
            if (state := event.data["new_state"]) is not None:
                self.heaters.note(event.data["old_state"], state)

        @callback
        def changed(event: Event[EventStateChangedData]) -> None:
            state = event.data["new_state"]
            if state is None or (reported := self._reported(state)) is None:
                return
            before = event.data["old_state"]
            if before is not None and self._reported(before) == reported:
                return  # another attribute: it may still show the setpoint from before
            for room in self.rooms.values():
                if (thermostat := room.thermostats.get(state.entity_id)) is not None:
                    note_reported(thermostat, dt_util.now(), reported, self._limits(state)[1])

        @callback
        def plant_changed(event: Event[EventStateChangedData]) -> None:
            if self.ready:
                self.plant.note(dt_util.now(), event.data["new_state"])
                self._store.async_delay_save(self.to_dict, SAVE_DELAY)

        ends = [
            async_track_state_change_event(self.hass, entity_ids, changed),
            async_track_state_change_event(self.hass, sources, switched),
            async_track_state_change_event(self.hass, self.plant.entities(), plant_changed),
        ]

        @callback
        def end() -> None:
            for stop in ends:
                stop()

        return end

    # -- reading ----------------------------------------------------------------------

    def room(self, area_id: str) -> RoomControl:
        return self.rooms.setdefault(area_id, RoomControl())

    def targets(self) -> dict[str, float]:
        """The target of each room under control: what the learning takes for its setpoint. Not of a room
        with a thermostat that has not taken what was sent: it is not at the target, its own setpoint counts."""
        if not self.enabled:
            return {}
        return {
            config[ROOM_AREA]: room.target
            for config in controlled_rooms(self.coordinator.options)
            if (room := self.room(config[ROOM_AREA])).target is not None
            and not any(
                item.tries > 1 and not item.confirmed
                for entity_id, item in room.thermostats.items()
                if entity_id in config[ROOM_CLIMATES]
            )
        }

    def rejecting(self) -> list[str]:
        """The thermostats that do not take the setpoints sent."""
        if not self.enabled:
            return []
        return sorted(
            entity_id
            for config in controlled_rooms(self.coordinator.options)
            for entity_id, thermostat in self.room(config[ROOM_AREA]).thermostats.items()
            if thermostat.rejecting and entity_id in config[ROOM_CLIMATES]
        )

    def _thermostats(self, config: dict[str, Any]) -> list[str]:
        """The room's thermostats, never one of Degree Dealer's own climate entities."""
        registry = er.async_get(self.hass)
        return [
            entity_id
            for entity_id in config[ROOM_CLIMATES]
            if (entry := registry.async_get(entity_id)) is None or entry.platform != DOMAIN
        ]

    def _update_days_off(self, now: datetime) -> None:
        """Today is a day off when the workday sensor says so: it follows the weekend's plan. Remembered
        for the night after it, when the sensor speaks of the next day."""
        today = now.date()
        state = self.hass.states.get(self.coordinator.options.get(CONF_WORKDAY) or "")
        if state is not None and state.state == "off" and today.weekday() < 5:
            self.days_off.add(today)
        elif state is None or state.state == "on":
            self.days_off.discard(today)
        self.days_off = {day for day in self.days_off if today - day <= timedelta(days=1)}

    def special_days(self) -> dict[date, int]:
        """The days that follow another weekday's plan."""
        index = WEEKDAYS.index(self.coordinator.options[CONF_DAY_OFF_PLAN])
        return {day: index for day in self.days_off}

    def _ahead(
        self,
        now: datetime,
        data: DegreeDealerData,
        room: RoomControl,
        house: HousePlan,
        night: Night | None,
        level: Level,
        floor: float | None,
        temperature: float | None,
        status: RoomStatus | None,
        cold: float | None = None,
    ) -> tuple[Level, str] | None:
        """The weekly plan's next temperature, when it is time to act on it: heat up before the house is home
        again, or stop before it leaves. Once begun it goes on until the change; a change by hand from
        before keeps it from beginning."""
        options, special = self.coordinator.options, self.special_days()
        change: Change | None = None
        if options[CONF_PREHEAT] or options[CONF_EARLY_STOP]:
            if night is None or now >= night.end:
                # (a heat-up after the night: the plan's next change is after it)
                change = next_change(house, now, special)
                if change is not None and data.window is not None and now < data.window[0] <= change.at:
                    change = None  # the plan waits during the night
            else:
                # the evening's temperature stays until the night ends: the first change is the morning's
                change = Change(night.end.astimezone(UTC), level_at(house, night.end, special))
        kind = None
        if change is not None:
            current, following = plan_temperature(room, level, floor, cold), plan_temperature(room, change.level, floor, cold)
            # during a cold spell the house is not cooled ahead of an away period: no early stop, begun or not
            begun = (
                room.ahead is not None
                and room.ahead_at == change.at.isoformat()
                and options[room.ahead]
                and not (cold is not None and room.ahead == EARLY_STOP)
            )
            # still the same way: a day off found out about at midnight has another morning
            if begun and following != current and (following > current) == (room.ahead == PREHEAT):
                kind = room.ahead
            elif room.override is None and room.boost is None:
                rate = status.heat_up_rate if status is not None and status.heat_up_rate else data.heat_up_rate
                cooling = status.time_constant if status is not None and status.time_constant else data.time_constant
                fast = None
                if status is not None and status.fast_drop is not None and status.fast_time_constant is not None:
                    fast = (status.fast_drop, status.fast_time_constant)
                kind = act_ahead(
                    (change.at - now).total_seconds() / 3600,
                    current,
                    following,
                    temperature,
                    self._outdoor(data, now),
                    rate,
                    recovery_lead(data.dead_time),
                    cooling,
                    fast,
                    bool(options[CONF_PREHEAT]),
                    # the night plan sets back itself (until it ends: its heat-up after it may stop early)
                    bool(options[CONF_EARLY_STOP]) and (night is None or now >= night.end) and cold is None,
                )
        if kind is None or change is None:
            room.ahead = room.ahead_at = None
            return None
        room.ahead, room.ahead_at = kind, change.at.isoformat()
        return change.level, kind

    def _outdoor(self, data: DegreeDealerData, now: datetime) -> float | None:
        """The outdoor temperature the heating may be stopped by: not from a sensor that hangs."""
        entity_id = self.coordinator.options.get(CONF_OUTDOOR)
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is not None and state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN) and now - state.last_reported > SENSOR_SILENT:
            return None
        return data.outdoor

    def _distance(self) -> float | None:
        """How far away the nearest person is, in km."""
        state = self.hass.states.get(self.coordinator.options.get(CONF_DISTANCE) or "")
        try:
            value = float(state.state)  # type: ignore[union-attr]
            unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)  # type: ignore[union-attr]
            distance = DistanceConverter.convert(value, unit, UnitOfLength.KILOMETERS)
        except (AttributeError, TypeError, ValueError, HomeAssistantError):
            return None
        return distance if 0 <= distance < 50000 else None

    def _presence_of(self, entity_ids: list[str]) -> tuple[list[bool | None], datetime | None]:
        """Whether each presence entity says away (None: no answer), and the newest change of those that answer."""
        states = [self.hass.states.get(entity_id) for entity_id in entity_ids]
        flags = [is_away(state.entity_id, state.state) if state is not None else None for state in states]
        changed = max((state.last_changed for state in states if state is not None), default=None)
        return flags, changed

    def _update_presence(self, now: datetime) -> None:
        # no answer for hours must not keep a house cold that somebody has come home to (presence_state)
        flags, changed = self._presence_of(presence_entities(self.coordinator.options))
        self.away, self._silent_since, home = presence_state(self.away, self._silent_since, flags, changed, now)
        if self.coordinator.options[CONF_LEARN_RETURN]:
            self.absences.update(now, self.away, changed, home, self._silent_since is None)
        else:
            self.absences = Absences()  # switched off: forgotten
        if home:
            self.home_until = None
        if self.home_until is not None and now >= self.home_until:
            self.home_until = None
        if self.away and self.mode == MODE_AUTO:
            self.approach.update(now, self._distance(), float(self.coordinator.options[CONF_HOME_DISTANCE]))
        else:
            self.approach.reset()

    def _update_room_presence(self, now: datetime, config: dict[str, Any], room: RoomControl) -> None:
        """Whether the room's own presence entities say nobody is in it (the same rule as the house's). With none
        chosen the room is as it was before this existed."""
        entity_ids = list(config.get(ROOM_PRESENCE) or [])
        flags, changed = self._presence_of(entity_ids)
        silent_since = dt_util.parse_datetime(room.room_silent_since or "")
        room.room_away, silent_since, _ = presence_state(room.room_away, silent_since, flags, changed, now)
        room.room_silent_since = silent_since.isoformat() if silent_since is not None else None

    def _room_away(self, room: RoomControl) -> bool:
        """The room is away while its presence entities say nobody is in it. Only in automatic mode, and only
        when the house is not away, not arriving after a holiday and not on its way home (approach): those
        are the house's own rules. Home mode holds the room as it is. A person coming home heats the room at once."""
        return room.room_away and self.mode == MODE_AUTO and not self.away and self.home_until is None and self.approach.since is None

    def _update_holiday(self, now: datetime, data: DegreeDealerData) -> None:
        """End the holiday early enough for the house to be warm when it ends."""
        if self.mode != MODE_HOLIDAY or self.holiday_end is None:
            return
        lead = self.holiday_lead(data)
        if now >= self.holiday_end - timedelta(hours=lead):
            self.mode, self.home_until, self.holiday_end = MODE_AUTO, self.holiday_end + ARRIVAL_GRACE, None

    def _heat_up_lead(self, data: DegreeDealerData, kept: float, longest: float) -> float:
        """The hours the coldest room needs to its day temperature. kept: °C of a room without a measurement."""
        depth = 0.0
        for config in controlled_rooms(self.coordinator.options):
            comfort = self.room(config[ROOM_AREA]).comfort or DEFAULT_COMFORT
            reading = self._readings.get(config[ROOM_AREA])
            if not self.room(config[ROOM_AREA]).enabled or (reading is not None and (reading.heating_off or reading.opening_on)):
                continue  # it is not heated: however cold it is, the others need no longer for it
            measured = reading.temperature if reading is not None else None
            depth = max(depth, comfort - (measured if measured is not None else kept))
        rate = data.heat_up_rate or 1.0
        return min(depth / rate + recovery_lead(data.dead_time), longest) if depth > 0 else 0.0

    def _update_return(self, now: datetime, data: DegreeDealerData, house: HousePlan) -> None:
        """Heat up for the time somebody is usually back (returns.py). Once begun it goes on until RETURN_GRACE after it:
        a room that gets warmer needs less time, which must not stop it again."""
        since, begun = self.absences.since, self.absences.heated_for
        self.expected_return = self.absences.heated_for = None
        if not self.away or self.mode != MODE_AUTO or since is None or (expected := self.absences.expected(now)) is None:
            return
        if now >= expected + RETURN_GRACE:
            return
        self.expected_return = expected
        if in_window(expected, house.starts, house.ends) or level_at(house, expected, self.special_days()).away:
            return  # the plan has a low temperature then: nothing to heat up for
        if begun != since:
            day = plan_date(house, now)
            away = house.away[self.special_days().get(day, day.weekday())]
            if now < expected - timedelta(hours=self._heat_up_lead(data, away, PREHEAT_MAX)):
                return
        self.absences.heated_for = since

    def _away(self) -> str | None:
        """Why the house is kept lower for nobody being home, or None."""
        if self.mode == MODE_HOLIDAY:
            return "holiday"
        if self.mode == MODE_AWAY or (
            self.mode == MODE_AUTO and self.away and self.home_until is None and self.approach.since is None and self.absences.heated_for is None
        ):
            return "away"
        return None

    def outlook(self, now: datetime, data: DegreeDealerData | None) -> dict[str, Any]:
        """The house's plan for the next 3 days (outlook.py) with what is known now; nobody_home: the presence says
        nobody is home, which holds the house lower until somebody is (not in the plan: it is not known when)."""
        options = self.coordinator.options
        night, lowest = None, float(options[CONF_MIN_ROOM_TEMP])
        plan = (data.night_plan or data.night_preview) if data is not None else None
        if data is not None and data.window is not None and plan:
            recovery = dt_util.parse_datetime(plan.get("recovery_start") or "")
            night = PlannedNight(
                *data.window, float(plan.get("depth") or 0.0), recovery, data.night_plan is not None, dt_util.parse_datetime(plan.get("warm_at") or "")
            )
            if plan.get("lowest_room_temperature") is not None:
                lowest = float(plan["lowest_room_temperature"])  # the limit the night is fixed with
        after = None
        if data is not None and (ended := data.heat_after) and (start := dt_util.parse_datetime(ended.get("start") or "")) and (end := dt_util.parse_datetime(ended.get("end") or "")):
            # the night that has ended while it heats up after it (no preheat)
            after = PlannedNight(
                start,
                end,
                float(ended.get("depth") or 0.0),
                dt_util.parse_datetime(ended.get("recovery_start") or ""),
                True,
                dt_util.parse_datetime(ended.get("warm_at") or ""),
            )
        # the nights after the coming one, as they would be planned now (coordinator._later_nights): previews
        later = tuple(
            PlannedNight(
                start,
                end,
                float(item.get("depth") or 0.0),
                dt_util.parse_datetime(item.get("recovery_start") or ""),
                False,
                dt_util.parse_datetime(item.get("warm_at") or ""),
            )
            for item in (data.later_nights if data is not None else [])
            if (start := dt_util.parse_datetime(item.get("start") or "")) and (end := dt_util.parse_datetime(item.get("end") or ""))
        )
        mode = None
        if self.mode == MODE_HOLIDAY:
            holiday = float(options[CONF_HOLIDAY_TEMPERATURE])
            until = self.holiday_end
            if until is not None and data is not None:
                # it ends early enough for the house to be warm at its end (_update_holiday)
                until -= timedelta(hours=self._heat_up_lead(data, holiday, HOLIDAY_LEAD_MAX))
            mode = HouseMode("holiday", until, holiday)
        elif self.mode == MODE_AWAY:
            mode = HouseMode("away")
        rows = outlook(
            now,
            house_plan(options),
            self.special_days(),
            night,
            lowest,
            mode,
            data.cold_setback if data is not None else None,
            bool(options[CONF_SUMMER_STOP]) and self.summer.active,
            data.heat_up_rate if data is not None else None,
            recovery_lead(data.dead_time if data is not None else None),
            bool(options[CONF_PREHEAT]),
            after=after,
            later=later,
        )
        return {"rows": rows, "nobody_home": self.mode == MODE_AUTO and self._away() == "away"}

    @property
    def heating_for_return(self) -> bool:
        """A room is heated up now only because somebody is usually back soon: not while nothing is controlled, the
        heating rests for the summer, or the plan has a low temperature until then."""
        areas = [config[ROOM_AREA] for config in controlled_rooms(self.coordinator.options)]
        return self.enabled and self._guessed_home and any((plan := self.plans.get(area)) is not None and plan.reason in ("day", "preheat") for area in areas)

    @property
    def _guessed_home(self) -> bool:
        """The house counts as lived in, but only by the guess of the usual return: nobody is home yet."""
        return self.absences.heated_for is not None and self.mode == MODE_AUTO and self.away and self.home_until is None and self.approach.since is None

    def _first_offset(self, area_id: str, room: RoomControl, day: float, night: bool) -> None:
        """A new room keeps the temperature its thermostats have now, or had last: its offset from the plan."""
        if room.offset is None:
            current = room.comfort
            reading = self._readings.get(area_id)
            if current is None and not night and reading is not None and not reading.heating_off:
                current = reading.setpoint
            if current is None or current < DROP_SETPOINT_MIN:
                # the room's own, never the house's mean: a bedroom is not a bathroom
                current = self.coordinator.learner.room(area_id).day_setpoint
            # not known yet (the thermostats are not there): wait rather than guess
            if current is not None:
                room.offset = clamp(round((current - day) * 2) / 2, -OFFSET_MAX, OFFSET_MAX)
        if room.offset is not None:
            room.comfort = clamp(day + room.offset, 5.0, 30.0)

    # -- control ----------------------------------------------------------------------

    async def async_update(
        self, now: datetime, data: DegreeDealerData, readings: list[tuple[dict[str, Any], RoomReading]] | None = None
    ) -> None:
        """Work out every room's target, and with the switch on write what has changed."""
        async with self._lock:
            if readings is not None:
                self._readings = {room[ROOM_AREA]: reading for room, reading in readings}
            self._update_presence(now)
            self._update_holiday(now, data)
            self.summer.update(now, self._outdoor(data, now), float(self.coordinator.options[CONF_SUMMER_TEMPERATURE]))
            self._update_days_off(now)
            house, special = house_plan(self.coordinator.options), self.special_days()
            self._update_return(now, data, house)
            night = None
            # from the time now: the last calculation may be from before the night started or ended
            if data.window is not None and data.window[0] <= now < data.window[1]:
                plan = data.night_plan or {}
                recovery = dt_util.parse_datetime(plan.get("recovery_start") or "")
                night = Night(data.window[0], data.window[1], float(plan.get("depth") or 0.0), recovery, night_base(house, data.window[0], special))
            else:
                night = heating_after(data.heat_after, now, house, special)
            level = level_at(house, now if night is None else night.start - timedelta(minutes=1), special)
            if night is not None:
                # the night sets back from the evening's day temperature; an away period ends as it starts
                level = Level(False, level.day, level.day)
            morning = level_at(house, night.end, special) if night is not None else None
            status = {room.area_id: room for room in data.rooms}
            if self._writing():
                self._release_removed()
            calls = self._hand_back(now) if self.ready else []
            if self.ready:
                calls += self.valves.give_back_all({room[ROOM_AREA] for room in controlled_rooms(self.coordinator.options)} if self.enabled else set())
            self.heaters.update_prices(now)
            for config in controlled_rooms(self.coordinator.options):
                area_id = config[ROOM_AREA]
                self._update_room_presence(now, config, self.room(area_id))
                try:
                    calls += self._control_room(now, data, config, self.room(area_id), house, level, morning, night, status.get(area_id))
                except Exception:  # noqa: BLE001 - a fault in one room must not stop the others, nor leave its heater on
                    _LOGGER.exception("Controlling the thermostats of %s failed", area_id)
                    self.heaters.failed(area_id)
                    try:
                        calls += self._give_back({area_id}) if self.ready else []
                    except Exception:  # noqa: BLE001 - as above
                        _LOGGER.exception("Giving back the thermostats of %s failed", area_id)
            if self.ready:
                calls += self.heaters.finish()
                try:
                    unsettled = level.away or self._away() is not None or self._guessed_home or (bool(self.coordinator.options[CONF_SUMMER_STOP]) and self.summer.active)
                    calls += self.plant.update(now, data, self._readings, night is not None, unsettled)
                except Exception:  # noqa: BLE001 - as a room: the thermostats go on
                    _LOGGER.exception("Controlling the heating plant failed")
                    calls += self.plant.suspend(now, stopping=False)
            if calls:
                # stored first: after a crash the setpoints sent must not look like changes by hand
                await self.async_save()
                await asyncio.gather(*calls)
            self._update_issue()
            self._update_plant_issues()
            try:
                self.ahead = self.outlook(now, data)
            except Exception:  # noqa: BLE001 - only shown: it must not stop the control
                _LOGGER.exception("Working out the plan for the next 3 days failed")
                self.ahead = {"rows": [], "nobody_home": False, "failed": True}
            if not self.closed:
                self._store.async_delay_save(self.to_dict, SAVE_DELAY)

    def _control_room(
        self,
        now: datetime,
        data: DegreeDealerData,
        config: dict[str, Any],
        room: RoomControl,
        house: HousePlan,
        level: Level,
        morning: Level | None,
        night: Night | None,
        status: RoomStatus | None,
    ) -> list[Any]:
        """The room's new target; the writes it needs, as coroutines."""
        options = self.coordinator.options
        area_id = config[ROOM_AREA]
        reading = self._readings.get(area_id)
        self._first_offset(area_id, room, level.day, night is not None)
        if room.comfort is None:
            return []
        away_reason = self._away()
        if away_reason is None and self._room_away(room):
            # the house's own away or holiday wins over the room's presence (above)
            away_reason = "room_away"
        # a cold spell keeps the away periods within the setback of the day temperature; not in a holiday
        cold = data.cold_setback if away_reason != "holiday" else None
        away = None
        if away_reason in ("away", "room_away"):
            day = plan_date(house, now)
            away = house.away[self.special_days().get(day, day.weekday())] + (room.offset or 0.0)
        elif away_reason == "holiday":
            away = float(options[CONF_HOLIDAY_TEMPERATURE])
        temperature = reading.temperature if reading is not None else None
        floor = hold_floor(room, status.mould_min_temperature if status is not None else None, now, night is not None)
        # a running night keeps the limit it was fixed with, also while it heats up after its end
        running = data.heat_after if night is not None and now >= night.end else data.night_plan
        fixed = (running or {}).get("lowest_room_temperature") if night is not None else None
        lowest = float(options[CONF_MIN_ROOM_TEMP] if fixed is None else fixed)
        plan = plan_room(
            room,
            now,
            level,
            night,
            away,
            away_reason or "",
            floor,
            lowest,
            self._ahead(now, data, room, house, night, level, floor, temperature, status, cold),
            self._summer(area_id, temperature, max(lowest, floor or lowest)),
            morning,
            cold,
        )
        held = hold_override(room, plan, now, options[CONF_OVERRIDE_MODE], float(options[CONF_OVERRIDE_HOURS]), self._away() is not None or self._guessed_home)
        boost = hold_boost(room, now)
        self.plans[area_id] = plan
        target = step_up(room, plan, now, temperature, options[CONF_RECOVERY_MODE] == RECOVERY_STEPS)
        set_target(room, next((value for value in (boost, held) if value is not None), target), now)
        self.target_sources[area_id] = "boost" if boost is not None else "manual" if held is not None else "plan"
        # the heating is stopped, unless somebody wants the room warm
        resting = plan.reason == "summer" and boost is None and held is None
        if not self.enabled:
            # nothing was sent: what the thermostats show later is not a change by hand
            room.thermostats = {}
            return []

        window_open = reading is not None and reading.window_open
        if (
            options[CONF_DROP_LOWERS]
            and not config.get(ROOM_OPENINGS)
            and status is not None
            and status.window_drop
            and temperature is not None
            and temperature > max(lowest, floor or lowest)
        ):
            window_open = True  # by the fall of the temperature: half an hour after the last one
        if not self._writing():
            return []
        states = {}
        for entity_id in self._thermostats(config):
            state = self.hass.states.get(entity_id)
            if state is not None and self._heats(state):
                states[entity_id] = state
        exercising = exercise(
            room,
            now,
            bool(options[CONF_EXERCISE]) and bool(states) and room.enabled and not window_open,
            any(other is not room and other.exercise_since is not None for other in self.rooms.values()),
            reading.valve_min if reading is not None else None,
        )
        if not window_open and not exercising:
            self._take_manual(area_id, room, states, plan, now, resting)
            resting = resting and room.override is None
        backup, heater_calls = self._extra_heat(now, config, room, reading, status, window_open, resting, away_reason is not None)
        exact = room.target
        if options[CONF_REGULATION] and room.enabled and not resting and room.target is not None:
            offset = regulate(
                room,
                now,
                self._trusted(reading, now),
                # the opening sent is not a valve that cannot open further: the thermostat may hold it back
                reading.demand if reading and not room.valve_driven else None,
                window_open or exercising or backup > 0 or (reading is not None and reading.heater_on) or status is not None and (status.window_open or status.extra_heat),
            )
            exact = room.target + offset
        at_once = window_open or resting or not room.enabled
        held_open = False
        if at_once:
            # a window only remembered (its contact does not answer, openings.py) is not a reason to let the room
            # fall below its lowest temperature or mould limit: held there, not at the frost setpoint
            held_open = reading is not None and reading.window_held and room.enabled and not resting and room.target is not None
            exact = max(FROST, min(max(lowest, floor or lowest), room.target)) if held_open and room.target is not None else FROST
        elif exact is not None and backup:
            exact = max(exact - backup, FROST)
        # what the radiators should give, without the regulation's offset: the valves go by the room's own sensor
        goal = exact if at_once else room.target if not backup or room.target is None else max(room.target - backup, FROST)
        disturbed = at_once or backup > 0 or (reading is not None and reading.heater_on) or (status is not None and (status.window_open or status.extra_heat))
        driven, valve_calls = self.valves.update_room(
            now, config, room, self._trusted(reading, now, VALVE_SILENT), len(states) == len(self._thermostats(config)) > 0, goal, disturbed or exercising, exercising, at_once
        )
        if driven and not at_once and goal is not None:
            # only the slow part of the regulation (a thermostat that measures too warm): the valve does the rest, and every
            # setpoint sent costs battery
            exact = min(goal + (room.integral if options[CONF_REGULATION] else 0.0) + VALVE_MARGIN, TARGET_MAX)
        # the radiators are set back, or get the room back, as soon as the extra heat source runs or stops
        changed = {entity_id for entity_id in states if room.backup.get(entity_id, 0.0) != backup or driven != room.valve_driven} if not at_once else set()
        room.valve_driven = driven
        room.backup = {entity_id: backup for entity_id in states} if backup else {}
        if exercising and exact is not None:
            warmest = max(exact, room.target or exact, temperature if temperature is not None else exact)
            exact, at_once = min(warmest + EXERCISE_RAISE, TARGET_MAX), True
        calls = []
        for entity_id, state in states.items():
            if (sent := self._decide(entity_id, room, state, exact, at_once or entity_id in changed, now, exercising)) is not None:
                room.thermostats[entity_id].held = held_open
                calls.append(self._async_send(entity_id, *sent, state))
        return heater_calls + valve_calls + calls

    def _extra_heat(
        self,
        now: datetime,
        config: dict[str, Any],
        room: RoomControl,
        reading: RoomReading | None,
        status: RoomStatus | None,
        window_open: bool,
        resting: bool,
        away: bool,
    ) -> tuple[float, list[Any]]:
        """The room's extra heat source (heater_control.py): how far below the target the radiators are set, and its calls."""
        blocked = None
        if not room.enabled:
            blocked = "room_off"
        elif resting:
            blocked = "summer"
        elif self._guessed_home:
            blocked = "nobody_home"  # a guess starts no source, one with its own thermostat neither
        elif window_open or (reading is not None and reading.opening_on) or (status is not None and status.window_open):
            blocked = "window"
        elif status is not None and status.extra_heat:
            blocked = "other_heat"
        sources = reading.temperature_sources if reading is not None else []
        return self.heaters.update_room(now, config, self._trusted(reading, now), sources, room.target, blocked, away)

    def _summer(self, area_id: str, temperature: float | None, lowest: float) -> bool:
        """Whether the room's heating rests for the summer. A room that gets too cold is heated all the same,
        and so is one without a temperature: nobody would notice."""
        if not self.coordinator.options[CONF_SUMMER_STOP] or not self.summer.active or temperature is None:
            return False
        resting = (plan := self.plans.get(area_id)) is not None and plan.reason == "summer"
        return temperature >= lowest + (0.0 if resting else 0.5)

    @staticmethod
    def _heats(state: State) -> bool:
        """One that does not answer, is switched off or cools (an air conditioner) is left alone."""
        if state.state == HVACMode.AUTO:
            return HVACMode.COOL not in (state.attributes.get(ATTR_HVAC_MODES) or [])
        return state.state == HVACMode.HEAT

    def _writing(self) -> bool:
        return self.enabled and self.ready

    def _trusted(self, reading: RoomReading | None, now: datetime, silent: timedelta = SENSOR_SILENT) -> float | None:
        """The room temperature the regulation may use: from the room's own sensors, still reporting."""
        if reading is None or reading.temperature is None or not reading.temperature_sources:
            return None
        for entity_id in reading.temperature_sources:
            state = self.hass.states.get(entity_id)
            if entity_id.startswith("climate.") or state is None or now - state.last_reported > silent:
                return None
        return reading.temperature

    def _limits(self, state: State) -> tuple[str, float, float, float]:
        """The unit, step and lowest and highest setpoint of a thermostat."""
        unit = self.hass.config.units.temperature_unit

        def number(key: str, default: float) -> float:
            try:
                return float(state.attributes[key])
            except (KeyError, TypeError, ValueError):
                return default

        fahrenheit = unit == UnitOfTemperature.FAHRENHEIT
        step = number(ATTR_TARGET_TEMP_STEP, 1.0 if fahrenheit else 0.5)
        low, high = number(ATTR_MIN_TEMP, 41.0 if fahrenheit else 5.0), number(ATTR_MAX_TEMP, 86.0 if fahrenheit else 30.0)
        step = step if step > 0 else 0.5
        # Home Assistant shows a climate entity's °F in whole degrees
        return unit, max(step, 1.0) if fahrenheit else step, low, high

    @staticmethod
    def _reported(state: State) -> float | None:
        try:
            return float(state.attributes[ATTR_TEMPERATURE])
        except (KeyError, TypeError, ValueError):
            return None

    def _take_manual(self, area_id: str, room: RoomControl, states: dict[str, State], plan: Plan, now: datetime, resting: bool) -> None:
        """A setpoint changed at the thermostat (or in its app) moves the room's target as much, until
        the plan's next change. One below 10 °C is the thermostat's own window mode or frost: it is
        left alone and is no wish for a 5 °C room. resting: the heating is stopped for the summer, so a
        thermostat turned up from Degree Dealer's own frost setpoint is a wish for that temperature."""
        if not room.enabled or room.target is None:
            return
        for entity_id, state in states.items():
            thermostat = room.thermostats.get(entity_id)
            reported = self._reported(state)
            if thermostat is None or thermostat.sent is None or thermostat.exercise or reported is None:
                continue
            unit, step, _, _ = self._limits(state)
            if not changed_by_hand(thermostat, now, reported, step):
                continue
            shown = TemperatureConverter.convert(reported, unit, UnitOfTemperature.CELSIUS)
            was = TemperatureConverter.convert(thermostat.sent, unit, UnitOfTemperature.CELSIUS)
            if shown < DROP_SETPOINT_MIN or (was < DROP_SETPOINT_MIN and not resting) or self._opened_late(thermostat, reported, step, now):
                continue
            # from the target it was sent for: the plan may have changed since
            target = was if was < DROP_SETPOINT_MIN or thermostat.held else thermostat.target if thermostat.target is not None else room.target
            thermostat.sent, thermostat.sent_at = reported, now.isoformat()
            thermostat.confirmed, thermostat.pending, thermostat.asked, thermostat.held = True, [], None, False
            self._override(room, round(target + shown - was, 2), plan, now)
            # the change by hand is what sets the target now (it may have ended a boost): told as manual, the target is unchanged
            self.target_sources[area_id] = "manual"
            thermostat.target = room.target
            return  # the room's other thermostats follow

    @staticmethod
    def _opened_late(thermostat: ThermostatState, reported: float, step: float, now: datetime) -> bool:
        """It shows the valve exercise's setpoint after the exercise: Degree Dealer's own, taken late."""
        at = dt_util.parse_datetime(thermostat.opened_at or "")
        return (
            thermostat.opened is not None
            and at is not None
            and now - at < FROST_LATE
            and abs(reported - thermostat.opened) < step / 2 + 0.01
            and thermostat.frost_tries < MAX_TRIES
        )

    def _decide(
        self, entity_id: str, room: RoomControl, state: State, exact: float, at_once: bool, now: datetime, exercising: bool = False
    ) -> tuple[float, str] | None:
        reported = self._reported(state)
        if reported is None:
            return None
        unit, step, low, high = self._limits(state)
        thermostat = room.thermostats.setdefault(entity_id, ThermostatState())
        raw = clamp(TemperatureConverter.convert(exact, UnitOfTemperature.CELSIUS, unit), low, high)
        wanted = to_step(raw, step, low, high)
        frost = TemperatureConverter.convert(DROP_SETPOINT_MIN, UnitOfTemperature.CELSIUS, unit)
        # a new target this thermostat has not been sent, also when it was offline or Home Assistant
        # was starting as the target changed; below frost: the window is closed or the room on again
        planned = at_once or thermostat.held or thermostat.target != room.target or (thermostat.sent is not None and thermostat.sent < frost)
        own_schedule = state.state == HVACMode.AUTO and HVACMode.HEAT in (state.attributes.get(ATTR_HVAC_MODES) or [])
        if (thermostat.sent is None and own_schedule) or thermostat.exercise != exercising:
            # taken over from its own schedule, also when it shows the right setpoint just now; or the valve
            # exercise begins or ends, whatever the thermostat shows
            thermostat.exercise = exercising
            if exercising:
                thermostat.opened, thermostat.opened_at, thermostat.frost_tries = wanted, now.isoformat(), 0
            if exact == FROST:
                thermostat.frost_at, thermostat.frost_tries = now.isoformat(), 0
            mark_sent(thermostat, now, wanted, step, reported)
            thermostat.target = room.target
            return wanted, unit
        decision = decide(thermostat, now, wanted, raw, reported, step, planned)
        if decision.manual:
            shown = TemperatureConverter.convert(reported, unit, UnitOfTemperature.CELSIUS)
            was = TemperatureConverter.convert(thermostat.sent or reported, unit, UnitOfTemperature.CELSIUS)
            # Degree Dealer's own frost setpoint was changed (a window still open, a room off): theirs
            # stays until the plan sends again. The thermostat's own window mode is left alone
            frost_at = dt_util.parse_datetime(thermostat.frost_at or "")
            late = (
                exact > DROP_SETPOINT_MIN
                and frost_at is not None
                and now - frost_at < FROST_LATE
                # FROST as this thermostat can hold it
                and abs(reported - to_step(TemperatureConverter.convert(FROST, UnitOfTemperature.CELSIUS, unit), step, low, high)) < step / 2 + 0.01
                and thermostat.frost_tries < MAX_TRIES
            )
            if late or self._opened_late(thermostat, reported, step, now):
                thermostat.frost_tries += 1  # a few times: one that stays there is in its own frost mode
            elif not (was < DROP_SETPOINT_MIN <= shown and exact > DROP_SETPOINT_MIN):
                return None
        elif not decision.send:
            has_it = abs((thermostat.asked if thermostat.asked is not None else reported) - wanted) < step / 2 + 0.01
            if thermostat.confirmed and has_it:
                thermostat.target = room.target  # it has it already
            return None
        thermostat.target = room.target
        after_frost = thermostat.sent is not None and thermostat.sent < frost
        mark_sent(thermostat, now, wanted, step, reported)
        if exact == FROST or after_frost:
            # it may still show FROST for a while, however long the window was open
            thermostat.frost_at, thermostat.frost_tries = now.isoformat(), 0
        return wanted, unit

    async def _async_send(self, entity_id: str, wanted: float, unit: str, state: State) -> bool:
        data: dict[str, Any] = {ATTR_ENTITY_ID: entity_id, ATTR_TEMPERATURE: wanted}
        if state.state == HVACMode.AUTO and HVACMode.HEAT in (state.attributes.get(ATTR_HVAC_MODES) or []):
            # the thermostat's own schedule would change the setpoint back
            data[ATTR_HVAC_MODE] = HVACMode.HEAT
        try:
            async with asyncio.timeout(CALL_TIMEOUT):
                await self.hass.services.async_call(CLIMATE_DOMAIN, SERVICE_SET_TEMPERATURE, data, blocking=True)
            return True
        except TimeoutError:
            _LOGGER.warning("%s did not answer within %s seconds", entity_id, CALL_TIMEOUT)
        except (HomeAssistantError, ValueError) as err:
            _LOGGER.warning("Could not set %s to %s %s: %s", entity_id, wanted, unit, err)
        except Exception:  # noqa: BLE001 - one thermostat's integration must not stop the other rooms
            _LOGGER.exception("Could not set %s to %s %s", entity_id, wanted, unit)
        return False

    def _hand_back(self, now: datetime) -> list[Any]:
        """Give the thermostats no longer controlled the day temperature, also with the switch off: again
        after a failure or once one that was offline is back, unless somebody has set it meanwhile."""
        controlled = {item for room in controlled_rooms(self.coordinator.options) for item in room[ROOM_CLIMATES]} if self.enabled else set()
        calls = []
        for entity_id, item in list(self.handing.items()):
            state = self.hass.states.get(entity_id)
            if entity_id in controlled or item.expired(now):
                del self.handing[entity_id]
                continue
            if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                continue
            reported = self._reported(state)
            if reported is None and self._heats(state):
                continue  # just back: its setpoint is not there yet
            unit, step, low, high = self._limits(state)
            wanted = to_step(TemperatureConverter.convert(item.temperature, UnitOfTemperature.CELSIUS, unit), step, low, high)
            if (
                not self._heats(state)
                or reported is None
                # one with a setpoint still on its way to it gets the day temperature in any case
                or (abs(reported - wanted) < step / 2 + 0.01 and (item.sent or not item.on_the_way))
                or all(abs(reported - value) >= step / 2 + 0.01 for value in item.shown)
            ):
                del self.handing[entity_id]
                continue
            if not item.due(now):
                continue
            item.tries, item.tried_at = item.tries + 1, now.isoformat()
            calls.append(self._async_hand_back(entity_id, wanted, unit, state))
        return calls

    async def _async_hand_back(self, entity_id: str, wanted: float, unit: str, state: State) -> None:
        sent = await self._async_send(entity_id, wanted, unit, state)
        if (item := self.handing.get(entity_id)) is not None:
            item.sent = sent  # done once the thermostat shows it

    def _update_issue(self) -> None:
        self._update_valve_issue()
        issue_id = f"{ISSUE}_{self.entry_id}"
        if rejecting := self.rejecting():
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE,
                translation_placeholders={"thermostats": ", ".join(rejecting)},
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    def _update_plant_issues(self) -> None:
        for key, entity_id in ((ISSUE_PLANT, self.plant.not_kept), (ISSUE_BOILER, self.plant.not_answering)):
            issue_id = f"{key}_{self.entry_id}"
            if entity_id:
                ir.async_create_issue(
                    self.hass,
                    DOMAIN,
                    issue_id,
                    is_fixable=False,
                    severity=ir.IssueSeverity.WARNING,
                    translation_key=key,
                    translation_placeholders={"entity": entity_id},
                )
            else:
                ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    def _update_valve_issue(self) -> None:
        issue_id = f"{ISSUE_VALVE}_{self.entry_id}"
        areas = {room[ROOM_AREA] for room in controlled_rooms(self.coordinator.options)} if self.enabled else set()
        if valves := self.valves.not_keeping(areas):
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_VALVE,
                translation_placeholders={"valves": ", ".join(valves)},
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    # -- changes by the user ----------------------------------------------------------

    def _override(self, room: RoomControl, target: float, plan: Plan, now: datetime) -> None:
        set_override(room, now, target, plan.key)
        assert room.override is not None
        set_target(room, room.override, now)
        note_manual(room, now, room.override, plan.reason)

    async def _async_changed(self) -> None:
        """Apply a change at once, with the last calculation, and store it."""
        if self.coordinator.data is not None:
            await self.async_update(dt_util.now(), self.coordinator.data)
        await self.async_save()
        self.coordinator.async_update_listeners()

    async def async_set_enabled(self, enabled: bool) -> None:
        if self.enabled and not enabled:
            await self.async_release()
        self.enabled = enabled
        await self._async_changed()

    async def async_release(self) -> None:
        """Hand the thermostats back at the day temperature: none is left on a night setback, at frost
        for a window or with an offset nobody corrects any more."""
        async with self._lock:
            await self.heaters.async_stop_all()
            for room in self.rooms.values():
                self._release(room, set())
            self.enabled = False
            for item in self.handing.values():
                item.tried_at = None  # now, also one that has failed before
            if calls := self._hand_back(dt_util.now()) + self.valves.give_back_all(retry=True):
                await asyncio.gather(*calls)

    def _release(self, room: RoomControl, keep: set[str]) -> None:
        """Stop controlling the room's thermostats that are not in keep; _hand_back writes to them."""
        for entity_id in [entity_id for entity_id in room.thermostats if entity_id not in keep]:
            known = room.thermostats.pop(entity_id)
            if room.comfort is None or known.sent is None:
                continue
            state = self.hass.states.get(entity_id)
            reported = self._reported(state) if state is not None else None
            shown = [value for value in (known.sent, *known.pending, reported) if value is not None]
            self.handing[entity_id] = HandBack(room.comfort, dt_util.now().isoformat(), shown, not known.confirmed)
        if not keep:
            clear_override(room)
            room.exercise_since = None

    def _release_removed(self) -> None:
        """Rooms and thermostats taken out of the control in the settings are handed back too."""
        controlled = {room[ROOM_AREA]: set(room[ROOM_CLIMATES]) for room in controlled_rooms(self.coordinator.options)}
        for area_id, room in self.rooms.items():
            self._release(room, controlled.get(area_id, set()))

    def holiday_lead(self, data: DegreeDealerData | None) -> float:
        """The hours before a holiday's end from which the house heats up early for it (as _update_holiday)."""
        if data is None:
            return 0.0
        return self._heat_up_lead(data, float(self.coordinator.options[CONF_HOLIDAY_TEMPERATURE]), HOLIDAY_LEAD_MAX)

    def house_fields(self) -> dict[str, Any]:
        """What the change tool may write, as it is now: the house mode and its end, and each room's boost and hand change."""
        keys = ("boost", "boost_until", "override", "override_key", "override_at", "override_until")
        return {
            "mode": self.mode,
            "holiday_end": self.holiday_end,
            "home_until": self.home_until,
            "rooms": {area: {key: getattr(room, key) for key in keys} for area, room in self.rooms.items()},
        }

    async def async_set_holiday(self, end: datetime) -> None:
        """The holiday and its end as one change with one update: the mode is never left without its end."""
        self.mode, self.holiday_end, self.home_until = MODE_HOLIDAY, end, None
        await self._async_changed()

    async def async_restore_house(self, part: dict[str, Any]) -> None:
        """Put back the parts of what house_fields() returned that a change wrote, with one update."""
        if "mode" in part:
            self.mode, self.holiday_end, self.home_until = part["mode"], part["holiday_end"], part["home_until"]
        for area, fields in part.get("rooms", {}).items():
            if (room := self.rooms.get(area)) is not None:
                for key, value in fields.items():
                    setattr(room, key, value)
        await self._async_changed()

    async def async_set_mode(self, mode: str) -> None:
        self.mode = mode
        self.home_until = None
        if mode == MODE_HOLIDAY and self.holiday_end is not None and self.holiday_end <= dt_util.now():
            self.holiday_end = None  # an old one would end the holiday at once
        await self._async_changed()

    async def async_set_holiday_end(self, end: datetime) -> None:
        self.holiday_end = end
        await self._async_changed()

    async def async_set_target(self, area_id: str, target: float, until: datetime | None = None) -> None:
        """A change on the room's climate entity: until the plan's next change, or its own end."""
        room = self.room(area_id)
        if (plan := self.plans.get(area_id)) is not None:
            # the target itself is set by the update that follows, which then writes at once
            # one with its own end is an automation's or for once: no hint for the weekly plan
            if until is None and (room.target is None or abs(target - room.target) > 0.01):
                note_manual(room, dt_util.now(), target, plan.reason)
            # bound to the plan as the update works it out: this one may be from before a change
            set_override(room, dt_util.now(), target, None)
            room.override_until = until.isoformat() if until is not None else None
        await self._async_changed()

    async def async_resume_plan(self, area_id: str) -> None:
        clear_override(self.room(area_id))
        await self._async_changed()

    def boost_base(self, area_id: str) -> float | None:
        """The base of a boost: the room's target now, or its day temperature when the heating rests (frost)."""
        room, plan = self.room(area_id), self.plans.get(area_id)
        if room.target is not None and room.target >= DROP_SETPOINT_MIN and (plan is None or plan.reason != "off"):
            return room.target
        return room.comfort

    async def async_set_boost(self, area_id: str, on: bool) -> None:
        """Extra heat for the chosen time, from the room's target now; then back to what it was."""
        room, options = self.room(area_id), self.coordinator.options
        if not on:
            room.boost = room.boost_until = None
        elif room.boost is None:
            base = self.boost_base(area_id)
            if base is not None:
                room.boost = clamp(base + float(options[CONF_BOOST_RAISE]), 5.0, TARGET_MAX)
                room.boost_until = (dt_util.now() + timedelta(minutes=float(options[CONF_BOOST_MINUTES]))).isoformat()
        await self._async_changed()

    async def async_set_room_enabled(self, area_id: str, enabled: bool) -> None:
        self.room(area_id).enabled = enabled
        await self._async_changed()

    async def async_set_offset(self, area_id: str, offset: float) -> None:
        """How much warmer than the weekly plan the room is kept."""
        self.room(area_id).offset = offset
        await self._async_changed()
