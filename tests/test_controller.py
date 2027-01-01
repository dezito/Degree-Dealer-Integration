"""The thermostats are written only when they should be, and never left in a bad state."""
from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest

from homeassistant.core import Context, HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError, Unauthorized
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

from custom_components.degree_dealer.const import NIGHT_KEYS, TEMPERATURE_KEYS
from custom_components.degree_dealer.discovery import discover_room

from .conftest import set_climate, set_plant

LIVING, BATH = "climate.living_trv", "climate.bath_trv"
ROOM = "climate.degree_dealer_living_room"
SWITCH = "switch.degree_dealer_control_thermostats"


class Thermostats:
    """climate.set_temperature: records the calls and lets the thermostats take them."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.calls: list[tuple[str, float]] = []
        self.data: list[dict[str, Any]] = []
        self.deaf = False
        self.fail = False

    async def set_temperature(self, call: ServiceCall) -> None:
        ids = call.data["entity_id"]
        entity_id = ids if isinstance(ids, str) else ids[0]
        self.data.append(dict(call.data))
        self.calls.append((entity_id, call.data["temperature"]))
        if self.fail:
            raise HomeAssistantError("offline")
        if not self.deaf:
            self.turn(entity_id, call.data["temperature"])

    def turn(self, entity_id: str, setpoint: float, mode: str | None = None) -> None:
        state = self.hass.states.get(entity_id)
        assert state is not None
        self.hass.states.async_set(entity_id, mode or state.state, {**state.attributes, "temperature": setpoint})

    def take(self) -> list[tuple[str, float]]:
        calls, self.calls = self.calls, []
        return calls


async def _setup(hass: HomeAssistant, entry, temperature: float = 21.0) -> Thermostats:  # type: ignore[no-untyped-def]
    set_plant(hass)
    set_climate(hass, LIVING, 21.5, 21.0)
    set_climate(hass, BATH, 23.0, 23.0)
    hass.states.async_set("sensor.living_temperature", str(temperature), {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.living_heating_power", "40", {"unit_of_measurement": "%"})
    hass.states.async_set("binary_sensor.living_window", "off")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    thermostats = Thermostats(hass)
    # Degree Dealer's own climate entities keep the real service
    real = hass.services.async_services_internal()["climate"]["set_temperature"]

    async def route(call: ServiceCall) -> None:
        ids = call.data["entity_id"]
        if (ids if isinstance(ids, str) else ids[0]) in (LIVING, BATH):
            await thermostats.set_temperature(call)
        else:
            await real.job.target(call)

    hass.services.async_register("climate", "set_temperature", route)
    return thermostats


async def _switch(hass: HomeAssistant, on: bool = True) -> None:
    await hass.services.async_call("switch", "turn_on" if on else "turn_off", {"entity_id": SWITCH}, blocking=True)


async def _tick(entry, freezer, minutes: float = 5) -> None:  # type: ignore[no-untyped-def]
    freezer.tick(timedelta(minutes=minutes))
    await entry.runtime_data.async_refresh()


@pytest.fixture(autouse=True)
async def noon(hass: HomeAssistant, freezer) -> None:  # type: ignore[no-untyped-def]
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    freezer.move_to("2026-01-10 11:00:00+00:00")


async def test_nothing_is_written_until_the_switch_is_on(hass: HomeAssistant, entry, freezer) -> None:
    thermostats = await _setup(hass, entry)
    for _ in range(5):
        await _tick(entry, freezer)
    assert thermostats.take() == []
    state = hass.states.get(ROOM)
    # what it would do is shown
    assert state is not None and state.attributes["temperature"] == 21.0 and state.attributes["controlling"] is False
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call("climate", "set_temperature", {"entity_id": ROOM, "temperature": 22}, blocking=True)
    assert thermostats.take() == []


async def test_the_switch_needs_an_administrator(hass: HomeAssistant, entry, hass_admin_user) -> None:
    await _setup(hass, entry)
    user = await hass.auth.async_create_user("Test user", group_ids=["system-users"])
    with pytest.raises(Unauthorized):
        await hass.services.async_call("switch", "turn_on", {"entity_id": SWITCH}, blocking=True, context=Context(user_id=user.id))
    assert entry.runtime_data.control.enabled is False


async def test_taking_over_keeps_the_day_temperature_and_writes_nothing_needless(hass: HomeAssistant, entry, freezer) -> None:
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    for _ in range(12):
        await _tick(entry, freezer)
    assert thermostats.take() == []
    assert hass.states.get("number.degree_dealer_living_room_offset").state == "0.0"
    assert hass.states.get("number.degree_dealer_bathroom_offset").state == "2.0"


async def test_the_offset_and_the_room_climate(hass: HomeAssistant, entry, freezer) -> None:
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    await hass.services.async_call(
        "number", "set_value", {"entity_id": "number.degree_dealer_living_room_offset", "value": 1}, blocking=True
    )
    assert thermostats.take() == [(LIVING, 22.0)]
    await hass.services.async_call("climate", "set_temperature", {"entity_id": ROOM, "temperature": 20}, blocking=True)
    assert thermostats.take() == [(LIVING, 20.0)]
    assert hass.states.get(ROOM).attributes["preset_mode"] == "manual"
    await hass.services.async_call("climate", "set_preset_mode", {"entity_id": ROOM, "preset_mode": "plan"}, blocking=True)
    assert thermostats.take() == [(LIVING, 22.0)]


def _fix_night(entry, depth: float = 2.0) -> None:  # type: ignore[no-untyped-def]
    """The plan of the coming night, as _plan_night fixes it."""
    coordinator = entry.runtime_data
    start, end = coordinator.data.window
    coordinator.learner.night_plan = {
        "start": start.isoformat(), "end": end.isoformat(), "depth": depth, "mode": "advice", "comfort": 22.0,
        "recovery_start": (end - timedelta(hours=3)).isoformat(), "decided_at": start.isoformat(),
    }


async def test_a_night_in_steps(hass: HomeAssistant, entry, freezer) -> None:
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    _fix_night(entry)
    freezer.move_to("2026-01-10 21:00:00+00:00")  # 22:00
    await _tick(entry, freezer, 0)
    assert sorted(thermostats.take()) == [(BATH, 21.0), (LIVING, 19.0)]
    # the learning sees the target, not a thermostat's setpoint
    assert entry.runtime_data.snapshot(hass.states.get, dt_util.now(), live=True).rooms[0][1].setpoint == 19.0
    # and so does the mean setpoint in the house charts: the targets, not the thermostats' setpoints
    await entry.runtime_data.async_refresh()
    assert entry.runtime_data.data.setpoint == 20.0
    hass.states.async_set("sensor.living_temperature", "19.0", {"unit_of_measurement": "°C"})
    set_climate(hass, BATH, 21.0, 21.0)
    freezer.move_to("2026-01-11 02:00:00+00:00")  # 03:00, heating starts
    await _tick(entry, freezer, 0)
    assert sorted(thermostats.take()) == [(BATH, 21.5), (LIVING, 19.5)]
    freezer.move_to("2026-01-11 05:00:00+00:00")  # 06:00, the night is over
    await _tick(entry, freezer, 0)
    assert sorted(thermostats.take()) == [(BATH, 23.0), (LIVING, 21.0)]


async def test_a_night_straight_to_the_day_temperature(hass: HomeAssistant, entry, freezer) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, "recovery_mode": "direct"})
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    _fix_night(entry)
    freezer.move_to("2026-01-10 21:00:00+00:00")
    await _tick(entry, freezer, 0)
    thermostats.take()
    freezer.move_to("2026-01-11 02:00:00+00:00")
    await _tick(entry, freezer, 0)
    assert sorted(thermostats.take()) == [(BATH, 23.0), (LIVING, 21.0)]


async def test_a_change_by_hand_in_the_night_holds_until_the_night_ends(hass: HomeAssistant, entry, freezer) -> None:
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    _fix_night(entry)
    freezer.move_to("2026-01-10 21:00:00+00:00")
    await _tick(entry, freezer, 0)
    await _tick(entry, freezer)
    thermostats.take()
    thermostats.turn(LIVING, 22.0)
    await _tick(entry, freezer)
    assert thermostats.take() == []
    assert hass.states.get(ROOM).attributes["temperature"] == 22.0
    freezer.move_to("2026-01-11 02:10:00+00:00")  # after the start of heating: still by hand
    await _tick(entry, freezer, 0)
    assert LIVING not in dict(thermostats.take())
    freezer.move_to("2026-01-11 05:00:00+00:00")
    await _tick(entry, freezer, 0)
    assert (LIVING, 21.0) in thermostats.take()
    assert hass.states.get(ROOM).attributes["preset_mode"] == "plan"


async def test_a_window_turns_the_room_down_and_up_again(hass: HomeAssistant, entry, freezer) -> None:
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    await _tick(entry, freezer)
    hass.states.async_set("binary_sensor.living_window", "on")
    await _tick(entry, freezer)
    assert thermostats.take() == [(LIVING, 7.0)]
    await _tick(entry, freezer, 30)
    assert thermostats.take() == []
    hass.states.async_set("binary_sensor.living_window", "off")
    await _tick(entry, freezer)
    assert thermostats.take() == [(LIVING, 21.0)]
    assert hass.states.get(ROOM).attributes["preset_mode"] == "plan"


async def test_the_thermostats_own_window_mode_is_no_wish_for_a_cold_room(hass: HomeAssistant, entry, freezer) -> None:
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    await _tick(entry, freezer)
    thermostats.turn(LIVING, 5.0)
    for _ in range(4):
        await _tick(entry, freezer)
    assert thermostats.take() == []
    assert hass.states.get(ROOM).attributes["temperature"] == 21.0
    # the learning sees the frost setpoint, as before
    assert entry.runtime_data.snapshot(hass.states.get, dt_util.now(), live=True).rooms[0][1].setpoint == 5.0
    # the mean setpoint leaves a frost setpoint out (the bathroom alone), and is unknown with no room left
    await entry.runtime_data.async_refresh()
    bath = entry.runtime_data.snapshot(hass.states.get, dt_util.now(), live=True).rooms[1][1].setpoint
    assert bath >= 10.0 and entry.runtime_data.data.setpoint == bath
    thermostats.turn(BATH, 5.0)
    await entry.runtime_data.async_refresh()
    assert entry.runtime_data.data.setpoint is None


async def test_a_thermostat_switched_off_stays_off(hass: HomeAssistant, entry, freezer) -> None:
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    thermostats.turn(LIVING, 21.0, "off")
    await hass.services.async_call(
        "number", "set_value", {"entity_id": "number.degree_dealer_living_room_offset", "value": 1}, blocking=True
    )
    await _tick(entry, freezer)
    assert thermostats.take() == []


async def test_a_target_missed_while_offline_is_sent_when_the_thermostat_is_back(hass: HomeAssistant, entry, freezer) -> None:
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    await _tick(entry, freezer)
    online = hass.states.get(LIVING)
    hass.states.async_set(LIVING, "unavailable")
    await hass.services.async_call(
        "number", "set_value", {"entity_id": "number.degree_dealer_living_room_offset", "value": 1}, blocking=True
    )
    await _tick(entry, freezer)
    assert thermostats.take() == []
    hass.states.async_set(LIVING, online.state, online.attributes)
    await _tick(entry, freezer, 1)
    assert thermostats.take() == [(LIVING, 22.0)]


async def test_a_thermostat_on_its_own_schedule_is_put_in_heat(hass: HomeAssistant, entry) -> None:
    thermostats = await _setup(hass, entry)
    hass.states.async_set(LIVING, "auto", {"current_temperature": 21, "temperature": 19.0, "hvac_modes": ["auto", "heat", "off"]})
    await _switch(hass)
    assert thermostats.data == [{"entity_id": LIVING, "temperature": 21.0, "hvac_mode": "heat"}]


async def test_the_regulation_moves_the_setpoint_not_the_target(hass: HomeAssistant, entry, freezer) -> None:
    thermostats = await _setup(hass, entry, temperature=20.5)
    await _switch(hass)
    for _ in range(36):
        hass.states.async_set("sensor.living_temperature", "20.5", {"unit_of_measurement": "°C"}, force_update=True)
        await _tick(entry, freezer)
    calls = thermostats.take()
    assert calls and {entity_id for entity_id, _ in calls} == {LIVING}  # the bathroom has no sensor of its own
    assert len(calls) <= 3 and calls[-1][1] > 21.0
    assert hass.states.get(ROOM).attributes["temperature"] == 21.0
    assert hass.states.get(ROOM).attributes["preset_mode"] == "plan"


async def test_a_silent_sensor_does_not_regulate(hass: HomeAssistant, entry, freezer) -> None:
    await _setup(hass, entry, temperature=20.5)
    await _switch(hass)
    freezer.tick(timedelta(hours=7))
    for _ in range(12):
        await _tick(entry, freezer)
    assert entry.runtime_data.control.room(entry.options["rooms"][0]["area_id"]).integral == 0


async def test_switched_off_the_thermostats_get_the_day_temperature(hass: HomeAssistant, entry, freezer) -> None:
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    _fix_night(entry)
    freezer.move_to("2026-01-10 21:00:00+00:00")
    await _tick(entry, freezer, 0)
    thermostats.take()
    await _switch(hass, False)
    assert sorted(thermostats.take()) == [(BATH, 23.0), (LIVING, 21.0)]
    await _tick(entry, freezer)
    assert thermostats.take() == []


async def test_removing_the_entry_hands_the_thermostats_back(hass: HomeAssistant, entry, freezer) -> None:
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    _fix_night(entry)
    freezer.move_to("2026-01-10 21:00:00+00:00")
    await _tick(entry, freezer, 0)
    thermostats.take()
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert sorted(thermostats.take()) == [(BATH, 23.0), (LIVING, 21.0)]


async def test_a_reload_keeps_the_control_and_writes_nothing(hass: HomeAssistant, entry, freezer) -> None:
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    _fix_night(entry)
    freezer.move_to("2026-01-10 21:00:00+00:00")
    await _tick(entry, freezer, 0)
    thermostats.take()
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    await _tick(entry, freezer)
    assert hass.states.get(SWITCH).state == "on"
    assert thermostats.take() == []
    assert hass.states.get(ROOM).attributes["temperature"] == 19.0


async def test_a_room_taken_out_of_the_control_is_handed_back(hass: HomeAssistant, entry, freezer) -> None:
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    _fix_night(entry)
    freezer.move_to("2026-01-10 21:00:00+00:00")
    await _tick(entry, freezer, 0)
    thermostats.take()
    rooms = [dict(room) for room in entry.options["rooms"]]
    rooms[0]["control_thermostats"] = False
    hass.config_entries.async_update_entry(entry, options={**entry.options, "rooms": rooms})
    await hass.async_block_till_done(wait_background_tasks=True)
    await _tick(entry, freezer)
    assert thermostats.take() == [(LIVING, 21.0)]
    assert er.async_get(hass).async_get(ROOM) is None


async def test_a_thermostat_that_takes_nothing_raises_a_repair(hass: HomeAssistant, entry, freezer) -> None:
    thermostats = await _setup(hass, entry)
    thermostats.deaf = True
    await _switch(hass)
    await hass.services.async_call(
        "number", "set_value", {"entity_id": "number.degree_dealer_living_room_offset", "value": 1}, blocking=True
    )
    for _ in range(8):
        await _tick(entry, freezer)
    issue_id = f"thermostat_not_accepting_{entry.entry_id}"
    issue = ir.async_get(hass).async_get_issue("degree_dealer", issue_id)
    assert issue is not None and issue.translation_placeholders == {"thermostats": LIVING}
    assert len(thermostats.take()) == 3
    thermostats.deaf = False
    thermostats.turn(LIVING, 22.0)
    await _tick(entry, freezer)
    assert ir.async_get(hass).async_get_issue("degree_dealer", issue_id) is None


async def test_coming_home_and_turning_a_thermostat_up_in_the_same_minutes_does_not_add_up(hass: HomeAssistant, entry, freezer) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, "presence_entity_id": "zone.home"})
    hass.states.async_set("zone.home", "0")
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    await _tick(entry, freezer, 40)
    assert (LIVING, 18.0) in thermostats.take()
    thermostats.turn(LIVING, 21.0)
    hass.states.async_set("zone.home", "1")
    await _tick(entry, freezer)
    assert hass.states.get(ROOM).attributes["temperature"] == 21.0


async def test_a_change_by_hand_just_after_a_write_is_kept(hass: HomeAssistant, entry, freezer) -> None:
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    await _number(hass, "living_room_offset", -1)
    thermostats.turn(LIVING, 21.0)  # back to what it was, before the next update
    await hass.async_block_till_done()
    await _tick(entry, freezer)
    await _tick(entry, freezer, 15)
    assert thermostats.take() == [(LIVING, 20.0)]
    assert hass.states.get(ROOM).attributes["temperature"] == 21.0


async def test_an_air_conditioner_is_left_alone(hass: HomeAssistant, entry, freezer) -> None:
    thermostats = await _setup(hass, entry)
    modes = {"hvac_modes": ["cool", "heat", "auto", "off"], "current_temperature": 25, "temperature": 23}
    await _switch(hass)
    for mode in ("cool", "auto"):
        hass.states.async_set(LIVING, mode, modes)
        hass.states.async_set("binary_sensor.living_window", "on")
        await _tick(entry, freezer)
        assert thermostats.take() == []


async def test_the_day_temperature_is_never_the_house_mean(hass: HomeAssistant, entry, freezer) -> None:
    await _setup(hass, entry)
    coordinator = entry.runtime_data
    coordinator.learner.comfort = 21.0
    area = entry.options["rooms"][1]["area_id"]
    coordinator.control.rooms.clear()
    bath = hass.states.get(BATH)
    hass.states.async_set(BATH, "unavailable")
    coordinator.learner.room(area).day_setpoint = None
    await _tick(entry, freezer)
    assert coordinator.control.room(area).comfort is None
    hass.states.async_set(BATH, bath.state, bath.attributes)
    await _tick(entry, freezer)
    assert coordinator.control.room(area).comfort == 23.0


async def test_a_thermostat_taken_out_of_a_room_is_handed_back_also_when_offline(hass: HomeAssistant, entry, freezer) -> None:
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    _fix_night(entry)
    freezer.move_to("2026-01-10 21:00:00+00:00")
    await _tick(entry, freezer, 0)
    thermostats.take()
    lowered = hass.states.get(LIVING)
    hass.states.async_set(LIVING, "unavailable")
    rooms = [dict(room) for room in entry.options["rooms"]]
    rooms[0]["climate_entity_ids"] = ["climate.other"]
    hass.config_entries.async_update_entry(entry, options={**entry.options, "rooms": rooms})
    await hass.async_block_till_done(wait_background_tasks=True)
    await _tick(entry, freezer)
    assert thermostats.take() == []
    hass.states.async_set(LIVING, lowered.state, lowered.attributes)
    await _tick(entry, freezer)
    assert thermostats.take() == [(LIVING, 21.0)]


async def test_a_thermostat_that_does_not_follow_is_learnt_as_it_is(hass: HomeAssistant, entry, freezer) -> None:
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    thermostats.deaf = True
    await _number(hass, "living_room_offset", -2)
    for _ in range(3):
        await _tick(entry, freezer)
    assert entry.runtime_data.snapshot(hass.states.get, dt_util.now(), live=True).rooms[0][1].setpoint == 21.0
    assert hass.states.get(ROOM).attributes["controlling"] is False


async def test_a_silent_presence_entity_does_not_keep_the_house_cold(hass: HomeAssistant, entry, freezer) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, "presence_entity_id": "zone.home"})
    hass.states.async_set("zone.home", "0")
    await _setup(hass, entry)
    await _switch(hass)
    await _tick(entry, freezer, 40)
    assert entry.runtime_data.control.away
    hass.states.async_set("zone.home", "unavailable")
    await _tick(entry, freezer)
    assert entry.runtime_data.control.away
    await _tick(entry, freezer, 361)
    assert not entry.runtime_data.control.away


async def test_a_failing_thermostat_does_not_stop_the_advice(hass: HomeAssistant, entry, freezer) -> None:
    thermostats = await _setup(hass, entry)
    thermostats.fail = True
    await _switch(hass)
    await hass.services.async_call(
        "number", "set_value", {"entity_id": "number.degree_dealer_living_room_offset", "value": 1}, blocking=True
    )
    await _tick(entry, freezer)
    assert entry.runtime_data.last_update_success


async def test_plan_presence_and_holiday(hass: HomeAssistant, entry, freezer) -> None:
    week = {"away_periods": {"saturday": [["12:30", "13:00"]]}, "day_temperature_saturday": 21.5}
    hass.config_entries.async_update_entry(entry, options={**entry.options, **week, "presence_entity_id": ["zone.home", "person.a"]})
    hass.states.async_set("zone.home", "2")
    hass.states.async_set("person.a", "not_home")  # one at home is enough
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    assert thermostats.take() == []  # both rooms keep what they had: their offsets are from 21.5
    await _number(hass, "saturday_day_temperature", 21)
    assert sorted(thermostats.take()) == [(BATH, 22.5), (LIVING, 20.5)]
    await _number(hass, "living_room_offset", 0)
    await _number(hass, "bathroom_offset", 2)
    assert sorted(thermostats.take()) == [(BATH, 23.0), (LIVING, 21.0)]
    await _tick(entry, freezer, 35)
    assert sorted(thermostats.take()) == [(BATH, 20.0), (LIVING, 18.0)]
    await _tick(entry, freezer, 30)
    assert sorted(thermostats.take()) == [(BATH, 23.0), (LIVING, 21.0)]
    # a trip to the shop changes nothing
    hass.states.async_set("zone.home", "0")
    await _tick(entry, freezer, 20)
    assert thermostats.take() == []
    await _tick(entry, freezer, 15)
    assert sorted(thermostats.take()) == [(BATH, 20.0), (LIVING, 18.0)]
    # an entity that does not answer is no arrival
    hass.states.async_set("zone.home", "unavailable")
    await _tick(entry, freezer)
    assert thermostats.take() == []
    mode = {"entity_id": "select.degree_dealer_house_mode"}
    await hass.services.async_call("select", "select_option", {**mode, "option": "home"}, blocking=True)
    assert sorted(thermostats.take()) == [(BATH, 23.0), (LIVING, 21.0)]
    end = dt_util.now() + timedelta(hours=12)
    await hass.services.async_call("datetime", "set_value", {"entity_id": "datetime.degree_dealer_holiday_ends", "datetime": end}, blocking=True)
    await hass.services.async_call("select", "select_option", {**mode, "option": "holiday"}, blocking=True)
    assert sorted(thermostats.take()) == [(BATH, 16.0), (LIVING, 16.0)]
    hass.states.async_set("zone.home", "0")
    set_climate(hass, BATH, 18.0, 16.0)
    hass.states.async_set("sensor.living_temperature", "18", {"unit_of_measurement": "°C"})
    await _tick(entry, freezer, 60)
    assert thermostats.take() == []
    # 5 K at 1 K/h and the margin: heating starts 5.5 hours before the end, with nobody home yet
    freezer.move_to(end - timedelta(hours=5.4))
    await _tick(entry, freezer, 0)
    assert dict(thermostats.take())[BATH] > 16.0
    assert entry.runtime_data.control.mode == "auto"


async def _number(hass: HomeAssistant, key: str, value: float, context: Context | None = None) -> None:
    data = {"entity_id": f"number.degree_dealer_{key}", "value": value}
    await hass.services.async_call("number", "set_value", data, blocking=True, context=context)
    await hass.async_block_till_done()


async def test_the_settings_on_the_dashboard_apply_at_once_without_a_reload(hass: HomeAssistant, entry) -> None:
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    coordinator = entry.runtime_data
    samples = coordinator.learner.to_dict()
    await hass.services.async_call(
        "select", "select_option", {"entity_id": "select.degree_dealer_house_mode", "option": "away"}, blocking=True
    )
    assert sorted(thermostats.take()) == [(BATH, 20.0), (LIVING, 18.0)]
    await _number(hass, "saturday_away_temperature", 17)
    assert sorted(thermostats.take()) == [(BATH, 19.0), (LIVING, 17.0)]
    await _number(hass, "sunday_away_temperature", 15)  # another day
    assert thermostats.take() == []
    for key, value in (("minimum_saving", 2.5), ("largest_setback", 2), ("lowest_room_temperature", 17.5), ("holiday_temperature", 15)):
        await _number(hass, key, value)
    await hass.services.async_call(
        "select", "select_option", {"entity_id": "select.degree_dealer_heating_up_after_the_night", "option": "direct"}, blocking=True
    )
    await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.degree_dealer_room_regulation"}, blocking=True)
    await hass.async_block_till_done()
    options = entry.options
    assert (options["min_saving"], options["max_setback"], options["min_room_temperature"]) == (2.5, 2, 17.5)
    assert (options["holiday_temperature"], options["recovery_mode"], options["room_regulation"]) == (15, "direct", False)
    assert entry.runtime_data is coordinator  # not reloaded
    assert coordinator.learner.to_dict() == samples  # and nothing learnt from it
    assert coordinator.data.min_room_temperature >= 17.5
    assert hass.states.get("number.degree_dealer_minimum_saving").state == "2.5"
    # any other setting still reloads
    hass.config_entries.async_update_entry(entry, options={**entry.options, "meter_lag_days": 1})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.runtime_data is not coordinator


async def test_a_rooms_settings_from_the_dashboard(hass: HomeAssistant, entry, freezer) -> None:
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    await _number(hass, "living_room_offset", -3)
    assert thermostats.take() == [(LIVING, 18.0)]
    regulation = er.async_get(hass).async_get("switch.degree_dealer_room_regulation").id
    switch = {"entity_id": "switch.degree_dealer_living_room_control_the_thermostats"}
    await hass.services.async_call("switch", "turn_off", switch, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    thermostats.turn(LIVING, 7.0)  # as with an open window
    await _tick(entry, freezer)
    assert hass.states.get(switch["entity_id"]).state == "off"  # still there, to turn on again
    assert er.async_get(hass).async_get(ROOM) is None
    # not taken for an old room's entity at a reload
    assert er.async_get(hass).async_get("switch.degree_dealer_room_regulation").id == regulation


async def _time(hass: HomeAssistant, key: str, value: str) -> None:
    await hass.services.async_call("time", "set_value", {"entity_id": f"time.degree_dealer_{key}", "time": value}, blocking=True)
    await hass.async_block_till_done()


async def test_the_nights_times_and_the_plants_limits(hass: HomeAssistant, entry) -> None:
    await _setup(hass, entry)
    await _time(hass, "sunday_night_starts", "20:00:00")  # another day
    assert dt_util.as_local(entry.runtime_data.data.window[0]).hour == 22
    await _time(hass, "saturday_night_starts", "23:00:00")
    await _time(hass, "sunday_night_ends", "08:00:00")
    assert [dt_util.as_local(at).hour for at in entry.runtime_data.data.window] == [23, 8]
    # a night that is still running when the next one starts, and one without a length
    for value in ("20:30:00", "23:00:00"):
        with pytest.raises(ServiceValidationError):
            await _time(hass, "sunday_night_ends", value)
    with pytest.raises(ServiceValidationError):
        await _number(hass, "lowest_return_limit", 70)
    assert hass.states.get("number.degree_dealer_highest_supply_temperature") is None
    mode = {"entity_id": "select.degree_dealer_what_the_controller_can_control", "option": "supply"}
    await hass.services.async_call("select", "select_option", mode, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get("number.degree_dealer_highest_supply_temperature").state == "80.0"
    assert er.async_get(hass).async_get("number.degree_dealer_lowest_return_limit") is None


async def test_new_times_during_a_night_keep_the_setback_and_move_the_heat_up(hass: HomeAssistant, entry, freezer) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, "recovery_mode": "direct"})
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    _fix_night(entry)
    freezer.move_to("2026-01-10 22:00:00+00:00")  # 23:00
    await _tick(entry, freezer, 0)
    thermostats.take()

    await _time(hass, "saturday_night_starts", "21:30:00")
    assert thermostats.take() == [] and entry.runtime_data.data.night_plan["depth"] == 2.0
    before = dt_util.parse_datetime(entry.runtime_data.data.night_plan["recovery_start"])
    await _time(hass, "sunday_night_ends", "05:00:00")
    plan = entry.runtime_data.data.night_plan
    assert plan["depth"] == 2.0 and dt_util.parse_datetime(plan["recovery_start"]) == before - timedelta(hours=1)
    # an end so near that the house cannot be warm: heat now
    await _time(hass, "sunday_night_ends", "00:30:00")
    assert sorted(thermostats.take()) == [(BATH, 23.0), (LIVING, 21.0)]


async def test_with_every_room_taken_out_the_switch_can_still_be_turned_off(hass: HomeAssistant, entry) -> None:
    await _setup(hass, entry)
    await _switch(hass)
    rooms = [{**room, "control_thermostats": False} for room in entry.options["rooms"]]
    hass.config_entries.async_update_entry(entry, options={**entry.options, "rooms": rooms})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(SWITCH).state == "on"
    await _switch(hass, False)
    assert hass.states.get(SWITCH).state == "off"


async def test_a_failed_hand_back_is_tried_again(hass: HomeAssistant, entry, freezer) -> None:
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    hass.states.async_set("binary_sensor.living_window", "on")
    await _tick(entry, freezer)
    assert thermostats.take() == [(LIVING, 7.0)]
    thermostats.fail = True
    rooms = [dict(room) for room in entry.options["rooms"]]
    rooms[0]["control_thermostats"] = False
    hass.config_entries.async_update_entry(entry, options={**entry.options, "rooms": rooms})
    await hass.async_block_till_done(wait_background_tasks=True)
    await _tick(entry, freezer)
    thermostats.fail = False
    thermostats.take()
    await _tick(entry, freezer)
    assert thermostats.take() == [(LIVING, 21.0)]


async def test_every_setting_is_on_the_dashboard(hass: HomeAssistant, entry) -> None:
    await _setup(hass, entry)
    shown = str(await hass.data["lovelace"].dashboards["degree-dealer"].async_load(False))
    entities = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    missing = [item for item in entities if item.domain != "sensor" and item.entity_id not in shown]
    # the weekly plan's own are in its card
    assert "custom:degree-dealer-weekly-plan-card" in shown and "sensor.degree_dealer_weekly_plan" in shown
    prefix = f"{entry.entry_id}_"
    assert {item.unique_id.removeprefix(prefix) for item in missing} == {*NIGHT_KEYS, *TEMPERATURE_KEYS}


async def test_the_settings_need_an_administrator(hass: HomeAssistant, entry, hass_admin_user) -> None:
    await _setup(hass, entry)
    before = dict(entry.options)
    user = await hass.auth.async_create_user("Test user", group_ids=["system-users"])
    context = Context(user_id=user.id)
    with pytest.raises(Unauthorized):
        await _number(hass, "minimum_saving", 0, context)
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            "switch", "turn_off", {"entity_id": "switch.degree_dealer_room_regulation"}, blocking=True, context=context
        )
    assert dict(entry.options) == before


async def test_a_thermostat_in_fahrenheit(hass: HomeAssistant, entry, freezer) -> None:
    hass.config.units = US_CUSTOMARY_SYSTEM
    thermostats = await _setup(hass, entry)
    set_climate(hass, LIVING, 70, 70)
    set_climate(hass, BATH, 73, 73)
    await _tick(entry, freezer)
    entry.runtime_data.control.room(entry.options["rooms"][0]["area_id"]).comfort = 21.0
    entry.runtime_data.control.room(entry.options["rooms"][1]["area_id"]).comfort = 23.0
    await _switch(hass)
    thermostats.take()
    await hass.services.async_call("climate", "set_temperature", {"entity_id": ROOM, "temperature": 68}, blocking=True)
    assert thermostats.take() == [(LIVING, 68.0)]


async def test_the_history_reads_the_target_of_a_controlled_room(hass: HomeAssistant, entry, freezer) -> None:
    """The replay must not learn the regulation's offset as the room's setpoint."""
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    coordinator = entry.runtime_data
    assert ROOM in coordinator.room_climates().values()
    thermostats.turn(LIVING, 23.0)  # as with an offset of 2 K
    living = coordinator.snapshot(hass.states.get, dt_util.now()).rooms[0][1]
    assert (living.setpoint, living.setpoint_max) == (21.0, 21.0)
    await _switch(hass, False)
    thermostats.turn(LIVING, 23.0)
    assert coordinator.snapshot(hass.states.get, dt_util.now()).rooms[0][1].setpoint == 23.0


async def test_discovery_never_finds_degree_dealers_own_climate(hass: HomeAssistant, entry, areas) -> None:
    await _setup(hass, entry)
    er.async_get(hass).async_update_entity(ROOM, area_id=areas["living"])
    assert discover_room(hass, areas["living"])["climate_entity_ids"] == [LIVING]


async def test_a_change_by_hand_is_remembered_for_the_suggestion(hass: HomeAssistant, entry) -> None:  # type: ignore[no-untyped-def]
    from custom_components.degree_dealer.control import RoomControl, note_manual

    room, now = RoomControl(), dt_util.now()
    note_manual(room, now, 22.04, "away")
    note_manual(room, now, 22.04, "holiday")
    assert room.manual == []  # an empty house is not how the rooms are used
    for _ in range(70):
        note_manual(room, now, 22.04, "day")
    assert len(room.manual) == 60
    assert room.manual[0] == [now.isoformat(), 22.04]


async def test_a_long_open_window_and_a_thermostat_that_falls_back(hass: HomeAssistant, entry, freezer) -> None:
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    hass.states.async_set("binary_sensor.living_window", "on")
    for _ in range(30):
        await _tick(entry, freezer)
    assert thermostats.take() == [(LIVING, 7.0)]
    hass.states.async_set("binary_sensor.living_window", "off")
    await _tick(entry, freezer)
    assert thermostats.take() == [(LIVING, 21.0)]
    # the integration showed 21 at once, but the command was lost: twice
    for _ in range(2):
        freezer.tick(timedelta(minutes=3))
        thermostats.turn(LIVING, 7.0)
        await _tick(entry, freezer)
        assert thermostats.take() == [(LIVING, 21.0)]
    # one that keeps going back is in its own frost mode: left alone in the end
    for _ in range(12):
        thermostats.turn(LIVING, 7.0)
        await _tick(entry, freezer)
    assert len(thermostats.take()) <= 3


async def test_a_hand_back_that_fails_is_tried_again_with_the_switch_off(hass: HomeAssistant, entry, freezer) -> None:
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    hass.states.async_set("binary_sensor.living_window", "on")
    await _tick(entry, freezer)
    assert thermostats.take() == [(LIVING, 7.0)]
    thermostats.fail = True
    await _switch(hass, False)
    for _ in range(12):
        await _tick(entry, freezer)
    assert 3 <= len(thermostats.take()) <= 4  # then once an hour
    thermostats.fail = False
    for _ in range(12):
        await _tick(entry, freezer)
    assert thermostats.take() == [(LIVING, 21.0)]
    for _ in range(12):
        await _tick(entry, freezer)
    assert thermostats.take() == []


async def test_a_hand_back_leaves_what_somebody_set_meanwhile(hass: HomeAssistant, entry, freezer) -> None:
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    hass.states.async_set("binary_sensor.living_window", "on")
    await _tick(entry, freezer)
    thermostats.fail = True
    await _switch(hass, False)
    thermostats.fail = False
    thermostats.take()
    thermostats.turn(LIVING, 18.0)
    for _ in range(3):
        await _tick(entry, freezer)
    assert thermostats.take() == []
    assert entry.runtime_data.control.handing == {}


async def test_a_change_on_the_dashboard_just_after_the_plan_changed_is_kept(hass: HomeAssistant, entry, freezer) -> None:
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    control = entry.runtime_data.control
    area = entry.options["rooms"][0]["area_id"]
    # the plan of the last update is not the one of now
    control.plans[area] = replace(control.plans[area], key="day:earlier")
    await hass.services.async_call("climate", "set_temperature", {"entity_id": ROOM, "temperature": 23}, blocking=True)
    assert thermostats.take() == [(LIVING, 23.0)]
    await _tick(entry, freezer)
    assert hass.states.get(ROOM).attributes["temperature"] == 23.0


async def test_another_attribute_does_not_confirm_a_setpoint(hass: HomeAssistant, entry, freezer) -> None:
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    thermostats.deaf = True
    control = entry.runtime_data.control
    area = entry.options["rooms"][0]["area_id"]
    for target in (19.0, 21.0):  # and back before the slow thermostat has moved
        await control.async_set_target(area, target)
    known = control.room(area).thermostats[LIVING]
    assert not known.confirmed
    state = hass.states.get(LIVING)
    hass.states.async_set(LIVING, state.state, {**state.attributes, "current_temperature": 20.9})
    await hass.async_block_till_done()
    assert not known.confirmed


async def test_a_change_just_after_the_night_starts_is_kept(hass: HomeAssistant, entry, freezer) -> None:
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    start = entry.runtime_data.data.window[0]
    freezer.move_to(start - timedelta(minutes=2))
    await _tick(entry, freezer, 0)
    freezer.move_to(start + timedelta(minutes=2))
    await hass.services.async_call("climate", "set_temperature", {"entity_id": ROOM, "temperature": 23}, blocking=True)
    assert dict(thermostats.take())[LIVING] == 23.0
    for _ in range(3):
        await _tick(entry, freezer)
    assert hass.states.get(ROOM).attributes["temperature"] == 23.0
    assert thermostats.take() == []


async def test_a_hand_back_the_thermostat_missed_is_sent_again(hass: HomeAssistant, entry, freezer) -> None:
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    hass.states.async_set("binary_sensor.living_window", "on")
    await _tick(entry, freezer)
    thermostats.take()
    thermostats.deaf = True  # the call is accepted, the thermostat does not hear it
    await _switch(hass, False)
    assert thermostats.take() == [(LIVING, 21.0)]
    state = hass.states.get(LIVING)
    hass.states.async_set(LIVING, "heat", {**state.attributes, "temperature": None})  # and is gone for a moment
    await _tick(entry, freezer)
    hass.states.async_set(LIVING, "heat", state.attributes)
    thermostats.deaf = False
    for _ in range(4):
        await _tick(entry, freezer)
    assert thermostats.take() == [(LIVING, 21.0)]
    assert entry.runtime_data.control.handing == {}


async def test_a_hand_back_while_a_setpoint_is_on_its_way(hass: HomeAssistant, entry, freezer) -> None:
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    thermostats.deaf = True
    hass.states.async_set("binary_sensor.living_window", "on")
    await _tick(entry, freezer)
    assert thermostats.take() == [(LIVING, 7.0)]
    thermostats.fail = True
    await _switch(hass, False)  # it still shows 21
    await _tick(entry, freezer)
    thermostats.fail = thermostats.deaf = False
    thermostats.take()
    thermostats.turn(LIVING, 7.0)  # now it arrives
    await _tick(entry, freezer)
    assert thermostats.take() == [(LIVING, 21.0)]


async def test_removing_the_entry_with_a_hand_back_waiting(hass: HomeAssistant, entry, freezer) -> None:
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    hass.states.async_set("binary_sensor.living_window", "on")
    await _tick(entry, freezer)
    thermostats.fail = True
    await _switch(hass, False)
    for _ in range(4):
        await _tick(entry, freezer)
    thermostats.fail = False
    thermostats.take()
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert thermostats.take() == [(LIVING, 21.0)]


async def test_a_thermostat_that_cannot_go_to_seven_falls_back(hass: HomeAssistant, entry, freezer) -> None:
    thermostats = await _setup(hass, entry)
    state = hass.states.get(LIVING)
    hass.states.async_set(LIVING, state.state, {**state.attributes, "min_temp": 8})
    await _switch(hass)
    hass.states.async_set("binary_sensor.living_window", "on")
    await _tick(entry, freezer)
    assert thermostats.take() == [(LIVING, 8.0)]
    hass.states.async_set("binary_sensor.living_window", "off")
    await _tick(entry, freezer)
    assert thermostats.take() == [(LIVING, 21.0)]
    freezer.tick(timedelta(minutes=3))
    thermostats.turn(LIVING, 8.0)
    await _tick(entry, freezer)
    assert thermostats.take() == [(LIVING, 21.0)]
