"""Direct control of the rooms' valves: how far open they should be, and writing it (off for each room until it is chosen).

The opening is worked out from the room's own temperature sensor. The thermostats keep getting the target, VALVE_MARGIN
higher, so that they do not close the valve themselves but still stop a room that gets too warm. A valve that does not keep
what it is sent, a room sensor that is silent, a thermostat that is off, the switch and Home Assistant stopping: each gives
the valve back the opening it had before, and the room goes on with setpoints alone.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
import math
from typing import TYPE_CHECKING, Any

from homeassistant.const import ATTR_ENTITY_ID, ATTR_UNIT_OF_MEASUREMENT, PERCENTAGE, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from .const import ROOM_CLIMATES, ROOM_TEMPERATURES, ROOM_VALVE_CONTROL, ROOM_VALVES

if TYPE_CHECKING:
    from .control import RoomControl
    from .controller import ThermostatController

_LOGGER = logging.getLogger(__name__)

VALVE_MARGIN = 1.5  # K the thermostats' setpoint is above the target meanwhile
VALVE_KP = 40.0  # % per K the room is below its target
VALVE_KI = 12.0  # % per K·h
VALVE_START = 20.0  # % at the target, until the room has shown what it needs
VALVE_DEADBAND = 0.1  # K
VALVE_SETTLED = timedelta(hours=1)  # it only learns once the target has stood this long
MAX_TICK_HOURS = 0.25

VALVE_CLOSE = 2.0  # %: as good as what was sent
VALVE_STEP = 5.0  # %: a smaller change is not sent (batteries, and a motor that wears)
VALVE_BIG = 20.0  # %: sent at once
VALVE_INTERVAL = timedelta(minutes=10)
VALVE_TRIES = 3  # sent without the valve taking it
VALVE_LOST = 4  # taken and then moved by something else (the thermostat's own regulation)
VALVE_LOST_KEEP = timedelta(hours=6)
VALVE_RETRY = timedelta(days=1)  # a room whose valve does not keep its opening is tried again after this
VALVE_SILENT = timedelta(hours=2)  # a stuck room sensor could else hold the valve closed
GIVE_BACK_KEEP = timedelta(days=1)  # for an entity that is gone
GIVE_BACK_RETRY = timedelta(hours=1)  # after VALVE_TRIES
CALL_TIMEOUT = 20  # seconds
SET_POSITION = 4  # ValveEntityFeature.SET_POSITION


@dataclass
class ValveState:
    """What was last sent to one valve (stored)."""

    before: float | None = None  # %: what it had when it was taken over
    sent: float | None = None
    sent_at: str | None = None
    confirmed: bool = False
    tries: int = 0
    lost: int = 0
    lost_at: str | None = None
    # since when it is being given back
    leaving: str | None = None


def _parse(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None


def writable(entity_id: str) -> bool:
    """A kind of entity that can be set. One for how far the valve closes counts the other way: not used."""
    domain, _, name = entity_id.partition(".")
    return domain in ("number", "valve") and "closing" not in name


def room_valves(config: dict[str, Any]) -> list[str]:
    """The valves chosen for a room that Degree Dealer may be able to set."""
    return [entity_id for entity_id in config.get(ROOM_VALVES) or [] if writable(entity_id)] if config.get(ROOM_CLIMATES) else []


def percent(state: State | None) -> float | None:
    """How far open a number or valve entity says it is."""
    if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        return None
    try:
        value = float(state.attributes["current_position"] if state.entity_id.startswith("valve.") else state.state)
    except (KeyError, TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def valve_readers(config: dict[str, Any]) -> tuple[bool, list[str]]:
    """The entities the room's heat demand is read from: its sensors when it has any, else those that can be set; and whether
    they measure the valve (a number may only be a limit)."""
    chosen = config.get(ROOM_VALVES) or []
    sensors = [entity_id for entity_id in chosen if entity_id.startswith("sensor.")]
    return bool(sensors) or (bool(chosen) and all(entity_id.startswith("valve.") for entity_id in chosen)), sensors or list(chosen)


def settable(state: State) -> bool:
    """A valve with a position, or a number from 0 to 100 %."""
    if state.entity_id.startswith("valve."):
        return bool(int(state.attributes.get("supported_features") or 0) & SET_POSITION)
    try:
        low, high = float(state.attributes.get("min", 0)), float(state.attributes.get("max", 100))
    except (TypeError, ValueError):
        return False
    return state.attributes.get(ATTR_UNIT_OF_MEASUREMENT) in (PERCENTAGE, None) and low <= 10 and high == 100


def reachable(state: State, wanted: float) -> float:
    """The nearest opening the entity can be set to."""
    if state.entity_id.startswith("valve."):
        return float(round(wanted))
    low = float(state.attributes.get("min", 0))
    try:
        step = float(state.attributes.get("step") or 1)
    except (TypeError, ValueError):
        step = 1.0
    return min(low + round((wanted - low) / step) * step, 100.0) if step > 0 and wanted > low else low


def opening(room: RoomControl, now: datetime, goal: float, temperature: float, hold: bool) -> float:
    """How far open the room's valves should be, in %.

    goal: the temperature the radiators should give (°C). hold: something else moves the temperature (a window, a heat source,
    the sun), so nothing is learnt of what the room needs. After a new target neither: it would wind up during the heat-up."""
    last, room.valve_at = _parse(room.valve_at), now.isoformat()
    if room.valve_integral is None:
        room.valve_integral = VALVE_START
    error = goal - temperature
    wanted = VALVE_KP * error + room.valve_integral
    since = _parse(room.target_since)
    settled = since is not None and now - since >= VALVE_SETTLED
    stuck = (wanted >= 100 and error > 0) or (wanted <= 0 and error < 0)
    if last is not None and settled and not hold and not stuck and abs(error) > VALVE_DEADBAND:
        hours = min(max((now - last).total_seconds() / 3600, 0.0), MAX_TICK_HOURS)
        room.valve_integral = round(min(max(room.valve_integral + VALVE_KI * error * hours, 0.0), 100.0), 3)
    return min(max(VALVE_KP * error + room.valve_integral, 0.0), 100.0)


def due(valve: ValveState, now: datetime, wanted: float, reported: float, at_once: bool) -> bool:
    """Whether to send the opening now; notes whether the valve took and kept the last one."""
    if valve.sent is None:
        return True
    sent_at, lost_at = _parse(valve.sent_at), _parse(valve.lost_at)
    waited = now - sent_at if sent_at is not None else VALVE_INTERVAL
    if lost_at is not None and now - lost_at >= VALVE_LOST_KEEP:
        valve.lost, valve.lost_at = 0, None
    if abs(reported - valve.sent) <= VALVE_CLOSE:
        valve.confirmed, valve.tries = True, 0
        change = abs(wanted - valve.sent)
        if change <= VALVE_CLOSE:
            return False
        # fully open and closed matter: they are reached also by a small step
        return at_once or change >= VALVE_BIG or (waited >= VALVE_INTERVAL and (change >= VALVE_STEP or wanted in (0.0, 100.0)))
    if valve.confirmed:
        valve.confirmed, valve.lost, valve.lost_at = False, valve.lost + 1, now.isoformat()
    return waited >= VALVE_INTERVAL


def given_up(valve: ValveState) -> bool:
    """It would have to be sent once more than VALVE_TRIES, or something else keeps moving it."""
    return valve.lost >= VALVE_LOST or (valve.tries > VALVE_TRIES and not valve.confirmed)


class ValveControl:
    """The valves of the rooms that have chosen it."""

    def __init__(self, controller: ThermostatController) -> None:
        self.controller = controller

    def update_room(
        self,
        now: datetime,
        config: dict[str, Any],
        room: RoomControl,
        temperature: float | None,
        heats: bool,
        goal: float | None,
        hold: bool,
        exercising: bool,
        at_once: bool,
    ) -> tuple[bool, list[Any]]:
        """Whether the room's valves are set directly now, and the calls it needs.

        temperature: the room's own sensor, None while it is not trusted. heats: a thermostat of the room is on."""
        chosen = room_valves(config) if config.get(ROOM_VALVE_CONTROL) else []
        states = {}
        for entity_id in chosen:
            state = self.controller.hass.states.get(entity_id)
            if state is not None and percent(state) is not None:
                states[entity_id] = state
        failed_at = _parse(room.valve_failed_at)
        if not chosen:
            reason, room.valve_failed_at = "off", None
        elif failed_at is not None and now - failed_at < VALVE_RETRY:
            reason = "not_kept"
        elif not config.get(ROOM_TEMPERATURES) or temperature is None:
            reason = "no_temperature"
        elif not heats or goal is None:
            reason = "thermostat_off"
        elif not states:
            reason = "unavailable"
        elif not all(settable(state) and not self._closes(entity_id) for entity_id, state in states.items()):
            reason = "not_settable"
        else:
            reason, room.valve_failed_at = None, None
        wanted = None
        if reason is None:
            assert temperature is not None and goal is not None
            wanted = 100.0 if exercising else float(round(opening(room, now, goal, temperature, hold)))
            calls = []
            for entity_id, state in states.items():
                if (call := self._set(now, room, entity_id, state, reachable(state, wanted), at_once or exercising)) is not None:
                    calls.append(call)
            if not any(given_up(room.valves[entity_id]) for entity_id in states):
                room.valve_reason, room.valve_opening = None, wanted
                return True, calls + self.give_back(now, room, set(states))
            for call in calls:
                call.close()  # not sent: the room goes on without it
            _LOGGER.warning("The valves of %s do not keep the opening sent (%s): using the thermostats' setpoints", config["area_id"], ", ".join(states))
            reason, room.valve_failed_at, room.valve_failed = "not_kept", now.isoformat(), sorted(states)
        room.valve_reason, room.valve_opening = reason, None
        return False, self.give_back(now, room, set())

    def _closes(self, entity_id: str) -> bool:
        """A number for how far the valve closes, also when its entity id has been renamed."""
        entry = er.async_get(self.controller.hass).async_get(entity_id)
        return entry is not None and "closing" in f"{entry.unique_id} {entry.original_name} {entry.translation_key}".lower()

    def _set(self, now: datetime, room: RoomControl, entity_id: str, state: State, wanted: float, at_once: bool) -> Any:
        reported = percent(state)
        assert reported is not None
        valve = room.valves.setdefault(entity_id, ValveState())
        if valve.before is None:
            valve.before = reported
        if valve.leaving is not None:
            # taken over again: whatever it shows now is not something else moving it
            valve.leaving, valve.sent, valve.tries, valve.lost = None, None, 0, 0
        if not due(valve, now, wanted, reported, at_once):
            return None
        same = valve.sent is not None and abs(valve.sent - wanted) <= VALVE_CLOSE
        valve.tries = valve.tries + 1 if valve.sent is not None and not valve.confirmed else 1
        valve.sent, valve.sent_at = wanted, now.isoformat()
        valve.confirmed = valve.confirmed and same
        if abs(reported - wanted) <= VALVE_CLOSE:
            valve.confirmed, valve.tries = True, 0
            return None  # it has it
        return self._async_send(entity_id, wanted)

    def give_back(self, now: datetime, room: RoomControl, keep: set[str], retry: bool = False) -> list[Any]:
        """The valves no longer set (not in keep, or not chosen any more) get the opening they had, again until they have it:
        forgotten before that, the last opening sent would later pass for the valve's own."""
        calls = []
        for entity_id, valve in list(room.valves.items()):
            if entity_id in keep:
                continue
            state = self.controller.hass.states.get(entity_id)
            reported = percent(state)
            since = _parse(valve.leaving)
            if since is None:
                valve.leaving, valve.tries, valve.sent_at, since = now.isoformat(), 0, None, now
            gone = state is None and now - since > GIVE_BACK_KEEP and er.async_get(self.controller.hass).async_get(entity_id) is None
            has_it = reported is not None and valve.before is not None and abs(reported - valve.before) <= VALVE_CLOSE
            # neither the opening sent nor the one from before: the thermostat or somebody else sets it
            others = reported is not None and valve.tries >= VALVE_TRIES and (valve.sent is None or abs(reported - valve.sent) > VALVE_CLOSE)
            if valve.before is None or gone or has_it or others:
                del room.valves[entity_id]
                continue
            sent_at = _parse(valve.sent_at)
            wait = VALVE_INTERVAL if valve.tries < VALVE_TRIES else GIVE_BACK_RETRY
            if reported is None or (not retry and sent_at is not None and now - sent_at < wait):
                continue
            if valve.tries == VALVE_TRIES:
                _LOGGER.warning("%s does not take back the opening it had (%s %%): trying once an hour", entity_id, valve.before)
            valve.tries, valve.sent_at = valve.tries + 1, now.isoformat()
            calls.append(self._async_send(entity_id, valve.before))
        return calls

    def give_back_all(self, keep_areas: set[str] | None = None, retry: bool = False) -> list[Any]:
        """Every valve of the rooms that are not in keep_areas."""
        now = dt_util.now()
        calls = []
        for area_id, room in self.controller.rooms.items():
            if room.valves and area_id not in (keep_areas or set()):
                room.valve_driven, room.valve_reason, room.valve_opening = False, "off", None
                calls += self.give_back(now, room, set(), retry)
        return calls

    def not_keeping(self, area_ids: set[str]) -> list[str]:
        """The valves of the rooms that went back to setpoints because the valves did not keep their opening."""
        rooms = [room for area_id, room in self.controller.rooms.items() if area_id in area_ids]
        return sorted(entity_id for room in rooms if room.valve_reason == "not_kept" for entity_id in room.valve_failed)

    async def _async_send(self, entity_id: str, value: float) -> None:
        if entity_id.startswith("valve."):
            domain, service, data = "valve", "set_valve_position", {"position": round(value)}
        else:
            domain, service, data = "number", "set_value", {"value": value}
        try:
            async with asyncio.timeout(CALL_TIMEOUT):
                await self.controller.hass.services.async_call(domain, service, {ATTR_ENTITY_ID: entity_id, **data}, blocking=True)
        except TimeoutError:
            _LOGGER.warning("%s did not answer within %s seconds", entity_id, CALL_TIMEOUT)
        except (HomeAssistantError, ValueError) as err:
            _LOGGER.warning("Could not set %s to %s %%: %s", entity_id, value, err)
        except Exception:  # noqa: BLE001 - one valve's integration must not stop the other rooms
            _LOGGER.exception("Could not set %s to %s %%", entity_id, value)
