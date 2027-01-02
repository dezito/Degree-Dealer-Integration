"""What is written to the thermostats, handing them back, and the changes by the user."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import logging
from typing import Any

from homeassistant.components.climate import (
    ATTR_HVAC_MODE,
    ATTR_HVAC_MODES,
    DOMAIN as CLIMATE_DOMAIN,
    SERVICE_SET_TEMPERATURE,
    HVACMode,
)
from homeassistant.const import ATTR_ENTITY_ID, ATTR_TEMPERATURE, STATE_UNAVAILABLE, STATE_UNKNOWN, UnitOfTemperature
from homeassistant.core import State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from ..const import CONF_BOOST_MINUTES, CONF_BOOST_RAISE, CONF_REGULATION, ROOM_AREA, ROOM_CLIMATES
from ..control import (
    TARGET_MAX,
    MODE_HOLIDAY,
    Plan,
    HandBack,
    RoomControl,
    clamp,
    clear_override,
    mark_sent,
    note_manual,
    set_override,
    set_target,
    to_step,
)
from ..learning import DROP_SETPOINT_MIN
from .rooms import controlled_rooms

_LOGGER = logging.getLogger(__name__)

CALL_TIMEOUT = 20  # seconds


class ControllerCommands:
    """The writes to the thermostats and the changes by the user."""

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
