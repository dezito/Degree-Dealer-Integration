"""Thermostat control: works out each room's target and writes it to the room's thermostats.

Nothing is written until the *Control thermostats* switch is on. The coordinator runs it after each
calculation (every 5 minutes); a change by the user (a room's temperature, the house mode, the
switch) runs it at once. The targets go back into the learning (coordinator._room).
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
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
from homeassistant.const import ATTR_ENTITY_ID, ATTR_TEMPERATURE, STATE_UNAVAILABLE, STATE_UNKNOWN, UnitOfTemperature
from homeassistant.core import CALLBACK_TYPE, Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from .const import (
    CONF_AWAY_TEMPERATURE,
    CONF_HOLIDAY_TEMPERATURE,
    CONF_MIN_ROOM_TEMP,
    CONF_PRESENCE,
    CONF_RECOVERY_MODE,
    CONF_REGULATION,
    CONF_ROOMS,
    DOMAIN,
    ROOM_AREA,
    ROOM_CLIMATES,
    ROOM_CONTROL,
    ROOM_SCHEDULE,
    SAVE_DELAY,
)
from .control import (
    ARRIVAL_GRACE,
    AWAY_DELAY,
    PRESENCE_SILENT,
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
    decide,
    hold_floor,
    is_away,
    mark_sent,
    note_manual,
    note_reported,
    plan_room,
    regulate,
    set_target,
    step_up,
    to_step,
)
from .learning import DROP_SETPOINT_MIN
from .model import recovery_lead

if TYPE_CHECKING:
    from .coordinator import DegreeDealerCoordinator, DegreeDealerData, RoomReading, RoomStatus

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
CALL_TIMEOUT = 20  # seconds
DEFAULT_COMFORT = 21.0  # °C, only for the lead of a holiday's end
DEFAULT_REDUCED = 3.0  # K below the day temperature
# a room sensor that has not reported for this long does not regulate: a value that hangs would
# drive the offset to its limit
SENSOR_SILENT = timedelta(hours=6)
ISSUE = "thermostat_not_accepting"


def controlled_rooms(options: dict[str, Any]) -> list[dict[str, Any]]:
    """The rooms Degree Dealer controls once the switch is on."""
    return [room for room in options.get(CONF_ROOMS, []) if room.get(ROOM_CLIMATES) and room.get(ROOM_CONTROL, True)]


def has_thermostats(options: dict[str, Any]) -> bool:
    """The control's own entities are there with any thermostat: with every room taken out, the switch must
    still be there to turn off."""
    return any(room.get(ROOM_CLIMATES) for room in options.get(CONF_ROOMS, []))


def room_unique_id(entry_id: str, area_id: str, key: str) -> str:
    return f"{entry_id}_room_{area_id}_{key}"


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
        # home though the presence entity says nobody is: after a holiday's end
        self.home_until: datetime | None = None
        self.away = False
        self.rooms: dict[str, RoomControl] = {}
        self.plans: dict[str, Plan] = {}
        # thermostats taken out of the control that have not got the day temperature yet
        self.handing: dict[str, HandBack] = {}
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
            "rooms": {area: room.to_dict() for area, room in self.rooms.items()},
            "handing": {entity_id: asdict(item) for entity_id, item in self.handing.items()},
        }

    async def async_save(self) -> None:
        await self._store.async_save(self.to_dict())

    async def async_close(self) -> None:
        """Unloading: let a running update finish, then store; nothing is written or stored after."""
        async with self._lock:
            self.ready, self.closed = False, True
            await self.async_save()

    @callback
    def async_track(self) -> CALLBACK_TYPE:
        """Note when a thermostat takes what was sent, at the moment it does: a change by hand before the
        next update would otherwise look like a setpoint it has not taken yet."""
        entity_ids = [entity_id for room in controlled_rooms(self.coordinator.options) for entity_id in self._thermostats(room)]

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

        return async_track_state_change_event(self.hass, entity_ids, changed)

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

    def _schedule(self, config: dict[str, Any]) -> tuple[bool | None, float | None]:
        """Whether the room's weekly schedule is on, and the temperature its block gives."""
        state = self.hass.states.get(config.get(ROOM_SCHEDULE) or "")
        if state is None or state.state not in ("on", "off"):
            return None, None
        try:
            block = float(state.attributes[ATTR_TEMPERATURE])
        except (KeyError, TypeError, ValueError):
            return state.state == "on", None
        block = TemperatureConverter.convert(block, self.hass.config.units.temperature_unit, UnitOfTemperature.CELSIUS)
        return state.state == "on", clamp(block, 5.0, 30.0)

    def _update_presence(self, now: datetime) -> None:
        entity_id = self.coordinator.options.get(CONF_PRESENCE)
        state = self.hass.states.get(entity_id) if entity_id else None
        gone = is_away(entity_id, state.state) if state is not None else None
        if not entity_id or gone is False:
            self.away = False
            if gone is False:
                self.home_until = None
        elif gone and now - state.last_changed >= AWAY_DELAY:
            self.away = True
        # no answer, or not gone for long: as it was (a restart must not call the house home or away),
        # but no answer for hours must not keep a house cold that somebody has come home to
        self._silent_since = (self._silent_since or now) if entity_id and gone is None else None
        if self._silent_since is not None and now - self._silent_since >= PRESENCE_SILENT:
            self.away = False
        if self.home_until is not None and now >= self.home_until:
            self.home_until = None

    def _update_holiday(self, now: datetime, data: DegreeDealerData) -> None:
        """End the holiday early enough for the house to be warm when it ends."""
        if self.mode != MODE_HOLIDAY or self.holiday_end is None:
            return
        temperature = float(self.coordinator.options[CONF_HOLIDAY_TEMPERATURE])
        depth = 0.0
        for config in controlled_rooms(self.coordinator.options):
            comfort = self.room(config[ROOM_AREA]).comfort or DEFAULT_COMFORT
            reading = self._readings.get(config[ROOM_AREA])
            measured = reading.temperature if reading is not None else None
            depth = max(depth, comfort - (measured if measured is not None else temperature))
        rate = data.heat_up_rate or 1.0
        lead = min(depth / rate + recovery_lead(data.dead_time), HOLIDAY_LEAD_MAX) if depth > 0 else 0.0
        if now >= self.holiday_end - timedelta(hours=lead):
            self.mode, self.home_until, self.holiday_end = MODE_AUTO, self.holiday_end + ARRIVAL_GRACE, None

    def _away(self) -> tuple[float | None, str]:
        options = self.coordinator.options
        if self.mode == MODE_HOLIDAY:
            return float(options[CONF_HOLIDAY_TEMPERATURE]), "holiday"
        if self.mode == MODE_AWAY or (self.mode == MODE_AUTO and self.away and self.home_until is None):
            return float(options[CONF_AWAY_TEMPERATURE]), "away"
        return None, "away"

    def _first_temperatures(self, area_id: str, room: RoomControl, night: bool) -> None:
        """A new room keeps the day temperature its thermostats have now, or had last."""
        if room.comfort is None:
            reading = self._readings.get(area_id)
            current = None if night or reading is None or reading.heating_off else reading.setpoint
            if current is None or current < DROP_SETPOINT_MIN:
                # the room's own, never the house's mean: a bedroom is not a bathroom
                current = self.coordinator.learner.room(area_id).day_setpoint
            # not known yet (the thermostats are not there): wait rather than guess
            if current is not None:
                room.comfort = clamp(round(current * 2) / 2, 5.0, 30.0)
        if room.reduced is None and room.comfort is not None:
            room.reduced = max(room.comfort - DEFAULT_REDUCED, 5.0)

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
            night = None
            # from the time now: the last calculation may be from before the night started or ended
            if data.window is not None and data.window[0] <= now < data.window[1]:
                plan = data.night_plan or {}
                recovery = dt_util.parse_datetime(plan.get("recovery_start") or "")
                night = Night(data.window[0], data.window[1], float(plan.get("depth") or 0.0), recovery)
            status = {room.area_id: room for room in data.rooms}
            if self._writing():
                self._release_removed()
            calls = self._hand_back(now) if self.ready else []
            for config in controlled_rooms(self.coordinator.options):
                area_id = config[ROOM_AREA]
                calls += self._control_room(now, data, config, self.room(area_id), night, status.get(area_id))
            if calls:
                # stored first: after a crash the setpoints sent must not look like changes by hand
                await self.async_save()
                await asyncio.gather(*calls)
            self._update_issue()
            if not self.closed:
                self._store.async_delay_save(self.to_dict, SAVE_DELAY)

    def _control_room(
        self,
        now: datetime,
        data: DegreeDealerData,
        config: dict[str, Any],
        room: RoomControl,
        night: Night | None,
        status: RoomStatus | None,
    ) -> list[Any]:
        """The room's new target; the writes it needs, as coroutines."""
        options = self.coordinator.options
        area_id = config[ROOM_AREA]
        reading = self._readings.get(area_id)
        self._first_temperatures(area_id, room, night is not None)
        if room.comfort is None:
            return []
        away, away_reason = self._away()
        schedule_on, block = self._schedule(config)
        floor = hold_floor(room, status.mould_min_temperature if status is not None else None, now)
        # a running night keeps the limit it was fixed with
        fixed = (data.night_plan or {}).get("lowest_room_temperature") if night is not None else None
        lowest = float(options[CONF_MIN_ROOM_TEMP] if fixed is None else fixed)
        plan = plan_room(room, now, schedule_on, block, night, away, away_reason, floor, lowest)
        if room.override is not None and room.override_key is None:
            room.override_key = plan.key  # just set: until this plan's next change
        if room.override is not None and room.override_key != plan.key:
            room.override = room.override_key = None
        self.plans[area_id] = plan
        temperature = reading.temperature if reading is not None else None
        target = step_up(room, plan, now, temperature, options[CONF_RECOVERY_MODE] == RECOVERY_STEPS)
        set_target(room, room.override if room.override is not None else target, now)
        if not self.enabled:
            # nothing was sent: what the thermostats show later is not a change by hand
            room.thermostats = {}
            return []

        window_open = reading is not None and reading.window_open
        if not self._writing():
            return []
        states = {}
        for entity_id in self._thermostats(config):
            state = self.hass.states.get(entity_id)
            if state is not None and self._heats(state):
                states[entity_id] = state
        if not window_open:
            self._take_manual(room, states, plan, now)
        exact = room.target
        if options[CONF_REGULATION] and room.enabled and room.target is not None:
            offset = regulate(
                room, now, self._trusted(reading, now), reading.demand if reading else None, window_open or status is not None and (status.window_open or status.extra_heat)
            )
            exact = room.target + offset
        if window_open or not room.enabled:
            exact = FROST
        at_once = window_open or not room.enabled
        return [
            self._async_send(entity_id, wanted, unit, state)
            for entity_id, state in states.items()
            if (sent := self._decide(entity_id, room, state, exact, at_once, now)) is not None
            for wanted, unit in (sent,)
        ]

    @staticmethod
    def _heats(state: State) -> bool:
        """One that does not answer, is switched off or cools (an air conditioner) is left alone."""
        if state.state == HVACMode.AUTO:
            return HVACMode.COOL not in (state.attributes.get(ATTR_HVAC_MODES) or [])
        return state.state == HVACMode.HEAT

    def _writing(self) -> bool:
        return self.enabled and self.ready

    def _trusted(self, reading: RoomReading | None, now: datetime) -> float | None:
        """The room temperature the regulation may use: from the room's own sensors, still reporting."""
        if reading is None or reading.temperature is None or not reading.temperature_sources:
            return None
        for entity_id in reading.temperature_sources:
            state = self.hass.states.get(entity_id)
            if entity_id.startswith("climate.") or state is None or now - state.last_reported > SENSOR_SILENT:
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

    def _take_manual(self, room: RoomControl, states: dict[str, State], plan: Plan, now: datetime) -> None:
        """A setpoint changed at the thermostat (or in its app) moves the room's target as much, until
        the plan's next change. One below 10 °C is the thermostat's own window mode or frost: it is
        left alone and is no wish for a 5 °C room."""
        if not room.enabled or room.target is None:
            return
        for entity_id, state in states.items():
            thermostat = room.thermostats.get(entity_id)
            reported = self._reported(state)
            if thermostat is None or thermostat.sent is None or reported is None:
                continue
            unit, step, _, _ = self._limits(state)
            if not changed_by_hand(thermostat, now, reported, step):
                continue
            shown = TemperatureConverter.convert(reported, unit, UnitOfTemperature.CELSIUS)
            was = TemperatureConverter.convert(thermostat.sent, unit, UnitOfTemperature.CELSIUS)
            if shown < DROP_SETPOINT_MIN or was < DROP_SETPOINT_MIN:
                continue
            # from the target it was sent for: the plan may have changed since
            target = thermostat.target if thermostat.target is not None else room.target
            thermostat.sent, thermostat.sent_at = reported, now.isoformat()
            thermostat.confirmed, thermostat.pending, thermostat.asked = True, [], None
            self._override(room, round(target + shown - was, 2), plan, now)
            thermostat.target = room.target
            return  # the room's other thermostats follow

    def _decide(
        self, entity_id: str, room: RoomControl, state: State, exact: float, at_once: bool, now: datetime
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
        planned = at_once or thermostat.target != room.target or (thermostat.sent is not None and thermostat.sent < frost)
        own_schedule = state.state == HVACMode.AUTO and HVACMode.HEAT in (state.attributes.get(ATTR_HVAC_MODES) or [])
        if thermostat.sent is None and own_schedule:
            # taken over from its own schedule, also when it shows the right setpoint just now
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
            if late:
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

    # -- changes by the user ----------------------------------------------------------

    def _override(self, room: RoomControl, target: float, plan: Plan, now: datetime) -> None:
        room.override, room.override_key = clamp(target, 5.0, 30.0), plan.key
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
            for room in self.rooms.values():
                self._release(room, set())
            self.enabled = False
            for item in self.handing.values():
                item.tried_at = None  # now, also one that has failed before
            if calls := self._hand_back(dt_util.now()):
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
            room.override = room.override_key = None

    def _release_removed(self) -> None:
        """Rooms and thermostats taken out of the control in the settings are handed back too."""
        controlled = {room[ROOM_AREA]: set(room[ROOM_CLIMATES]) for room in controlled_rooms(self.coordinator.options)}
        for area_id, room in self.rooms.items():
            self._release(room, controlled.get(area_id, set()))

    async def async_set_mode(self, mode: str) -> None:
        self.mode = mode
        self.home_until = None
        if mode == MODE_HOLIDAY and self.holiday_end is not None and self.holiday_end <= dt_util.now():
            self.holiday_end = None  # an old one would end the holiday at once
        await self._async_changed()

    async def async_set_holiday_end(self, end: datetime) -> None:
        self.holiday_end = end
        await self._async_changed()

    async def async_set_target(self, area_id: str, target: float) -> None:
        """A change on the room's climate entity: until the plan's next change."""
        room = self.room(area_id)
        if (plan := self.plans.get(area_id)) is not None:
            # the target itself is set by the update that follows, which then writes at once
            if room.target is None or abs(target - room.target) > 0.01:
                note_manual(room, dt_util.now(), target, plan.reason)
            # bound to the plan as the update works it out: this one may be from before a change
            room.override, room.override_key = clamp(target, 5.0, 30.0), None
        await self._async_changed()

    async def async_resume_plan(self, area_id: str) -> None:
        room = self.room(area_id)
        room.override = room.override_key = None
        await self._async_changed()

    async def async_set_room_enabled(self, area_id: str, enabled: bool) -> None:
        self.room(area_id).enabled = enabled
        await self._async_changed()

    async def async_set_temperature(self, area_id: str, key: str, value: float) -> None:
        """The room's day (comfort) or reduced temperature."""
        setattr(self.room(area_id), key, value)
        await self._async_changed()
