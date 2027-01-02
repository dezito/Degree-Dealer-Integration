"""The rooms of the thermostat control: which are controlled, their target and what each thermostat gets."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.components.climate import (
    ATTR_HVAC_MODES,
    ATTR_MAX_TEMP,
    ATTR_MIN_TEMP,
    ATTR_TARGET_TEMP_STEP,
    HVACMode,
)
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import State
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from ..const import (
    CONF_DROP_LOWERS,
    CONF_EXERCISE,
    CONF_HOLIDAY_TEMPERATURE,
    CONF_MIN_ROOM_TEMP,
    CONF_OVERRIDE_HOURS,
    CONF_OVERRIDE_MODE,
    CONF_RECOVERY_MODE,
    CONF_REGULATION,
    CONF_ROOMS,
    DOMAIN,
    ROOM_AREA,
    ROOM_CLIMATES,
    ROOM_CONTROL,
    ROOM_OPENINGS,
)
from ..automation import EXERCISE_RAISE, exercise
from ..control import (
    TARGET_MAX,
    FROST,
    FROST_LATE,
    MAX_TRIES,
    RECOVERY_STEPS,
    Night,
    Plan,
    RoomControl,
    ThermostatState,
    changed_by_hand,
    clamp,
    decide,
    hold_boost,
    hold_floor,
    hold_override,
    mark_sent,
    plan_room,
    regulate,
    set_target,
    step_up,
    to_step,
)
from ..learning import DROP_SETPOINT_MIN
from ..valves import VALVE_MARGIN, VALVE_SILENT
from ..weekly import HousePlan, Level, plan_date

if TYPE_CHECKING:
    from ..coordinator import DegreeDealerData, RoomReading, RoomStatus

OFFSET_MAX = 10.0  # K from the weekly plan
# a room sensor that has not reported for this long does not regulate: a value that hangs would
# drive the offset to its limit
SENSOR_SILENT = timedelta(hours=6)


def controlled_rooms(options: dict[str, Any]) -> list[dict[str, Any]]:
    """The rooms Degree Dealer controls once the switch is on."""
    return [room for room in options.get(CONF_ROOMS, []) if room.get(ROOM_CLIMATES) and room.get(ROOM_CONTROL, True)]


def has_thermostats(options: dict[str, Any]) -> bool:
    """The control's own entities are there with any thermostat: with every room taken out, the switch must
    still be there to turn off."""
    return any(room.get(ROOM_CLIMATES) for room in options.get(CONF_ROOMS, []))


def room_unique_id(entry_id: str, area_id: str, key: str) -> str:
    return f"{entry_id}_room_{area_id}_{key}"


class ControllerRooms:
    """The rooms' targets and the setpoints worked out for their thermostats."""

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

    def _thermostats(self, config: dict[str, Any]) -> list[str]:
        """The room's thermostats, never one of Degree Dealer's own climate entities."""
        registry = er.async_get(self.hass)
        return [
            entity_id
            for entity_id in config[ROOM_CLIMATES]
            if (entry := registry.async_get(entity_id)) is None or entry.platform != DOMAIN
        ]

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
