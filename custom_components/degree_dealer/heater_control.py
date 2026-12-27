"""The rooms' extra heat sources in Home Assistant: prices, the house battery, switching on and off (heat_source.py decides).

Behind the Control thermostats switch and an option of its own, both off by default. A source Degree Dealer switched on is
switched off again when anything it was judged by is missing, when the control stops, and when Home Assistant stops. A
source somebody switched on by hand is left alone.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.components.climate import ATTR_HVAC_MODE, HVACAction, HVACMode
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_TEMPERATURE,
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfTemperature,
)
from homeassistant.core import State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import EnergyConverter, PowerConverter, TemperatureConverter

from .const import (
    CONF_HEAT_PRICE,
    CONF_HEATER_HOLD,
    CONF_HEATER_MARGIN,
    CONF_HEATER_MAX_TEMPERATURE,
    CONF_HEATER_PAUSE,
    CONF_HEATER_RUN,
    CONF_HEATERS,
    CONF_POWER_PRICE,
    CONF_ROOMS,
    DOMAIN,
    ROOM_AREA,
    ROOM_CLIMATES,
    ROOM_CONTROL,
    ROOM_HEATER,
    ROOM_HEATER_EFFICIENCY,
    ROOM_HEATER_METER,
    ROOM_HEATER_POWER,
)
from .control import to_step
from .heat_source import (
    RETRY_BATTERY,
    Conditions,
    HeaterState,
    Slot,
    battmind_slots,
    count,
    decide,
    highest_price,
    hold_back,
    let_go,
    next_cheap,
    number,
    price_at,
    rest,
    sensor_slots,
    stop,
    stuck_on,
    unit_factor,
)

if TYPE_CHECKING:
    from .controller import ThermostatController

_LOGGER = logging.getLogger(__name__)

CALL_TIMEOUT = 20  # seconds
STOP_TIMEOUT = 8  # seconds: Home Assistant gives everything that has to end 20 together
OFF_FOR_SURE = timedelta(minutes=1)
BATTMIND = "battmind"
HOLD_SERVICE = "hold_battery"
HOLD_MINUTES = 15  # three updates: a Degree Dealer that stops lets the battery go
# a price sensor that has not reported for this long is not trusted (a fixed price is a number helper)
PRICE_SILENT = timedelta(hours=3)
# the room sensor of a heater must report more often than the radiators': nobody may be there to notice
HEATER_SILENT = timedelta(hours=2)
ISSUE_STUCK = "heater_stuck_on"
LEAVING = "|"  # in self.rooms: a source that was replaced and is not off yet, as "area|entity"
# what BattMind's battery does without being held that gives no power to the house
NOT_DISCHARGING = ("battery_stopped", "grid_charging", "force_solar_only_charging")


def heater_rooms(options: dict[str, Any]) -> list[dict[str, Any]]:
    """The rooms with an extra heat source Degree Dealer can run: only where it controls the thermostats too."""
    return [room for room in options.get(CONF_ROOMS, []) if room.get(ROOM_HEATER) and room.get(ROOM_CLIMATES) and room.get(ROOM_CONTROL, True)]


def heater_running(state: State | None) -> bool | None:
    """Whether a heat source gives heat now, from its state (live or recorded); None: not known."""
    if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        return None
    if not state.entity_id.startswith("climate."):
        return state.state == STATE_ON
    if state.state in (HVACMode.OFF, HVACMode.COOL, HVACMode.DRY, HVACMode.FAN_ONLY):
        return False
    action = state.attributes.get("hvac_action")
    return action in (HVACAction.HEATING, HVACAction.PREHEATING, HVACAction.DEFROSTING) if action else True


def switched_on(state: State | None) -> bool | None:
    """Whether a heat source is switched on, also while a heat pump waits at its setpoint or does something else than
    heating; None: not known. Who it belongs to and whether it has to be switched off go by this."""
    if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        return None
    return state.state != HVACMode.OFF if state.entity_id.startswith("climate.") else state.state == STATE_ON


def _set_by_hand(state: HeaterState, shown: State | None) -> bool:
    """Degree Dealer's heat pump has been set to cooling, drying or the like since: somebody else's now."""
    return (
        state.on and state.seen and switched_on(shown) is True and shown is not None
        and shown.entity_id.startswith("climate.") and shown.state != HVACMode.HEAT
    )


class HeaterControl:
    """The extra heat sources of one entry; used by its ThermostatController, under its lock."""

    def __init__(self, control: ThermostatController) -> None:
        self.control = control
        self.hass = control.hass
        self.rooms: dict[str, HeaterState] = {}
        self.known: list[Slot] = []
        self.price: float | None = None
        self.batteries: dict[str, str | None] = {}  # per room: "held", or "not_held"
        self.timeout = CALL_TIMEOUT
        self._visited: set[str] = set()

    @property
    def options(self) -> dict[str, Any]:
        return self.control.coordinator.options

    def load(self, data: Any) -> None:
        self.rooms = {area: HeaterState.from_dict(item) for area, item in data.items()} if isinstance(data, dict) else {}

    def to_dict(self) -> dict[str, Any]:
        return {area: state.to_dict() for area, state in self.rooms.items()}

    # -- prices and the battery -------------------------------------------------------

    def _battmind(self) -> list[tuple[str, State | None, bool]]:
        """The home batteries of BattMind: the config entry, the sensor with its plan and prices, and whether it is running."""
        registry, found = er.async_get(self.hass), []
        for entry in self.hass.config_entries.async_entries(BATTMIND, include_ignore=False, include_disabled=False):
            if entity_id := registry.async_get_entity_id("sensor", BATTMIND, f"{entry.entry_id}_powerwall_action"):
                loaded = entry.state is ConfigEntryState.LOADED
                found.append((entry.entry_id, self.hass.states.get(entity_id) if loaded else None, loaded))
        return found

    def update_prices(self, now: datetime) -> None:
        self._visited = set()
        self.known, self.price = [], None
        tz = dt_util.get_default_time_zone()
        if entity_id := self.options.get(CONF_POWER_PRICE):
            state = self.hass.states.get(entity_id)
            if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                return
            unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
            fixed = entity_id.startswith(("number.", "input_number."))
            # a helper often has no unit: money per kWh, as its text asks for
            factor = 1.0 if fixed and not unit else unit_factor(unit, self.hass.config.currency)
            if factor is None or (not fixed and now - state.last_reported > PRICE_SILENT):
                return
            self.known = sensor_slots(dict(state.attributes), factor, tz)
            value = number(state.state)
            self.price = price_at(self.known, now) if self.known else value * factor if value is not None else None
            return
        for _, state, _ in self._battmind():
            valid = dt_util.parse_datetime(str(state.attributes.get("valid_until") or "")) if state is not None else None
            if state is not None and valid is not None and valid.tzinfo is not None and now <= valid:
                self.known = battmind_slots(state.attributes.get("price_chart"), tz)
                self.price = price_at(self.known, now)
                return

    async def _async_hold(self, area_id: str, minutes: int) -> bool:
        """Keep the house batteries from discharging into the heater: the power is judged by the grid's price.
        False when one gives power to the house and cannot be asked not to."""
        batteries = self._battmind()
        if not batteries or (minutes and not self.options[CONF_HEATER_HOLD]):
            self.batteries.pop(area_id, None)
            return True
        answers = await asyncio.gather(*(self._async_hold_one(area_id, minutes, *battery) for battery in batteries))
        self.batteries[area_id] = next((answer for answer in ("not_held", "held") if answer in answers), None) if minutes else None
        return not minutes or "not_held" not in answers

    async def _async_hold_one(self, area_id: str, minutes: int, entry_id: str, state: State | None, loaded: bool) -> str | None:
        """"held", "not_held", or None: it does not discharge as it is."""
        if not loaded:
            return "not_held"  # nobody knows what it does
        if not self.hass.services.has_service(BATTMIND, HOLD_SERVICE):
            # a BattMind from before the action
            return None if state is not None and state.state in NOT_DISCHARGING else "not_held"
        try:
            async with asyncio.timeout(self.timeout):
                answer = await self.hass.services.async_call(
                    BATTMIND,
                    HOLD_SERVICE,
                    {"config_entry_id": entry_id, "minutes": minutes, "source": f"{DOMAIN}.{area_id}"},
                    blocking=True,
                    return_response=True,
                )
        except (TimeoutError, HomeAssistantError, ValueError) as err:
            _LOGGER.warning("Could not ask BattMind to hold the battery: %s", err)
            answer = None
        except Exception:  # noqa: BLE001 - BattMind's fault must not leave a heater on
            _LOGGER.exception("Could not ask BattMind to hold the battery")
            answer = None
        return "held" if isinstance(answer, dict) and answer.get("held") is True else "not_held"

    # -- the rooms --------------------------------------------------------------------

    def _meter(self, config: dict[str, Any]) -> tuple[float | None, bool]:
        """The source's own meter: kWh, or kW and True."""
        state = self.hass.states.get(config.get(ROOM_HEATER_METER) or "")
        value = number(state.state) if state is not None else None
        if state is None or value is None:
            return None, False
        unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
        if unit in PowerConverter.VALID_UNITS:
            return PowerConverter.convert(value, unit, "kW"), True
        return (EnergyConverter.convert(value, unit, "kWh"), False) if unit in EnergyConverter.VALID_UNITS else (None, False)

    def _reporting(self, sources: list[str], now: datetime) -> bool:
        states = [self.hass.states.get(entity_id) for entity_id in sources]
        return all(state is not None and now - state.last_reported <= HEATER_SILENT for state in states)

    def update_room(
        self, now: datetime, config: dict[str, Any], temperature: float | None, sources: list[str], target: float | None, blocked: str | None, away: bool
    ) -> tuple[float, list[Any]]:
        """How far below the target the room's radiators are to be set, and the calls to make.

        temperature: from the room's own sensors (None: not trusted). blocked: why the room is not to be heated."""
        area_id, entity_id = config[ROOM_AREA], config.get(ROOM_HEATER)
        if not entity_id or target is None:
            return 0.0, []
        self._visited.add(area_id)
        options, state = self.options, self.rooms.setdefault(area_id, HeaterState())
        calls: list[Any] = []
        if state.entity_id != entity_id:
            if state.on and state.entity_id:
                # another source now: this one is switched off by finish(), however long that takes
                self.rooms[f"{area_id}{LEAVING}{state.entity_id}"] = HeaterState.from_dict({**state.to_dict(), "months": {}, "total": [0.0] * 4})
            state = self.rooms[area_id] = HeaterState(entity_id=entity_id, months=state.months, total=state.total, estimated=state.estimated)
        shown = self.hass.states.get(entity_id)
        running = switched_on(shown)
        own = entity_id.startswith("climate.")
        if _set_by_hand(state, shown):
            let_go(state)
        efficiency = float(config.get(ROOM_HEATER_EFFICIENCY) or 1.0)
        meter, meter_is_power = self._meter(config)
        heat_price = float(options[CONF_HEAT_PRICE])
        # with a meter that has no value the power is not guessed: the meter's next value would count it again. Nor is a
        # heat pump's: it waits at its setpoint and seldom uses what its label says
        power = 0.0 if own or config.get(ROOM_HEATER_METER) else float(config.get(ROOM_HEATER_POWER) or 0.0) / 1000
        count(state, now, running, self.price, heat_price, efficiency, power, meter, meter_is_power)
        if not options[CONF_HEATERS]:
            blocked = "option_off"
        elif blocked is None and away and not own:
            blocked = "nobody_home"  # a heater without a thermostat of its own is not left alone
        action = decide(
            state,
            now,
            Conditions(
                running=running,
                own_thermostat=own,
                blocked=blocked,
                temperature=temperature if self._reporting(sources, now) else None,
                target=target,
                max_temperature=float(options[CONF_HEATER_MAX_TEMPERATURE]),
                price=self.price,
                highest=highest_price(heat_price, efficiency, float(options[CONF_HEATER_MARGIN])),
                run=timedelta(minutes=float(options[CONF_HEATER_RUN])),
                pause=timedelta(minutes=float(options[CONF_HEATER_PAUSE])),
            ),
        )
        if action == "off":
            calls.append(self._async_off(area_id, entity_id))
        elif state.heating:
            wanted = self._setpoint(shown, target) if own else None
            send = action == "on" or (own and wanted != state.setpoint)
            calls.append(self._async_keep_on(area_id, state, entity_id, wanted, send))
        return hold_back(state), calls

    def finish(self) -> list[Any]:
        """Stop the sources of the rooms that were not updated: the control is off, or the room or its source was taken out."""
        calls = []
        for area_id, state in list(self.rooms.items()):
            if area_id in self._visited:
                continue
            if any(other in self._visited and item.on and item.entity_id == state.entity_id for other, item in self.rooms.items()):
                let_go(state)  # moved to another room, which runs it now
            if LEAVING in area_id and not state.on:
                del self.rooms[area_id]
                continue
            state.reason = "control_off"
            if (off := self._stop(area_id, state)) is not None:
                calls.append(off)
        self._update_issue()
        return calls

    def _stop(self, area_id: str, state: HeaterState) -> Any:
        shown = self.hass.states.get(state.entity_id or "")
        running = switched_on(shown)
        if (running is False and (state.seen or state.stopping)) or _set_by_hand(state, shown):
            let_go(state)
        return self._async_off(area_id, state.entity_id) if stop(state, running) == "off" and state.entity_id else None

    def failed(self, area_id: str) -> None:
        """The room's update failed: finish() stops its source."""
        self._visited.discard(area_id)

    def note(self, before: State | None, shown: State) -> None:
        """A source is switched on between two updates, after it was stopped: whoever did it owns it. Not one that was
        off for a moment only: its integration may have written off before it knew, and it never was."""
        if before is None or switched_on(before) is not False or not switched_on(shown) or shown.last_changed - before.last_changed < OFF_FOR_SURE:
            return
        for state in self.rooms.values():
            if state.entity_id == shown.entity_id and state.stopping:
                let_go(state)

    async def async_stop_all(self) -> None:
        """The control is switched off, the entry unloads or Home Assistant stops."""
        self._visited = set()
        if calls := self.finish():
            await asyncio.gather(*calls)

    def _setpoint(self, shown: State | None, target: float) -> float:
        unit = self.hass.config.units.temperature_unit
        if shown is None:
            return target
        _, step, low, high = self.control._limits(shown)
        return to_step(TemperatureConverter.convert(target, UnitOfTemperature.CELSIUS, unit), step, low, high)

    async def _async_keep_on(self, area_id: str, state: HeaterState, entity_id: str, setpoint: float | None, send: bool) -> None:
        """Hold the battery first, also again at every update; without that the source does not run."""
        if not await self._async_hold(area_id, HOLD_MINUTES):
            rest(state, dt_util.now(), RETRY_BATTERY, "battery")
            state.reason = "battery"
            if state.seen or not send or state.tries > 1:  # it may have taken the command, or take it late
                stop(state, True)
                await self._async_off(area_id, entity_id)
            else:
                state.on, state.tries, state.since = False, 0, None
            return
        if send:
            if setpoint is not None:
                # two calls: not every integration reads the mode in set_temperature
                shown = self.hass.states.get(entity_id)
                if shown is None or shown.state != HVACMode.HEAT:
                    await self._async_call("climate", "set_hvac_mode", {ATTR_ENTITY_ID: entity_id, ATTR_HVAC_MODE: HVACMode.HEAT})
                taken = await self._async_call("climate", "set_temperature", {ATTR_ENTITY_ID: entity_id, ATTR_TEMPERATURE: setpoint})
                state.setpoint = setpoint if taken else None  # else again at the next update
            else:
                await self._async_call(entity_id.partition(".")[0], "turn_on", {ATTR_ENTITY_ID: entity_id})

    async def _async_off(self, area_id: str, entity_id: str) -> None:
        if entity_id.startswith("climate."):
            await self._async_call("climate", "set_hvac_mode", {ATTR_ENTITY_ID: entity_id, ATTR_HVAC_MODE: HVACMode.OFF})
        else:
            await self._async_call(entity_id.partition(".")[0], "turn_off", {ATTR_ENTITY_ID: entity_id})
        if LEAVING not in area_id:  # the room's new source may hold it; else it ends by itself
            await self._async_hold(area_id, 0)

    async def _async_call(self, domain: str, service: str, data: dict[str, Any]) -> bool:
        try:
            async with asyncio.timeout(self.timeout):
                await self.hass.services.async_call(domain, service, data, blocking=True)
            return True
        except TimeoutError:
            _LOGGER.warning("%s did not answer within %s seconds", data[ATTR_ENTITY_ID], self.timeout)
        except (HomeAssistantError, ValueError) as err:
            _LOGGER.warning("Could not call %s.%s for %s: %s", domain, service, data[ATTR_ENTITY_ID], err)
        except Exception:  # noqa: BLE001 - one source's integration must not stop the other rooms
            _LOGGER.exception("Could not call %s.%s for %s", domain, service, data[ATTR_ENTITY_ID])
        return False

    def _update_issue(self) -> None:
        """A heater that does not switch off is something somebody must do something about now."""
        issue_id = f"{ISSUE_STUCK}_{self.control.entry_id}"
        if stuck := sorted(state.entity_id or "" for state in self.rooms.values() if stuck_on(state)):
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key=ISSUE_STUCK,
                translation_placeholders={"heaters": ", ".join(stuck)},
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    # -- shown ------------------------------------------------------------------------

    def view(self, config: dict[str, Any], now: datetime) -> dict[str, Any]:
        """The attributes of the room's sensor (sensor.HeaterSensor)."""
        options, state = self.options, self.rooms.get(config[ROOM_AREA]) or HeaterState()
        efficiency = float(config.get(ROOM_HEATER_EFFICIENCY) or 1.0)
        highest = highest_price(float(options[CONF_HEAT_PRICE]), efficiency, float(options[CONF_HEATER_MARGIN]))
        cheap = next_cheap(self.known, now, highest)
        month = state.months.get(now.strftime("%Y-%m"), [0.0] * 4)
        return {
            "heating": state.heating and state.seen,
            "price": _money(self.price),
            "limit": _money(highest),
            "next_start": dt_util.as_local(cheap[0]).isoformat() if cheap else None,
            "next_end": dt_util.as_local(cheap[1]).isoformat() if cheap else None,
            "next_price": _money(cheap[2]) if cheap else None,
            "saved_total": round(state.total[3], 2),
            "saved_month": round(month[3], 2),
            "kwh_total": round(state.total[0], 1),
            "kwh_month": round(month[0], 1),
            "heat_total": round(state.total[1], 1),
            "estimated": state.estimated,
            "battery": self.batteries.get(config[ROOM_AREA]) if state.on or state.reason == "battery" else None,
            "until": state.rest_until if state.reason == state.rest_reason else None,
        }


def _money(value: float | None) -> float | None:
    return None if value is None else round(value, 3)
