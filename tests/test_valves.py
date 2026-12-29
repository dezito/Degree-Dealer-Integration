"""The rooms' valves set directly (valves.py): how far they open, and that none is left where nobody watches it."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from homeassistant.core import HomeAssistant, ServiceCall, State
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir

from custom_components.degree_dealer.control import RoomControl
from custom_components.degree_dealer.valves import (
    VALVE_LOST,
    VALVE_START,
    ValveState,
    due,
    given_up,
    opening,
    reachable,
    room_valves,
    valve_readers,
)

from .test_controller import LIVING, _setup, _switch, _tick

NOW = datetime(2026, 1, 10, 12, tzinfo=timezone.utc)
VALVE = "number.living_valve_opening"
CONTROL = "switch.degree_dealer_living_room_control_the_valve_directly"
SENSOR = "sensor.living_temperature"


@pytest.fixture(autouse=True)
async def noon(hass: HomeAssistant, freezer) -> None:  # type: ignore[no-untyped-def]
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    freezer.move_to("2026-01-10 11:00:00+00:00")


def _room(**values) -> RoomControl:  # type: ignore[no-untyped-def]
    return RoomControl(target=21.0, target_since=(NOW - timedelta(hours=3)).isoformat(), **values)


def test_the_opening_follows_the_room_and_learns_what_it_needs() -> None:
    room = _room()
    assert opening(room, NOW, 21.0, 21.0, False) == VALVE_START
    assert opening(room, NOW, 21.0, 20.0, False) == VALVE_START + 40
    assert opening(room, NOW, 21.0, 18.0, False) == 100 and opening(room, NOW, 21.0, 23.0, False) == 0
    assert room.valve_integral == VALVE_START  # fully open or closed teaches nothing
    now = NOW
    for _ in range(12):
        now += timedelta(minutes=5)
        opening(room, now, 21.0, 20.5, False)
    assert room.valve_integral == pytest.approx(VALVE_START + 6)  # half a degree short for an hour
    learnt = room.valve_integral
    for _ in range(12):
        now += timedelta(minutes=5)
        opening(room, now, 21.0, 20.5, True)  # a window, the sun or another heat source
    room.target_since = now.isoformat()
    opening(room, now + timedelta(minutes=5), 21.0, 20.5, False)  # just a new target
    assert room.valve_integral == learnt


def test_small_changes_wait_and_a_valve_that_is_moved_is_given_up() -> None:
    valve = ValveState(before=100, sent=40, sent_at=NOW.isoformat())
    soon, later = NOW + timedelta(minutes=5), NOW + timedelta(minutes=10)
    assert not due(valve, soon, 48, 40, False) and valve.confirmed
    assert due(valve, later, 48, 40, False) and not due(valve, later, 43, 40, False)
    assert due(valve, soon, 70, 40, False) and due(valve, soon, 43, 40, True)
    # the thermostat's own regulation moves it back, again and again
    now = NOW
    for _ in range(VALVE_LOST):
        assert not given_up(valve)
        now += timedelta(minutes=10)
        due(valve, now, 40, 40, False)
        assert due(valve, now, 40, 90, False)
    assert given_up(valve)
    # never taken
    assert given_up(ValveState(before=100, sent=40, sent_at=NOW.isoformat(), tries=4))
    assert not given_up(ValveState(before=100, sent=40, tries=3))


def test_which_entities_can_be_set() -> None:
    chosen = ["sensor.demand", "number.trv_valve_opening_degree", "number.trv_valve_closing_degree", "valve.floor"]
    config = {"climate_entity_ids": ["climate.a"], "valve_entity_ids": chosen}
    assert room_valves(config) == ["number.trv_valve_opening_degree", "valve.floor"]
    assert room_valves({**config, "climate_entity_ids": []}) == []
    assert valve_readers(config) == (True, ["sensor.demand"])
    assert valve_readers({"valve_entity_ids": chosen[1:2]}) == (False, chosen[1:2])
    assert valve_readers({}) == (False, [])


class Valves:
    """number.set_value for the valve: takes it, ignores it, or moves back."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass, self.calls, self.deaf = hass, [], False
        self.show(100)

    def show(self, value: float) -> None:
        self.hass.states.async_set(VALVE, str(value), {"min": 0, "max": 100, "step": 1, "unit_of_measurement": "%"})

    async def set_value(self, call: ServiceCall) -> None:
        self.calls.append(call.data["value"])
        if not self.deaf:
            self.show(call.data["value"])

    def take(self) -> list[float]:
        calls, self.calls = self.calls, []
        return calls


async def _valves(hass: HomeAssistant, entry, on: bool = True, temperature: float = 20.5):  # type: ignore[no-untyped-def]
    rooms = [{**room, "valve_entity_ids": [VALVE], "valve_control": on} if "climate.living_trv" in room["climate_entity_ids"] else room for room in entry.options["rooms"]]
    hass.config_entries.async_update_entry(entry, options={**entry.options, "rooms": rooms})
    valves = Valves(hass)
    thermostats = await _setup(hass, entry, temperature)
    real = hass.services.async_services_internal()["number"]["set_value"]

    async def route(call: ServiceCall) -> None:
        ids = call.data["entity_id"]
        if (ids if isinstance(ids, str) else ids[0]) == VALVE:
            await valves.set_value(call)
        else:
            await real.job.target(call)

    hass.services.async_register("number", "set_value", route)
    return thermostats, valves


def _temperature(hass: HomeAssistant, value: float | str) -> None:
    hass.states.async_set(SENSOR, str(value), {"unit_of_measurement": "°C"})


async def test_the_valve_is_only_set_when_chosen(hass: HomeAssistant, entry, freezer) -> None:
    _, valves = await _valves(hass, entry, on=False)
    await _switch(hass)
    await _tick(entry, freezer)
    assert valves.take() == [] and hass.states.get(CONTROL).state == "off"


async def test_the_valve_opens_as_the_room_needs_and_is_given_back(hass: HomeAssistant, entry, freezer) -> None:
    thermostats, valves = await _valves(hass, entry)
    await _tick(entry, freezer)
    assert valves.take() == []  # the house's own switch is off
    await _switch(hass)
    assert valves.take() == [40]
    # above the target, so the thermostat does not close it
    assert dict(thermostats.take())[LIVING] == 22.5
    state = hass.states.get(CONTROL)
    assert state.state == "on" and state.attributes["active"] is True and state.attributes["opening"] == 40
    assert entry.runtime_data.control.room(entry.options["rooms"][0]["area_id"]).override is None
    _temperature(hass, 19.0)
    for _ in range(4):
        await _tick(entry, freezer)
    assert valves.take() == [100]
    assert LIVING not in dict(thermostats.take())  # the valve does it, not the setpoint
    await _switch(hass, False)
    assert dict(thermostats.take())[LIVING] == 21.0
    assert hass.states.get(VALVE).state == "100.0"


async def test_a_window_closes_the_valve(hass: HomeAssistant, entry, freezer) -> None:
    thermostats, valves = await _valves(hass, entry)
    await _switch(hass)
    valves.take()
    thermostats.take()
    hass.states.async_set("binary_sensor.living_window", "on")
    await _tick(entry, freezer, 4)
    await _tick(entry, freezer, 4)
    assert valves.take() == [0] and dict(thermostats.take())[LIVING] == 7.0


async def test_without_the_rooms_sensor_the_thermostat_takes_over(hass: HomeAssistant, entry, freezer) -> None:
    thermostats, valves = await _valves(hass, entry)
    await _switch(hass)
    valves.take()
    thermostats.take()
    _temperature(hass, "unavailable")
    await _tick(entry, freezer)
    assert valves.take() == [100] and dict(thermostats.take())[LIVING] == 21.0
    assert hass.states.get(CONTROL).attributes["reason"] == "no_temperature"
    await _tick(entry, freezer)
    assert entry.runtime_data.control.room(entry.options["rooms"][0]["area_id"]).valves == {}
    _temperature(hass, 20.5)
    await _tick(entry, freezer)
    assert valves.take() == [40]


async def test_a_valve_that_does_not_take_it_is_reported_and_left(hass: HomeAssistant, entry, freezer) -> None:
    thermostats, valves = await _valves(hass, entry)
    valves.deaf = True
    await _switch(hass)
    for _ in range(9):
        await _tick(entry, freezer)
    assert valves.take() == [40, 40, 40]  # and it still has the opening it had
    issue = ir.async_get(hass).async_get_issue("degree_dealer", f"valve_not_keeping_{entry.entry_id}")
    assert issue is not None and issue.translation_placeholders == {"valves": VALVE}
    assert hass.states.get(CONTROL).attributes["reason"] == "not_kept"
    assert thermostats.take()[-1] != (LIVING, 22.5)
    # tried again after a day
    valves.deaf = False
    _temperature(hass, 20.5)
    await _tick(entry, freezer, 24 * 60)
    assert ir.async_get(hass).async_get_issue("degree_dealer", f"valve_not_keeping_{entry.entry_id}") is None


async def test_unloading_gives_the_valve_back(hass: HomeAssistant, entry) -> None:
    """And the thermostat its own setpoint: with the margin and an open valve the room would get too warm."""
    thermostats, valves = await _valves(hass, entry)
    await _switch(hass)
    assert valves.take() == [40] and dict(thermostats.take())[LIVING] == 22.5
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert valves.take() == [100] and dict(thermostats.take()) == {LIVING: 21.0}


async def test_unloading_with_the_window_open_leaves_frost(hass: HomeAssistant, entry, freezer) -> None:
    thermostats, valves = await _valves(hass, entry)
    await _switch(hass)
    hass.states.async_set("binary_sensor.living_window", "on")
    await _tick(entry, freezer, 4)
    await _tick(entry, freezer, 4)
    assert dict(thermostats.take())[LIVING] == 7.0
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert thermostats.take() == [] and valves.take()[-1] == 100


async def test_the_switch_works_with_the_control_running(hass: HomeAssistant, entry) -> None:
    """At once, without a reload: after one nothing is controlled until the next update."""
    thermostats, valves = await _valves(hass, entry)
    await _switch(hass)
    coordinator = entry.runtime_data
    thermostats.take()
    for on, setpoint, position in ((False, 21.0, 100), (True, 22.5, 40)):
        await hass.services.async_call("switch", "turn_on" if on else "turn_off", {"entity_id": CONTROL}, blocking=True)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert thermostats.take()[-1] == (LIVING, setpoint) and valves.take()[-1] == position
        assert hass.states.get(CONTROL).attributes["active"] is on and entry.runtime_data is coordinator


async def test_the_valve_control_survives_the_settings(hass: HomeAssistant, entry) -> None:
    """The room's page has no field for it: it must not be lost there."""
    await _valves(hass, entry)
    flow = hass.config_entries.options
    result = await flow.async_init(entry.entry_id)
    result = await flow.async_configure(result["flow_id"], {"next_step_id": "all"})
    for step in ("plant", "rooms", "room", "room", "meter", "economy", "control", "dashboard"):
        assert result["step_id"] == step
        given = {
            str(key): value
            for key in result["data_schema"].schema
            if (value := (key.description or {}).get("suggested_value")) is not None
        }
        result = await flow.async_configure(result["flow_id"], given)
        assert not result.get("errors")
    # the reload the saved settings start: unfinished, it leaves a timer behind when the test ends
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.options["rooms"][0]["valve_control"] is True


def test_the_opening_fits_the_entity() -> None:
    limited = State("number.a", "50", {"min": 5, "max": 100, "step": 1})
    coarse = State("number.b", "50", {"min": 0, "max": 100, "step": 10})
    assert [reachable(limited, value) for value in (0, 43, 100)] == [5, 43, 100]
    assert [reachable(coarse, value) for value in (0, 43, 100)] == [0, 40, 100]
    assert reachable(State("valve.a", "open", {}), 43.4) == 43


async def test_an_offline_valve_gets_its_opening_back_days_later(hass: HomeAssistant, entry, freezer) -> None:
    """And its last opening never passes for its own."""
    _, valves = await _valves(hass, entry)
    await _switch(hass)
    assert valves.take() == [40]
    hass.states.async_set(VALVE, "unavailable")
    await _tick(entry, freezer)
    await _tick(entry, freezer, 60 * 50)
    room = entry.runtime_data.control.room(entry.options["rooms"][0]["area_id"])
    assert room.valves[VALVE].before == 100
    await _switch(hass, False)
    valves.show(40)
    await _tick(entry, freezer)
    assert valves.take() == [100]


async def test_a_valve_that_does_not_take_it_back_is_tried_every_hour(hass: HomeAssistant, entry, freezer) -> None:
    _, valves = await _valves(hass, entry)
    await _switch(hass)
    valves.take()
    valves.deaf = True
    await _switch(hass, False)
    for _ in range(20):
        await _tick(entry, freezer, 5)
    assert 3 <= len(valves.take()) <= 5
    valves.deaf = False
    await _tick(entry, freezer, 65)
    assert valves.take() == [100]


async def test_a_fault_in_the_room_gives_the_valve_back(hass: HomeAssistant, entry, freezer, monkeypatch) -> None:
    thermostats, valves = await _valves(hass, entry)
    await _switch(hass)
    valves.take()
    thermostats.take()

    def broken(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        raise RuntimeError("broken")

    monkeypatch.setattr(entry.runtime_data.control, "_extra_heat", broken)
    await _tick(entry, freezer)
    assert valves.take() == [100] and dict(thermostats.take())[LIVING] == 21.0


async def test_a_silent_sensor_lets_go_after_two_hours(hass: HomeAssistant, entry, freezer) -> None:
    _, valves = await _valves(hass, entry)
    await _switch(hass)
    valves.take()
    await _tick(entry, freezer, 125)
    assert valves.take()[-1] == 100 and hass.states.get(CONTROL).attributes["active"] is False


async def test_a_number_that_closes_is_not_set(hass: HomeAssistant, entry) -> None:
    er.async_get(hass).async_get_or_create("number", "test", "trv_closing_degree", suggested_object_id="living_valve_opening")
    _, valves = await _valves(hass, entry)
    await _switch(hass)
    assert valves.take() == [] and hass.states.get(CONTROL).attributes["reason"] == "not_settable"


async def test_a_valve_entity(hass: HomeAssistant, entry, freezer) -> None:
    rooms = [{**room, "valve_entity_ids": ["valve.floor"], "valve_control": True} for room in entry.options["rooms"][:1]]
    hass.config_entries.async_update_entry(entry, options={**entry.options, "rooms": rooms})
    calls = []

    async def set_position(call: ServiceCall) -> None:
        calls.append(call.data["position"])
        hass.states.async_set("valve.floor", "open", {"current_position": call.data["position"], "supported_features": 4})

    hass.services.async_register("valve", "set_valve_position", set_position)
    hass.states.async_set("valve.floor", "open", {"current_position": 80, "supported_features": 4})
    await _setup(hass, entry, 20.5)
    await _switch(hass)
    await _switch(hass, False)
    assert calls == [40, 80]
