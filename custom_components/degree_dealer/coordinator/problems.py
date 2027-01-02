"""The problems shown on the dashboard, and the repairs of the thermostats and the house's sensors."""
from __future__ import annotations

from datetime import datetime, timedelta
import re
from typing import Any

from homeassistant.const import STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import State
from homeassistant.helpers import area_registry as ar, entity_registry as er, issue_registry as ir
from homeassistant.helpers.issue_registry import IssueSeverity, async_create_issue, async_delete_issue
from homeassistant.util import dt as dt_util

from ..const import (
    CONF_CONTROL_MODE,
    CONF_HEAT_ENERGY,
    CONF_OUTDOOR,
    CONF_RETURN,
    CONF_RETURN_LIMIT,
    CONF_ROOMS,
    CONF_SUPPLY,
    CONF_SUPPLY_REFERENCE,
    CONF_WEATHER,
    CONTROL_RETURN,
    CONTROL_SUPPLY,
    DOMAIN,
    ROOM_AREA,
    ROOM_CLIMATES,
    ROOM_HUMIDITY,
    ROOM_TEMPERATURES,
    UPDATE_INTERVAL,
)
from ..health import SUPPLY_HOT, leak_known, slower, suggest, valve_faults, water
from ..open_window import follow
from ..controller import SENSOR_SILENT
from ..house_sensors import GONE_AFTER, fault, gone_after
from ..valves import valve_readers
from ..mould import plausible_humidity
from ..solar import WEATHER_STALE
from .models import DegreeDealerData, RoomReading, Snapshot
from .data import _number, weather_celsius

THERMOSTAT_OFFLINE = timedelta(hours=1)
THERMOSTAT_SILENT = timedelta(hours=24)  # some only report a change
BATTERY_LOW = 20.0  # %
PROGRESS_SHORT = 0.5  # K below the setpoint: nearer to it the room has little left to gain
# the kinds of problems that are also repairs (no_progress is shown on the dashboard only: a cold spell does it too)
PROBLEM_ISSUES = ("cold_radiator", "leaking_valve", "offline", "silent", "battery", "slower")
# the chosen house sensors with a repair of their own (house_sensors.py): kind -> the option that chooses it
# (the reference and the limit only in their control mode; the room sensors have one combined repair, "room")
HOUSE_SENSOR_OPTIONS = {
    "supply": CONF_SUPPLY,
    "return": CONF_RETURN,
    "outdoor": CONF_OUTDOOR,
    "meter": CONF_HEAT_ENERGY,
    "reference": CONF_SUPPLY_REFERENCE,
    "limit": CONF_RETURN_LIMIT,
}
HOUSE_SENSOR_ISSUES = tuple(f"house_sensor_{kind}" for kind in (*HOUSE_SENSOR_OPTIONS, "room"))
# the sensors named in the room repair's text, each as "Room (sensor.x)"
ROOM_SENSOR_IN_TEXT = re.compile(r"\(([a-z_]+\.[^()\s]+)\)")


class CoordinatorProblems:
    """The problems and the repairs."""

    def _reporting(self, entity_ids: list[str], now: datetime) -> bool:
        """Whether the sensors all still report: one that hangs says nothing about the room."""
        states = [self.hass.states.get(entity_id) for entity_id in entity_ids]
        return all(state is not None and now - state.last_reported <= SENSOR_SILENT for state in states)

    def _aired(self, room: dict[str, Any], reading: RoomReading, now: datetime, outdoor: float | None) -> bool:
        """Whether the room's window has been open long enough, by its contact."""
        area_id, known = room[ROOM_AREA], self._open_windows.get(room[ROOM_AREA])
        opened = None
        if reading.opening_on:  # known: also while the contact does not answer
            opened = known.opened if known is not None else reading.opened_at or now
            if not reading.window_open and reading.opened_at is not None and reading.opened_at > opened:
                known, opened = None, reading.opened_at  # closed and opened again between two updates
        moist = None
        sensors = [self.hass.states.get(entity_id) for entity_id in room.get(ROOM_HUMIDITY, [])]
        if opened is not None and sensors and all(
            state is not None and state.last_reported > opened and _number(self.hass.states.get, state.entity_id) is not None for state in sensors
        ):
            if reading.temperature is not None and plausible_humidity(reading.humidity):
                moist = water(reading.temperature, reading.humidity)  # type: ignore[arg-type]
        window = follow(known, now, opened, reading.temperature, moist, outdoor, tuple(reading.temperature_sources))
        if window is None:
            self._open_windows.pop(area_id, None)
            return False
        self._open_windows[area_id] = window
        return window.aired and reading.window_open

    @staticmethod
    def _house_problem(kind: str, percent: int | None = None) -> dict[str, Any]:
        """Something wrong with the whole house: a problem without a room."""
        return {"kind": kind, "area_id": None, "room": None, "entity_id": None, "percent": percent}

    def _no_heat(self, data: DegreeDealerData, snapshot: Snapshot) -> None:
        """Every room that wants heat gets none: told once, not once for each room."""
        heated = [
            status
            for (room, reading), status in zip(snapshot.rooms, data.rooms, strict=True)
            if room.get(ROOM_CLIMATES) and not reading.heating_off and not status.window_open and None not in (status.temperature, status.setpoint)
        ]
        cold = {status.area_id for status in heated if status.setpoint - status.temperature >= PROGRESS_SHORT}  # type: ignore[operator]
        stuck = {item["area_id"] for item in data.problems if item["kind"] == "no_progress"}
        hot = snapshot.supply is not None and data.indoor is not None and snapshot.supply >= data.indoor + SUPPLY_HOT
        if len(stuck) >= 2 and cold <= stuck and len(stuck) * 2 >= len(heated) and not hot:
            data.problems = [self._house_problem("no_heat"), *(item for item in data.problems if item["kind"] != "no_progress")]

    def _outdoor_water(self, now: datetime) -> float | None:
        """The water in the outdoor air (g/m³) from the weather entity's own temperature and humidity."""
        weather_id = self.options.get(CONF_WEATHER)
        weather = self.hass.states.get(weather_id) if weather_id else None
        if weather is None or now - weather.last_updated >= WEATHER_STALE:
            return None
        temperature = weather_celsius(weather.attributes.get("temperature"), weather.attributes.get("temperature_unit"))
        humidity = _number(self.hass.states.get, weather_id, "humidity")
        return water(temperature, humidity) if temperature is not None and plausible_humidity(humidity) else None  # type: ignore[arg-type]

    def _problems(self, data: DegreeDealerData, snapshot: Snapshot, now: datetime) -> None:
        """What is wrong with the heating, room by room, and what the user keeps changing by hand."""
        registry = er.async_get(self.hass)
        for (room, reading), status in zip(snapshot.rooms, data.rooms, strict=True):
            learner = self.learner.room(room[ROOM_AREA])

            def add(kind: str, entity_id: str | None = None, percent: int | None = None) -> None:
                data.problems.append({"kind": kind, "area_id": status.area_id, "room": status.name, "entity_id": entity_id, "percent": percent})

            climates = room.get(ROOM_CLIMATES, [])
            near = learner.valve.get("near") or []
            if climates and (
                snapshot.supply is None
                or not room.get(ROOM_TEMPERATURES)
                or not (readers := valve_readers(room))[0]
                or len(readers[1]) < len(climates)
                or any(entity_id not in near or not leak_known(learner.valve, entity_id) for entity_id in reading.thermostats)
            ):
                data.unchecked.append(status.name)
            cold = [entity_id for entity_id in valve_faults(learner.valve, "cold") if entity_id in climates]
            for entity_id in cold:
                add("cold_radiator", entity_id)
            for entity_id in valve_faults(learner.valve, "leak"):
                if entity_id in climates:
                    add("leaking_valve", entity_id)
            short = None if None in (status.temperature, status.setpoint) else status.setpoint - status.temperature  # type: ignore[operator]
            if not cold and short is not None and short >= PROGRESS_SHORT and learner.no_progress(now):
                add("no_progress")
            if (percent := slower(learner.heat_ups, now)) is not None:
                add("slower", percent=percent)
            for entity_id in climates:
                state = self.hass.states.get(entity_id)
                if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
                    if now - self._offline_since.setdefault(entity_id, now) >= THERMOSTAT_OFFLINE:
                        add("offline", entity_id)
                else:
                    self._offline_since.pop(entity_id, None)
                    if now - self._last_reported(registry, state) >= THERMOSTAT_SILENT:
                        add("silent", entity_id)
                if self._battery_low(registry, entity_id):
                    add("battery", entity_id)
            controlled = self.control.rooms.get(room[ROOM_AREA])
            if controlled is not None and (hint := suggest(controlled.manual, now)) is not None:
                data.suggestions.append({"area_id": status.area_id, "room": status.name, **hint})
        self._no_heat(data, snapshot)

    def _last_reported(self, registry: er.EntityRegistry, state: State) -> datetime:
        """When the thermostat's device last reported anything: some climate entities only write a change."""
        entry = registry.async_get(state.entity_id)
        items = er.async_entries_for_device(registry, entry.device_id) if entry is not None and entry.device_id else []
        others = [other for item in items if (other := self.hass.states.get(item.entity_id)) is not None and other.state not in (STATE_UNKNOWN, STATE_UNAVAILABLE)]
        return max(item.last_reported for item in (state, *others))

    def room_reports(self, room: dict[str, Any], now: datetime, silent: timedelta = SENSOR_SILENT) -> bool:
        """Whether a thermostat or valve of the room has reported anything lately."""
        registry = er.async_get(self.hass)
        states = [state for entity_id in (*room.get(ROOM_CLIMATES, []), *valve_readers(room)[1]) if (state := self.hass.states.get(entity_id)) is not None]
        return any(state.state not in (STATE_UNKNOWN, STATE_UNAVAILABLE) and now - self._last_reported(registry, state) <= silent for state in states)

    def _battery_low(self, registry: er.EntityRegistry, entity_id: str) -> bool:
        """A battery entity of the thermostat's own device says it is low."""
        entry = registry.async_get(entity_id)
        if entry is None or entry.device_id is None:
            return False
        for item in er.async_entries_for_device(registry, entry.device_id):
            state = self.hass.states.get(item.entity_id)
            if state is None or state.attributes.get("device_class") != "battery":
                continue
            if item.domain == "binary_sensor" and state.state == STATE_ON:
                return True
            level = _number(self.hass.states.get, item.entity_id) if item.domain == "sensor" else None
            if level is not None and level < BATTERY_LOW:
                return True
        return False

    def _update_issues(self, data: DegreeDealerData) -> None:
        """A repair for each kind of fault that somebody must do something about."""
        for kind in PROBLEM_ISSUES:
            issue_id = f"{kind}_{self.entry.entry_id}"
            found = [item for item in data.problems if item["kind"] == kind]
            if not found:
                async_delete_issue(self.hass, DOMAIN, issue_id)
                continue
            names = {f"{item['room']} ({item['entity_id']})" if item["entity_id"] else item["room"] for item in found}
            async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=IssueSeverity.WARNING,
                translation_key=kind,
                translation_placeholders={"rooms": ", ".join(sorted(names))},
            )

    def _weather_gives_outdoor(self, now: datetime) -> bool:
        """The weather entity gives a usable temperature now: what snapshot() takes when the outdoor sensor gives none."""
        weather_id = self.options.get(CONF_WEATHER)
        weather = self.hass.states.get(weather_id) if weather_id else None
        return (
            weather is not None
            and now - weather.last_updated < WEATHER_STALE
            and weather_celsius(weather.attributes.get("temperature"), weather.attributes.get("temperature_unit")) is not None
        )

    def _update_house_sensor_issues(self, now: datetime) -> None:
        """A repair for each chosen house sensor that gives no value for a while (house_sensors.py). Information only.

        Only the meter's observed fault time is kept in the learning store (over restarts); a temperature's wait is in
        memory, so a restart starts it again. While a fault waits, the repair is neither created nor deleted: one raised
        before a restart keeps its ignore. It is deleted only when the sensor gives values again, or is not chosen (or
        not read: the meter's daily statistic).
        """
        now = dt_util.as_utc(now)
        # time counts only between two updates of this run: nothing is added while Home Assistant is off; and at most
        # two update intervals per update (a clock jump or a suspended machine is not fault time)
        step = 0.0 if self._house_sensor_last is None else max(0.0, (now - self._house_sensor_last).total_seconds())
        step = min(step, 2 * UPDATE_INTERVAL.total_seconds())
        self._house_sensor_last = now
        weather = self._weather_gives_outdoor(now)
        waits = self.learner.house_sensor_gone  # the meter's observed fault time, kept over restarts
        for kind, option in HOUSE_SENSOR_OPTIONS.items():
            issue_id = f"house_sensor_{kind}_{self.entry.entry_id}"
            entity_id = self.options.get(option)
            if kind == "meter" and self.statistic_available:
                entity_id = None  # the daily statistic gives the meter's days: its state is not read
            # the reference and the limit count only when they are a sensor and the control mode uses them
            if kind == "reference" and (self.options.get(CONF_CONTROL_MODE) != CONTROL_SUPPLY or not str(entity_id).startswith("sensor.")):
                entity_id = None
            if kind == "limit" and (self.options.get(CONF_CONTROL_MODE) != CONTROL_RETURN or not str(entity_id).startswith("sensor.")):
                entity_id = None
            found = fault(kind, self.hass.states.get(entity_id), per_unit=self.per_unit, weather=weather) if entity_id else None
            if found is None:
                waits.pop(kind, None)
                self._house_sensor_waits.pop(kind, None)
                self._house_sensor_seen.pop(kind, None)
                async_delete_issue(self.hass, DOMAIN, issue_id)
                continue
            # a repair that names another sensor is for the sensor chosen before: it goes at once (also after a reload)
            issue = ir.async_get(self.hass).async_get_issue(DOMAIN, issue_id)
            # only an active repair: one loaded after a restart as inactive has no placeholders (and keeps the ignore)
            if issue is not None and issue.active and (issue.translation_placeholders or {}).get("entity") != str(entity_id):
                async_delete_issue(self.hass, DOMAIN, issue_id)
            if kind == "meter":
                stored = waits.get(kind)
                if stored is None or stored[0] != entity_id:
                    stored = waits[kind] = [str(entity_id), 0.0]
                    self._house_sensor_seen.pop(kind, None)
                stored[1] += step
                seen = self._house_sensor_seen[kind] = self._house_sensor_seen.get(kind, 0.0) + step
                due = stored[1] >= gone_after(kind).total_seconds() and seen >= GONE_AFTER.total_seconds()
            else:
                started = self._house_sensor_waits.get(kind)
                if started is None or started[0] != entity_id:
                    started = self._house_sensor_waits[kind] = (str(entity_id), now)
                due = now - started[1] >= gone_after(kind)
            if not due:
                continue  # still waiting: neither create nor delete
            async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=IssueSeverity.WARNING,
                translation_key=f"house_sensor_{kind}",
                translation_placeholders={"entity": str(entity_id)},
            )
        self._update_room_sensor_issues(now)

    def _update_room_sensor_issues(self, now: datetime) -> None:
        """One repair for all rooms whose temperature sensors give no value for 2 hours. Information only.

        A room uses its other sensors while they work; with none left its thermostat's own temperature, which the
        regulation does not use (controller._trusted); without that it has no temperature. The waits are in memory
        (a restart starts them again). While a sensor waits the repair is neither created nor deleted, so it keeps its
        ignore; a change in the list of due sensors updates the repair, which keeps the ignore too (HA keeps it).
        """
        issue_id = f"house_sensor_room_{self.entry.entry_id}"
        areas = ar.async_get(self.hass)
        seen: set[str] = set()
        gone_now: set[str] = set()  # the sensors that give no value now, waiting or due
        due: list[tuple[str, str]] = []  # (room name, sensor) of the sensors due
        for room in self.options.get(CONF_ROOMS, []):
            area = areas.async_get_area(room[ROOM_AREA])
            name = area.name if area is not None else room[ROOM_AREA]
            for entity_id in room.get(ROOM_TEMPERATURES, []):
                key = f"{room[ROOM_AREA]}:{entity_id}"
                seen.add(key)
                if fault("room", self.hass.states.get(entity_id)) is None:
                    self._room_sensor_waits.pop(key, None)
                    continue
                gone_now.add(entity_id)
                started = self._room_sensor_waits.setdefault(key, now)
                if now - started >= gone_after("room"):
                    due.append((name, entity_id))
        for key in set(self._room_sensor_waits) - seen:
            del self._room_sensor_waits[key]
        issue = ir.async_get(self.hass).async_get_issue(DOMAIN, issue_id)
        if due:
            sensors = ", ".join(sorted(f"{name} ({entity_id})" for name, entity_id in due))
            if issue is None or not issue.active or (issue.translation_placeholders or {}).get("sensors") != sensors:
                async_create_issue(
                    self.hass,
                    DOMAIN,
                    issue_id,
                    is_fixable=False,
                    severity=IssueSeverity.WARNING,
                    translation_key="house_sensor_room",
                    translation_placeholders={"sensors": sensors},
                )
        elif issue is not None:
            # the sensors the repair lists, read from its text (so a reload keeps them): an active repair goes when none
            # of them is still gone; an inactive one (after a restart, with its ignore) stays while any sensor is gone
            listed = set(ROOM_SENSOR_IN_TEXT.findall((issue.translation_placeholders or {}).get("sensors", "")))
            if not gone_now or (issue.active and not (listed & gone_now)):
                async_delete_issue(self.hass, DOMAIN, issue_id)
