"""The options of the thermostat control, with thermostats: what is written, and that none is left in a bad state."""
from __future__ import annotations

from datetime import timedelta

import pytest

from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError, Unauthorized
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from pytest_homeassistant.common import MockConfigEntry

from custom_components.degree_dealer.automation import SummerStop
from custom_components.degree_dealer.const import DOMAIN
from custom_components.degree_dealer.diagnostics import async_get_config_entry_diagnostics

from .conftest import mock_options, set_climate, set_plant
from .test_controller import BATH, LIVING, ROOM, _number, _setup, _switch, _tick

pytestmark = pytest.mark.usefixtures("noon")
PLAN = "sensor.degree_dealer_weekly_plan"


@pytest.fixture
async def noon(hass: HomeAssistant, freezer) -> None:  # type: ignore[no-untyped-def]
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    freezer.move_to("2026-01-10 11:00:00+00:00")  # a Saturday


def _options(hass: HomeAssistant, entry, **options) -> None:  # type: ignore[no-untyped-def]
    hass.config_entries.async_update_entry(entry, options={**entry.options, **options})


def _area(entry, index: int = 0) -> str:  # type: ignore[no-untyped-def]
    return entry.options["rooms"][index]["area_id"]


async def _boost(hass: HomeAssistant, on: bool) -> None:
    data = {"entity_id": "switch.degree_dealer_living_room_boost"}
    await hass.services.async_call("switch", "turn_on" if on else "turn_off", data, blocking=True)


async def test_a_boost_and_back(hass: HomeAssistant, entry, freezer) -> None:
    thermostats = await _setup(hass, entry)
    with pytest.raises(HomeAssistantError):
        await _boost(hass, True)  # nothing is controlled yet
    await _switch(hass)
    await _boost(hass, True)
    assert thermostats.take() == [(LIVING, 23.0)]
    assert hass.states.get("switch.degree_dealer_living_room_boost").state == "on"
    await _tick(entry, freezer, 30)
    assert thermostats.take() == []
    await _tick(entry, freezer, 31)
    assert thermostats.take() == [(LIVING, 21.0)]
    assert hass.states.get("switch.degree_dealer_living_room_boost").state == "off"
    await _boost(hass, True)
    await _boost(hass, False)
    assert thermostats.take() == [(LIVING, 23.0), (LIVING, 21.0)]


async def test_a_change_by_hand_until_the_plan_is_chosen_again(hass: HomeAssistant, entry, freezer) -> None:
    _options(hass, entry, override_mode="until_resumed", away_periods={"saturday": [["13:00", "14:00"]]})
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    thermostats.turn(LIVING, 22.0)
    await _tick(entry, freezer)
    await _tick(entry, freezer, 65)
    assert hass.states.get(ROOM).attributes["temperature"] == 22.0  # though the house is away now
    thermostats.take()
    await hass.services.async_call("climate", "set_preset_mode", {"entity_id": ROOM, "preset_mode": "plan"}, blocking=True)
    assert thermostats.take() == [(LIVING, 18.0)]


async def test_the_valve_exercise_is_no_change_by_hand(hass: HomeAssistant, entry, freezer) -> None:
    _options(hass, entry, valve_exercise=True)
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    # one room at a time, 6 K above the room
    first = thermostats.take()
    assert first == [(LIVING, 27.0)]
    assert hass.states.get(ROOM).attributes["temperature"] == 21.0
    await _tick(entry, freezer)
    assert dict(thermostats.take())[LIVING] == 21.0
    await _tick(entry, freezer)
    for _ in range(6):
        await _tick(entry, freezer)
    assert (LIVING, 27.0) not in thermostats.take()
    assert hass.states.get(BATH).attributes["temperature"] == 23.0
    assert hass.states.get(LIVING).attributes["temperature"] == 21.0
    assert all(room.override is None and room.exercised_at for room in entry.runtime_data.control.rooms.values())


async def test_a_deaf_thermostat_after_the_exercise(hass: HomeAssistant, entry, freezer) -> None:
    _options(hass, entry, valve_exercise=True)
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    thermostats.deaf = True  # misses the end of the exercise
    await _tick(entry, freezer)
    thermostats.deaf = False
    for _ in range(3):
        await _tick(entry, freezer)
    assert hass.states.get(LIVING).attributes["temperature"] == 21.0
    assert entry.runtime_data.control.room(_area(entry)).override is None


async def test_switched_off_during_an_exercise(hass: HomeAssistant, entry) -> None:
    _options(hass, entry, valve_exercise=True)
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    thermostats.take()
    await _switch(hass, False)
    assert thermostats.take() == [(LIVING, 21.0)]


def _summer(entry) -> None:  # type: ignore[no-untyped-def]
    now = dt_util.now()
    entry.runtime_data.control.summer = SummerStop(25.0, now.isoformat(), (now - timedelta(days=3)).isoformat(), True)


async def test_the_summer_stop(hass: HomeAssistant, entry, freezer) -> None:
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    _summer(entry)
    await _tick(entry, freezer)
    assert thermostats.take() == []  # not chosen
    _options(hass, entry, summer_stop=True)
    await hass.async_block_till_done()
    assert sorted(thermostats.take()) == [(BATH, 7.0), (LIVING, 7.0)]
    # a room that gets cold is heated, and somebody who wants it warm gets it
    hass.states.async_set("sensor.living_temperature", "15.5", {"unit_of_measurement": "°C"})
    await _tick(entry, freezer)
    assert thermostats.take() == [(LIVING, 21.0)]
    await hass.services.async_call("climate", "set_temperature", {"entity_id": "climate.degree_dealer_bathroom", "temperature": 24}, blocking=True)
    assert thermostats.take() == [(BATH, 24.0)]
    await _switch(hass, False)
    assert (BATH, 23.0) in thermostats.take()


async def test_a_thermostat_turned_up_in_the_summer(hass: HomeAssistant, entry, freezer) -> None:
    _options(hass, entry, summer_stop=True)
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    _summer(entry)
    await _tick(entry, freezer)
    await _tick(entry, freezer)
    thermostats.take()
    thermostats.turn(LIVING, 23.0)
    await _tick(entry, freezer)
    assert hass.states.get(ROOM).attributes["temperature"] == 23.0
    assert hass.states.get(ROOM).attributes["preset_mode"] == "manual"
    await hass.services.async_call("climate", "set_preset_mode", {"entity_id": ROOM, "preset_mode": "plan"}, blocking=True)
    assert thermostats.take()[-1] == (LIVING, 7.0)


async def test_an_outdoor_sensor_that_hangs_does_not_keep_the_heating_off(hass: HomeAssistant, entry, freezer) -> None:
    _options(hass, entry, summer_stop=True)
    hass.states.async_set("sensor.living_temperature", "20", {"unit_of_measurement": "°C"})
    await _setup(hass, entry)
    await _switch(hass)
    _summer(entry)
    await _tick(entry, freezer)
    control = entry.runtime_data.control
    assert control.summer.active
    for _ in range(26):
        await _tick(entry, freezer, 30)  # the sensor says nothing
    assert not control.summer.active


async def test_an_exercise_taken_late_is_no_wish_for_27_degrees(hass: HomeAssistant, entry, freezer) -> None:
    _options(hass, entry, valve_exercise=True)
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    thermostats.turn(LIVING, 21.0)  # asleep: it still shows what it had
    for _ in range(4):
        await _tick(entry, freezer)
    thermostats.take()
    thermostats.turn(LIVING, 27.0)
    await _tick(entry, freezer)
    assert entry.runtime_data.control.room(_area(entry)).override is None
    assert (LIVING, 21.0) in thermostats.take()


async def test_a_stopped_heating_is_no_wish_for_a_cold_house(hass: HomeAssistant, entry, freezer) -> None:
    """The learning must not take frost for the rooms' comfort."""
    _options(hass, entry, summer_stop=True)
    await _setup(hass, entry)
    await _switch(hass)
    _summer(entry)
    comfort = entry.runtime_data.learner.comfort
    for _ in range(12):
        _summer(entry)
        await _tick(entry, freezer)
    assert entry.runtime_data.learner.comfort == comfort
    assert entry.runtime_data.control.room(_area(entry)).comfort == 21.0


async def test_a_fall_without_a_contact_lowers_the_room(hass: HomeAssistant, entry, freezer) -> None:
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    set_climate(hass, BATH, 23.0, 23.0)
    for _ in range(3):
        await _tick(entry, freezer)
    for on in (False, True):
        _options(hass, entry, window_drop_lowers=on)
        await hass.async_block_till_done()
        thermostats.take()
        control = entry.runtime_data.control
        data = entry.runtime_data.data
        for room in data.rooms:
            room.window_drop = True
        await control.async_update(dt_util.now(), data)
        # the living room has a contact of its own
        assert thermostats.take() == ([(BATH, 7.0)] if on else [])


async def test_on_the_way_home(hass: HomeAssistant, entry, freezer) -> None:
    _options(hass, entry, presence_entity_id="zone.home", distance_entity_id="sensor.distance")
    hass.states.async_set("zone.home", "0")
    far = {"unit_of_measurement": "m", "device_class": "distance"}
    hass.states.async_set("sensor.distance", "30000", far)
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    await _tick(entry, freezer, 40)
    assert dict(thermostats.take())[LIVING] == 18.0
    hass.states.async_set("sensor.distance", "9000", far)
    await _tick(entry, freezer)
    assert dict(thermostats.take())[LIVING] == 21.0
    # nobody arrived
    await _tick(entry, freezer, 125)
    assert dict(thermostats.take())[LIVING] == 18.0


async def test_a_day_off_has_the_sundays_plan(hass: HomeAssistant, entry, freezer) -> None:
    freezer.move_to("2026-01-12 11:00:00+00:00")  # Monday
    _options(hass, entry, workday_entity_id="binary_sensor.workday", away_periods={"monday": [["08:00", "16:00"]]})
    hass.states.async_set("binary_sensor.workday", "on")
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    assert dict(thermostats.take())[LIVING] == 18.0
    assert hass.states.get(PLAN).state == "away"
    hass.states.async_set("binary_sensor.workday", "off")
    await _tick(entry, freezer)
    assert dict(thermostats.take())[LIVING] == 21.0
    assert hass.states.get(PLAN).state == "day"
    hass.states.async_set("binary_sensor.workday", "unavailable")
    await _tick(entry, freezer)
    assert thermostats.take() == []


async def test_several_persons(hass: HomeAssistant, entry, freezer) -> None:
    _options(hass, entry, presence_entity_id=["person.a", "person.b"])
    hass.states.async_set("person.a", "not_home")
    hass.states.async_set("person.b", "home")
    await _setup(hass, entry)
    control = entry.runtime_data.control
    await _tick(entry, freezer, 60)
    assert not control.away
    hass.states.async_set("person.b", "Work")
    await _tick(entry, freezer, 20)
    assert not control.away  # the last one has only just left
    await _tick(entry, freezer, 15)
    assert control.away
    hass.states.async_set("person.b", "unavailable")
    await _tick(entry, freezer)
    assert control.away  # as it was
    hass.states.async_set("person.a", "home")
    await _tick(entry, freezer)
    assert not control.away


def _learnt(hass: HomeAssistant, entry) -> None:  # type: ignore[no-untyped-def]
    """Three nights with a measured heat-up of 1.5 K/h."""
    entry.runtime_data.learner.nights = [
        {
            "date": f"2026-01-0{day}", "start": f"2026-01-0{day}T22:00:00+01:00", "end": f"2026-01-0{day + 1}T06:00:00+01:00",
            "depth": 2.0, "valid": True, "comfort_reached": True, "heat_up_rate": 1.5,
        }
        for day in (6, 7, 8)
    ]


async def test_a_night_without_the_outdoor_temperature_is_not_lowered(hass: HomeAssistant, entry, freezer) -> None:
    await _setup(hass, entry)
    await _switch(hass)
    hass.states.async_set("sensor.ecl_outdoor", "unavailable")
    freezer.move_to("2026-01-10 20:30:00+00:00")
    await _tick(entry, freezer, 0)
    plan = entry.runtime_data.data.night_plan
    assert (plan["mode"], plan["depth"]) == ("plan", 0.0)
    # back during the night: lowered from then on
    freezer.move_to("2026-01-10 21:30:00+00:00")
    await _tick(entry, freezer, 0)
    assert entry.runtime_data.data.night_plan["depth"] == 0.0
    hass.states.async_set("sensor.ecl_outdoor", "5", {"unit_of_measurement": "°C", "device_class": "temperature"})
    await _tick(entry, freezer)
    assert entry.runtime_data.data.night_plan["depth"] == 1.0


async def test_a_sensor_gone_for_a_moment_does_not_cancel_the_setback(hass: HomeAssistant, entry, freezer) -> None:
    await _setup(hass, entry)
    await _switch(hass)
    freezer.move_to("2026-01-10 20:50:00+00:00")
    await _tick(entry, freezer, 0)
    assert entry.runtime_data.data.night_plan["depth"] == 1.0
    hass.states.async_set("sensor.ecl_outdoor", "unavailable")
    await _tick(entry, freezer)
    assert entry.runtime_data.data.night_plan["depth"] == 1.0


async def test_a_morning_away_is_not_judged_for_comfort(hass: HomeAssistant, entry, freezer) -> None:
    _options(hass, entry, away_periods={"sunday": [["06:00", "08:00"]]})
    await _setup(hass, entry)
    await _switch(hass)
    _learnt(hass, entry)
    freezer.move_to("2026-01-10 20:30:00+00:00")
    await _tick(entry, freezer, 0)
    plan = entry.runtime_data.data.night_plan
    assert plan["depth"] == 3.0 and plan["rate_learnt"] is False


async def test_a_control_switched_on_in_the_night_lowers_it(hass: HomeAssistant, entry, freezer) -> None:
    _options(hass, entry, recovery_mode="direct")
    thermostats = await _setup(hass, entry)
    freezer.move_to("2026-01-10 21:30:00+00:00")
    await _tick(entry, freezer, 0)
    assert entry.runtime_data.data.night_plan is None
    await _switch(hass)
    await _tick(entry, freezer)
    assert dict(thermostats.take())[LIVING] == 20.0


async def test_from_an_away_period_through_the_night_to_a_warm_morning(hass: HomeAssistant, entry, freezer) -> None:
    _options(hass, entry, recovery_mode="direct", away_periods={"saturday": [["16:00", "23:00"]]})
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    _learnt(hass, entry)
    freezer.move_to("2026-01-10 20:30:00+00:00")
    await _tick(entry, freezer, 0)
    assert dict(thermostats.take())[LIVING] == 18.0
    # from the day temperatures (21 and 23), not from what the rooms have while away
    assert entry.runtime_data.data.night_plan["comfort"] == 22.0
    freezer.move_to("2026-01-10 21:00:00+00:00")
    await _tick(entry, freezer, 0)
    assert LIVING not in dict(thermostats.take())  # 3 K below the day: as it was
    freezer.move_to(dt_util.parse_datetime(entry.runtime_data.data.night_plan["recovery_start"]))
    await _tick(entry, freezer, 0)
    assert dict(thermostats.take())[LIVING] == 21.0


async def test_the_night_has_the_plans_temperature_whatever_it_saves(hass: HomeAssistant, entry, freezer) -> None:
    _options(hass, entry, recovery_mode="direct", min_saving=1000, night_temperature_saturday=19)
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    freezer.move_to("2026-01-10 20:30:00+00:00")
    await _tick(entry, freezer, 0)
    # at most 1 K while the heat-up rate is a guess
    assert (entry.runtime_data.data.night_plan["mode"], entry.runtime_data.data.night_plan["depth"]) == ("plan", 1.0)
    _learnt(hass, entry)
    await _tick(entry, freezer, 0)
    plan = entry.runtime_data.data.night_plan
    assert (plan["mode"], plan["depth"]) == ("plan", 2.0)
    # changed before the night starts: planned anew
    await _number(hass, "saturday_night_temperature", 19.5)
    assert entry.runtime_data.data.night_plan["depth"] == 1.5
    freezer.move_to("2026-01-10 21:00:00+00:00")
    await _tick(entry, freezer, 0)
    assert sorted(thermostats.take()) == [(BATH, 21.5), (LIVING, 19.5)]


async def test_the_night_only_as_far_as_it_pays(hass: HomeAssistant, entry, freezer) -> None:
    _options(hass, entry, night_mode="economy", min_saving=1000)
    await _setup(hass, entry)
    await _switch(hass)
    freezer.move_to("2026-01-10 20:30:00+00:00")
    await _tick(entry, freezer, 0)
    plan = entry.runtime_data.data.night_plan
    assert plan is None or plan["depth"] == 0


async def test_without_the_control_the_advice_is_what_pays(hass: HomeAssistant, entry, freezer) -> None:
    _options(hass, entry, min_saving=1000)
    await _setup(hass, entry)
    freezer.move_to("2026-01-10 20:30:00+00:00")
    await _tick(entry, freezer, 0)
    plan = entry.runtime_data.data.night_plan
    assert plan is None or plan["mode"] != "plan"


async def _set_plan(hass: HomeAssistant, context: Context | None = None, entity_id: str = PLAN, **days) -> None:  # type: ignore[no-untyped-def]
    await hass.services.async_call(DOMAIN, "set_weekly_plan", {"entity_id": entity_id, **days}, blocking=True, context=context)
    await hass.async_block_till_done()


async def test_the_action_sets_the_plan_and_the_thermostats(hass: HomeAssistant, entry, hass_admin_user) -> None:
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    coordinator = entry.runtime_data
    await _set_plan(hass, saturday={"day_temperature": 20, "night_start": "23:30", "away_periods": [{"from": "17:00", "to": "18:00"}]})
    assert sorted(thermostats.take()) == [(BATH, 22.0), (LIVING, 20.0)]
    assert entry.runtime_data is coordinator  # not reloaded
    assert hass.states.get("number.degree_dealer_saturday_day_temperature").state == "20.0"
    assert hass.states.get("time.degree_dealer_saturday_night_starts").state == "23:30:00"
    week = hass.states.get(PLAN).attributes["week"]
    assert week["saturday"]["away_periods"] == [{"from": "17:00", "to": "18:00"}] and week["sunday"]["night_start"] == "22:00"
    before = dict(entry.options)
    user = await hass.auth.async_create_user("Test user", group_ids=["system-users"])
    with pytest.raises(Unauthorized):
        await _set_plan(hass, Context(user_id=user.id), monday={"day_temperature": 25})
    for wrong in ({"monday": {"day_temperature": 50}}, {"monday": {"night_end": "23:00"}}, {}):
        with pytest.raises(ServiceValidationError):
            await _set_plan(hass, **wrong)
    with pytest.raises(ServiceValidationError):
        await _set_plan(hass, None, "sensor.degree_dealer_night_setback", monday={"day_temperature": 20})
    assert dict(entry.options) == before


async def test_the_plan_in_fahrenheit(hass: HomeAssistant, entry) -> None:
    hass.config.units = US_CUSTOMARY_SYSTEM
    await _setup(hass, entry)
    await _set_plan(hass, monday={"day_temperature": 68})
    assert entry.options["day_temperature_monday"] == 20.0
    assert hass.states.get(PLAN).attributes["week"]["monday"]["day_temperature"] == 68


async def test_the_entities_of_the_previous_version_are_removed(hass: HomeAssistant, entry) -> None:
    registry = er.async_get(hass)
    room = f"{entry.entry_id}_room_{_area(entry)}"
    old = [
        ("time", f"{entry.entry_id}_night_start"), ("time", f"{entry.entry_id}_night_end"), ("select", f"{entry.entry_id}_presence_entity_id"),
        ("number", f"{entry.entry_id}_away_temperature"), ("number", f"{room}_day_temperature"), ("number", f"{room}_reduced_temperature"),
        ("select", f"{room}_schedule_entity_id"),
    ]
    for domain, unique_id in old:
        registry.async_get_or_create(domain, DOMAIN, unique_id, config_entry=entry)
    await _setup(hass, entry)
    assert [item for item in old if registry.async_get_entity_id(item[0], DOMAIN, item[1])] == []
    assert registry.async_get_entity_id("number", DOMAIN, f"{entry.entry_id}_away_temperature_monday")


async def test_the_diagnostics_tell_nothing_about_the_people(hass: HomeAssistant, entry) -> None:
    _options(hass, entry, notify_target="notify.anna_phone", distance_entity_id="sensor.anna_distance", presence_entity_id=["person.anna"], away_periods={"monday": [["08:07", "15:00"]]})
    await _setup(hass, entry)
    shown = str(await async_get_config_entry_diagnostics(hass, entry))
    assert "anna" not in shown and "08:07" not in shown


async def test_a_house_without_thermostats_has_a_plan_too(hass: HomeAssistant, areas) -> None:
    options = mock_options(areas)
    options["rooms"] = [{**room, "climate_entity_ids": []} for room in options["rooms"]]
    entry = MockConfigEntry(domain=DOMAIN, title="Degree Dealer", data={}, options=options)
    entry.add_to_hass(hass)
    await _setup(hass, entry)
    assert hass.states.get(PLAN).state == "day"
    assert hass.states.get("time.degree_dealer_monday_night_starts").state == "22:00:00"


@pytest.mark.parametrize(("cold", "early", "away"), [(False, "early_stop", 18.0), (True, "day", 20.0)])
async def test_a_cold_spell_keeps_an_away_period_warmer_and_begins_no_early_stop(hass: HomeAssistant, entry, freezer, cold, early, away) -> None:  # type: ignore[no-untyped-def]
    _options(hass, entry, early_stop=True, away_periods={"saturday": [["13:00", "17:00"]]}, cold_snap=cold, cold_snap_temperature=5.0)
    thermostats = await _setup(hass, entry)
    set_plant(hass, outdoor=0)
    for room in entry.runtime_data.learner.rooms.values():
        room.time_constant = 200.0
    await _switch(hass)
    await _tick(entry, freezer, 0)
    thermostats.take()
    freezer.move_to("2026-01-10 11:40:00+00:00")
    await _tick(entry, freezer, 0)
    assert hass.states.get(ROOM).attributes["reason"] == early
    freezer.move_to("2026-01-10 12:05:00+00:00")
    await _tick(entry, freezer, 0)
    assert hass.states.get(LIVING).attributes["temperature"] == away or dict(thermostats.take())[LIVING] == away


async def test_the_plan_for_the_next_24_hours(hass: HomeAssistant, entry, freezer) -> None:
    """On the weekly plan sensor, before a room's offset, in the house's unit; also with the control off."""
    _options(hass, entry, away_periods={"saturday": [["13:00", "14:00"]]})
    await _setup(hass, entry)
    attributes = hass.states.get(PLAN).attributes
    rows = attributes["next_24h"]
    assert [(row["start"][11:16], row["temperature"], row["reason"]) for row in rows][:3] == [
        ("12:00", 21.0, "day"), ("13:00", 18.0, "away_period"), ("14:00", 21.0, "day")
    ]
    assert rows[0]["start"] == "2026-01-10T12:00:00+01:00" and rows[-1]["end"] == "2026-01-11T12:00:00+01:00"
    assert (attributes["applied"], attributes["nobody_home"]) == (False, False)
    hass.config.units = US_CUSTOMARY_SYSTEM
    await _tick(entry, freezer)
    assert hass.states.get(PLAN).attributes["next_24h"][0]["temperature"] == 69.8


async def test_what_the_plan_for_the_next_24_hours_is_made_of(hass: HomeAssistant, entry, freezer, monkeypatch) -> None:
    """The controller's inputs: the night's plan or preview, its limit, the house mode, the presence and the switch."""
    from dataclasses import replace

    from custom_components.degree_dealer.control import MODE_AUTO, MODE_AWAY, MODE_HOLIDAY

    await _setup(hass, entry)
    control, now = entry.runtime_data.control, dt_util.now()
    data = entry.runtime_data.data
    assert control.outlook(now, None)["rows"][0]["reason"] == "day"  # before the first calculation: the plan alone
    window = (now.replace(hour=22), (now + timedelta(days=1)).replace(hour=6))
    night = {"depth": 2.0, "recovery_start": (window[1] - timedelta(hours=1)).isoformat(), "lowest_room_temperature": 20.0}
    fixed = control.outlook(now, replace(data, window=window, night_plan=night, night_preview=None))["rows"]
    # 2 K below 21 °C, but the night was fixed with 20 °C as its lowest room temperature
    assert [(row["temperature"], row["reason"], row["fixed"]) for row in fixed[1:3]] == [(20.0, "night", True), (21.0, "recovery", True)]
    preview = control.outlook(now, replace(data, window=window, night_plan=None, night_preview=night))["rows"]
    assert [row["fixed"] for row in preview[1:3]] == [False, False]

    holiday_end = now + timedelta(hours=10)
    monkeypatch.setattr(control, "_heat_up_lead", lambda *_: 2.0)
    control.mode, control.holiday_end = MODE_HOLIDAY, holiday_end
    rows = control.outlook(now, data)["rows"]
    # it ends early enough for the house to be warm at its end
    assert (rows[0]["reason"], rows[0]["temperature"], rows[0]["end"]) == ("holiday", float(entry.options["holiday_temperature"]), holiday_end - timedelta(hours=2))
    control.mode = MODE_AWAY
    assert {row["reason"] for row in control.outlook(now, data)["rows"]} == {"away"}
    control.mode, control.away = MODE_AUTO, True
    assert control.outlook(now, data)["nobody_home"] is True
    control.away = False

    await _switch(hass)
    await _tick(entry, freezer)
    assert hass.states.get(PLAN).attributes["applied"] is True
