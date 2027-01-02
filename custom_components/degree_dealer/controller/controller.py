"""The thermostat control of one entry: storage, start and stop, the update and the plan for the next days."""
from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from dataclasses import asdict
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import CALLBACK_TYPE, Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from ..const import (
    CONF_EARLY_STOP,
    CONF_HOLIDAY_TEMPERATURE,
    CONF_MIN_ROOM_TEMP,
    CONF_OUTDOOR,
    CONF_PREHEAT,
    CONF_SUMMER_STOP,
    CONF_SUMMER_TEMPERATURE,
    DOMAIN,
    ROOM_AREA,
    ROOM_HEATER,
    SAVE_DELAY,
)
from ..automation import Approach, SummerStop
from ..control import (
    HOLIDAY_LEAD_MAX,
    HOUSE_MODES,
    MODE_AUTO,
    MODE_AWAY,
    MODE_HOLIDAY,
    Night,
    Plan,
    HandBack,
    RoomControl,
    note_reported,
    plan_temperature,
)
from ..model import recovery_lead
from ..outlook import HouseMode, PlannedNight, outlook
from ..heater_control import STOP_TIMEOUT, HeaterControl, heater_rooms
from ..returns import Absences
from ..plant_control import STOP_TIMEOUT as PLANT_STOP_TIMEOUT, PlantControl
from ..valves import ValveControl
from ..weekly import (
    EARLY_STOP,
    PREHEAT,
    Change,
    HousePlan,
    Level,
    act_ahead,
    house_plan,
    level_at,
    next_change,
    night_base,
)
from .rooms import SENSOR_SILENT, ControllerRooms, controlled_rooms
from .presence import ControllerPresence
from .commands import ControllerCommands
from .issues import ControllerIssues

if TYPE_CHECKING:
    from ..coordinator import DegreeDealerCoordinator, DegreeDealerData, RoomReading, RoomStatus

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1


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


class ThermostatController(ControllerRooms, ControllerPresence, ControllerCommands, ControllerIssues):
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

    def _summer(self, area_id: str, temperature: float | None, lowest: float) -> bool:
        """Whether the room's heating rests for the summer. A room that gets too cold is heated all the same,
        and so is one without a temperature: nobody would notice."""
        if not self.coordinator.options[CONF_SUMMER_STOP] or not self.summer.active or temperature is None:
            return False
        resting = (plan := self.plans.get(area_id)) is not None and plan.reason == "summer"
        return temperature >= lowest + (0.0 if resting else 0.5)
