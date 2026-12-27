"""The heating plant: the controller's limit after the advice, and the boiler's relay after the rooms' need."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from homeassistant.core import Context, HomeAssistant, ServiceCall, State
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from custom_components.degree_dealer.coordinator import RoomReading
from custom_components.degree_dealer.plant_control import (
    BoilerState,
    PlantControl,
    PlantNow,
    PlantState,
    next_relay,
    next_value,
    plant_entity,
    to_entity,
    wants_heat,
)

from .conftest import set_climate, set_plant
from .test_controller import BATH, LIVING, _tick

NOW = datetime(2026, 1, 10, 12, tzinfo=timezone.utc)
LIMIT, RELAY = "number.ecl_return_limit", "switch.boiler"
PLANT, BOILER = "switch.degree_dealer_adjust_the_heating_plant", "switch.degree_dealer_control_the_boiler"
LOWER = PlantNow("lower", 39.0, 60.0, 25.0, 60.0)


@pytest.fixture(autouse=True)
async def noon(hass: HomeAssistant, freezer) -> None:  # type: ignore[no-untyped-def]
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    freezer.move_to("2026-01-10 11:00:00+00:00")


# -- the decisions --------------------------------------------------------------------


def test_the_limit_is_lowered_slowly_and_only_when_the_valves_say_something() -> None:
    assert next_value(PlantState(), NOW, 40.0, LOWER) == (39.0, None)
    recent = PlantState(changed_at=(NOW - timedelta(hours=2)).isoformat())
    assert next_value(recent, NOW, 40.0, LOWER) == (None, "waiting")
    assert next_value(PlantState(unsettled_at=(NOW - timedelta(hours=1)).isoformat()), NOW, 40.0, LOWER) == (None, "not_settled")
    for demand, reason in ((None, "no_heat_needed"), (0.0, "no_heat_needed"), (95.0, "valves_open")):
        assert next_value(PlantState(), NOW, 40.0, replace(LOWER, demand=demand)) == (None, reason)
    assert next_value(PlantState(), NOW, 40.0, replace(LOWER, all_read=False)) == (None, "room_not_read")
    # a limit set far below the value now: not in one step
    assert next_value(PlantState(), NOW, 80.0, replace(LOWER, target=50.0)) == (78.0, None)


def test_a_value_the_rooms_were_cold_below_is_not_tried_again_for_a_week() -> None:
    state = PlantState()
    cold = PlantNow("raise", 41.0, 100.0, 25.0, 60.0)
    assert next_value(state, NOW, 40.0, replace(cold, recovering=True)) == (None, "recovering")
    assert next_value(state, NOW, 40.0, cold) == (41.0, None)
    later = NOW + timedelta(days=1)
    assert next_value(state, later, 41.0, replace(LOWER, target=40.0)) == (None, "rooms_were_cold")
    assert next_value(state, later + timedelta(days=7), 41.0, replace(LOWER, target=40.0)) == (40.0, None)
    # not above the highest, and never lowered by it while the rooms are cold
    assert next_value(PlantState(), NOW, 60.0, replace(cold, target=60.0, action="hold"))[0] is None


def test_colder_outdoors_needs_hotter_water_before_the_rooms_notice() -> None:
    supply = PlantNow("hold", 40.0, 70.0, 20.0, 60.0, outdoor=0.0, follows_outdoor=True)
    assert next_value(PlantState(outdoor=5.0), NOW, 40.0, supply) == (45.0, None)
    assert next_value(PlantState(outdoor=2.0), NOW, 40.0, supply)[0] is None
    assert next_value(PlantState(outdoor=5.0), NOW, 40.0, replace(supply, follows_outdoor=False))[0] is None
    # nothing would lower it again while no room wants heat
    assert next_value(PlantState(outdoor=5.0), NOW, 40.0, replace(supply, demand=0.0))[0] is None


def test_what_the_cold_added_comes_off_when_it_gets_milder() -> None:
    supply = PlantNow("hold", 40.0, 70.0, 20.0, 60.0, outdoor=-3.0, follows_outdoor=True)
    state = PlantState(outdoor=5.0)
    assert next_value(state, NOW, 40.0, supply) == (48.0, None) and state.for_cold == 8.0
    state.outdoor = -3.0  # as after every change
    mild = replace(supply, outdoor=4.0)
    assert next_value(state, NOW, 48.0, replace(mild, outdoor=-1.0))[0] is None
    assert next_value(state, NOW, 48.0, mild) == (41.0, None) and state.for_cold == 1.0
    # never more than was added
    assert next_value(state, NOW, 41.0, replace(mild, outdoor=12.0)) == (40.0, None) and state.for_cold == 0
    assert next_value(state, NOW, 40.0, replace(mild, outdoor=20.0))[0] is None


def test_only_rooms_read_now_that_are_not_heating_up_ask_for_more() -> None:
    cold = PlantNow("raise", 42.0, 100.0, 25.0, 60.0, short=0)
    state = PlantState()
    assert next_value(state, NOW, 40.0, cold) == (None, "heating_up") and state.floor is None
    assert next_value(state, NOW, 40.0, replace(cold, short=1)) == (41.0, None)
    assert next_value(PlantState(), NOW, 40.0, replace(cold, short=2)) == (42.0, None)


def test_the_value_fits_the_entity() -> None:
    whole = State(LIMIT, "40", {"min": 5, "max": 150, "step": 1, "unit_of_measurement": "°C"})
    assert to_entity(whole, 40.5, True) == 41 and to_entity(whole, 40.5, False) == 40
    assert to_entity(State(LIMIT, "104", {"min": 41, "max": 300, "step": 1, "unit_of_measurement": "°F"}), 39.0, False) == 102
    # rounding never takes it below the lowest: 32 °C is 89.6 °F
    fahrenheit = State(LIMIT, "95", {"min": 41, "max": 300, "step": 1, "unit_of_measurement": "°F"})
    assert to_entity(fahrenheit, 32.0, False, 32.0, 60.0) == 90 and to_entity(whole, 40.5, True, 20.0, 40.5) == 40


def test_only_a_number_can_be_written() -> None:
    options = {"control_mode": "return", "return_limit_entity_id": LIMIT, "supply_reference_entity_id": "number.supply"}
    assert plant_entity(options) == LIMIT
    assert plant_entity({**options, "return_limit_entity_id": "sensor.limit"}) is None
    assert plant_entity({**options, "control_mode": "supply"}) == "number.supply"
    assert plant_entity({**options, "control_mode": "none"}) is None


def test_which_rooms_want_the_boiler() -> None:
    assert wants_heat(RoomReading("a", demand=20.0), False, 0.3) and not wants_heat(RoomReading("a", demand=10.0), False, 0.3)
    assert wants_heat(RoomReading("a", demand=10.0), True, 0.3) and not wants_heat(RoomReading("a", demand=0.0), True, 0.3)
    # a thermostat that does not say: by its temperature; one that cannot be read must not leave the room cold
    assert not wants_heat(RoomReading("a", temperature=20.8, setpoint=21.0), False, 0.3)
    assert wants_heat(RoomReading("a", temperature=20.8, setpoint=21.0), True, 0.3)
    assert wants_heat(RoomReading("a"), False, 0.3)


def test_the_shortest_run_and_pause() -> None:
    ten = timedelta(minutes=10)
    state = BoilerState(on=True, changed_at=(NOW - timedelta(minutes=5)).isoformat())
    assert next_relay(state, NOW, True, False, ten, ten) is True
    assert next_relay(state, NOW + ten, True, False, ten, ten) is False
    state = BoilerState(on=False, changed_at=(NOW - timedelta(minutes=5)).isoformat())
    assert next_relay(state, NOW, False, True, ten, ten) is False and next_relay(state, NOW + ten, False, True, ten, ten) is True
    # taken over again just after it was given back
    assert next_relay(BoilerState(changed_at=NOW.isoformat()), NOW, True, False, ten, ten) is True


# -- in Home Assistant ----------------------------------------------------------------


class Plant:
    """The controller's number and the boiler's relay."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass, self.calls, self.deaf = hass, [], False
        self.limit(42)
        hass.states.async_set(RELAY, "on")

    def limit(self, value: float | str) -> None:
        self.hass.states.async_set(LIMIT, str(value), {"min": 5, "max": 150, "step": 0.1, "unit_of_measurement": "°C"})

    def take(self) -> list:
        calls, self.calls = self.calls, []
        return calls


async def _start(hass: HomeAssistant, entry, **options) -> Plant:  # type: ignore[no-untyped-def]
    set_plant(hass, ret=30.0)
    set_climate(hass, LIVING, 21.0, 21.0, "heating")
    set_climate(hass, BATH, 23.0, 23.0)
    hass.states.async_set("sensor.living_temperature", "21", {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.living_heating_power", "60", {"unit_of_measurement": "%"})
    hass.states.async_set("binary_sensor.living_window", "off")
    plant = Plant(hass)
    chosen = {"return_limit_entity_id": LIMIT, "target_return_temperature": 35.0, **options}
    hass.config_entries.async_update_entry(entry, options={**entry.options, **chosen})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    services = hass.services.async_services_internal()
    for domain, names in (("number", ("set_value",)), ("switch", ("turn_on", "turn_off"))):
        for name in names:
            real = services[domain][name]

            async def route(call: ServiceCall, real=real, name=name) -> None:  # type: ignore[no-untyped-def]
                ids = call.data["entity_id"]
                entity_id = ids if isinstance(ids, str) else ids[0]
                if entity_id not in (LIMIT, RELAY):
                    await real.job.target(call)
                    return
                value = call.data["value"] if name == "set_value" else name == "turn_on"
                plant.calls.append(value)
                if plant.deaf:
                    return
                if entity_id == LIMIT:
                    plant.limit(value)
                else:
                    hass.states.async_set(RELAY, "on" if value else "off")

            hass.services.async_register(domain, name, route)
    return plant


async def _turn(hass: HomeAssistant, switch: str, on: bool = True) -> None:
    await hass.services.async_call("switch", "turn_on" if on else "turn_off", {"entity_id": switch}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_nothing_is_written_to_the_plant_before_its_switch_is_on(hass: HomeAssistant, entry, freezer) -> None:
    plant = await _start(hass, entry, heat_source="gas_boiler", boiler_entity_id=RELAY, control_mode="supply", supply_reference_entity_id=LIMIT)
    for _ in range(3):
        await _tick(entry, freezer)
    assert plant.take() == []
    assert hass.states.get(PLANT).state == "off" and hass.states.get(BOILER).state == "off"


async def test_the_switches_need_an_administrator(hass: HomeAssistant, entry, hass_admin_user) -> None:
    await _start(hass, entry, heat_source="gas_boiler", boiler_entity_id=RELAY, control_mode="supply", supply_reference_entity_id=LIMIT)
    user = await hass.auth.async_create_user("Test user", group_ids=["system-users"])
    for entity_id in (PLANT, BOILER):
        with pytest.raises(Unauthorized):
            await hass.services.async_call("switch", "turn_on", {"entity_id": entity_id}, blocking=True, context=Context(user_id=user.id))


async def test_the_return_limit_follows_the_advice_and_is_given_back(hass: HomeAssistant, entry, freezer) -> None:
    plant = await _start(hass, entry)
    await _turn(hass, PLANT)
    assert plant.take() == [41.0]
    await _tick(entry, freezer, 60)
    assert plant.take() == []
    await _tick(entry, freezer, 125)
    assert plant.take() == [40.0]
    state = hass.states.get(PLANT)
    assert state.attributes["active"] is True and state.attributes["original"] == 42.0
    await _turn(hass, PLANT, False)
    assert plant.take() == [42.0]
    await _tick(entry, freezer)
    assert plant.take() == [] and entry.runtime_data.control.plant.leaving == {}


async def test_stopping_gives_the_higher_limit_back_and_goes_on_after(hass: HomeAssistant, entry, freezer) -> None:
    plant = await _start(hass, entry)
    await _turn(hass, PLANT)
    plant.take()
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert plant.take() == [42.0]
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    await _tick(entry, freezer)
    assert plant.take() == [41.0]
    await _turn(hass, PLANT, False)
    assert plant.take() == [42.0]  # still the owner's


async def test_without_advice_the_limit_is_given_back(hass: HomeAssistant, entry, freezer) -> None:
    plant = await _start(hass, entry)
    await _turn(hass, PLANT)
    plant.take()
    hass.states.async_set("sensor.living_heating_power", "unavailable")
    set_climate(hass, LIVING, 21.0, 21.0, "unknown")
    await _tick(entry, freezer)
    assert plant.take() == []
    await _tick(entry, freezer, 125)
    assert plant.take() == [42.0] and hass.states.get(PLANT).attributes["reason"] == "no_advice"


async def test_without_the_return_temperature_nobody_sees_the_limit_bite(hass: HomeAssistant, entry, freezer) -> None:
    plant = await _start(hass, entry)
    await _turn(hass, PLANT)
    plant.take()
    hass.states.async_set(entry.options["return_temperature_entity_id"], "unavailable")
    await _tick(entry, freezer, 125)
    assert plant.take() == [42.0]


async def test_a_change_by_hand_is_left_alone_for_a_day(hass: HomeAssistant, entry, freezer) -> None:
    plant = await _start(hass, entry)
    await _turn(hass, PLANT)
    await _tick(entry, freezer)
    plant.take()
    plant.limit(50)
    for _ in range(3):
        await _tick(entry, freezer, 100)
    assert plant.take() == [] and hass.states.get(PLANT).attributes["reason"] == "by_hand"
    await _turn(hass, PLANT, False)
    assert plant.take() == []  # 50 is the owner's now


async def test_a_change_by_hand_just_before_it_is_turned_off_stays(hass: HomeAssistant, entry, freezer) -> None:
    plant = await _start(hass, entry)
    await _turn(hass, PLANT)
    assert plant.take() == [41.0]
    plant.limit(50)
    await _turn(hass, PLANT, False)
    await _tick(entry, freezer, 15)
    assert plant.take() == []


async def test_a_value_set_after_it_was_given_back_stays(hass: HomeAssistant, entry, freezer) -> None:
    plant = await _start(hass, entry)
    await _turn(hass, PLANT)
    await _turn(hass, PLANT, False)
    assert plant.take() == [41.0, 42.0]
    plant.limit(37)
    await _tick(entry, freezer, 15)
    assert plant.take() == [] and entry.runtime_data.control.plant.leaving == {}


async def test_the_owners_value_survives_turning_it_on_again_before_it_was_given_back(hass: HomeAssistant, entry, freezer) -> None:
    plant = await _start(hass, entry)
    await _turn(hass, PLANT)
    plant.deaf = True
    await _turn(hass, PLANT, False)
    plant.deaf = False
    await _turn(hass, PLANT)
    assert entry.runtime_data.control.plant.plant.before == 42.0
    plant.take()
    await _turn(hass, PLANT, False)
    assert plant.take() == [42.0]


async def test_a_change_while_home_assistant_was_stopped_is_by_hand(hass: HomeAssistant, entry, freezer) -> None:
    plant = await _start(hass, entry)
    await _turn(hass, PLANT)
    assert await hass.config_entries.async_unload(entry.entry_id)
    plant.take()
    plant.limit(47)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    await _tick(entry, freezer)
    assert plant.take() == [] and hass.states.get(PLANT).attributes["reason"] == "by_hand"


async def test_a_controller_that_reads_its_old_value_back_did_not_keep_it(hass: HomeAssistant, entry, freezer) -> None:
    plant = await _start(hass, entry)
    await _turn(hass, PLANT)
    plant.limit(42)
    await _tick(entry, freezer, 11)
    assert plant.take() == [41.0, 41.0] and entry.runtime_data.control.plant.plant.reason != "by_hand"


async def test_silent_thermostats_are_no_reason_to_lower(hass: HomeAssistant, entry, freezer) -> None:
    plant = await _start(hass, entry)
    await _turn(hass, PLANT)
    plant.take()
    await _tick(entry, freezer, 7 * 60)  # nothing has reported since
    await _tick(entry, freezer, 125)
    assert plant.take() == [42.0]


async def test_rooms_heating_up_after_an_absence_do_not_raise_the_limit(hass: HomeAssistant, entry, freezer) -> None:
    await _start(hass, entry)
    await _turn(hass, PLANT)
    plant, now = entry.runtime_data.control.plant, dt_util.now()
    areas = [room["area_id"] for room in entry.options["rooms"]]
    readings = {area: RoomReading("a", temperature=17.0, setpoint=17.0) for area in areas}
    plant._heating_up(now, readings, True, False)
    warm = {area: RoomReading("a", temperature=17.0, setpoint=21.0) for area in areas}
    assert plant.plant.warming == {}  # held at 17 °C: one colder than that is short of water
    plant._heating_up(now + timedelta(minutes=5), warm, False, False)
    plant._heating_up(now + timedelta(hours=5), warm, False, False)
    assert set(plant.plant.warming) == set(areas)
    plant._heating_up(now + timedelta(hours=5, minutes=5), {area: replace(room, temperature=20.9) for area, room in warm.items()}, False, False)
    assert plant.plant.warming == {}
    # a higher setpoint, for as long as a room may take
    plant._heating_up(now + timedelta(hours=6), {area: replace(room, setpoint=23.0) for area, room in warm.items()}, False, False)
    assert set(plant.plant.warming) == set(areas)
    plant._heating_up(now + timedelta(hours=9, minutes=1), {area: replace(room, setpoint=23.0) for area, room in warm.items()}, False, False)
    assert plant.plant.warming == {}


async def test_a_change_after_it_was_given_back_for_want_of_advice_stays(hass: HomeAssistant, entry, freezer) -> None:
    plant = await _start(hass, entry)
    await _turn(hass, PLANT)
    hass.states.async_set(entry.options["return_temperature_entity_id"], "unavailable")
    await _tick(entry, freezer, 125)
    assert plant.take() == [41.0, 42.0]
    plant.limit(50)
    await _turn(hass, PLANT, False)
    await _tick(entry, freezer, 15)
    assert plant.take() == []


async def test_a_slow_controller_still_gets_the_owners_value_back(hass: HomeAssistant, entry, freezer) -> None:
    plant = await _start(hass, entry)
    plant.deaf = True  # it shows the value only at its next poll
    await _turn(hass, PLANT)
    await _turn(hass, PLANT, False)
    assert plant.take() == [41.0, 42.0]
    plant.limit(41)
    await _tick(entry, freezer, 11)
    assert plant.take() == [42.0]


async def test_a_controller_that_was_away_as_it_was_turned_off(hass: HomeAssistant, entry, freezer) -> None:
    plant = await _start(hass, entry)
    await _turn(hass, PLANT)
    plant.take()
    hass.states.async_set(LIMIT, "unavailable")
    await _turn(hass, PLANT, False)
    assert plant.take() == []
    plant.limit(41)
    await _tick(entry, freezer)
    assert plant.take() == [42.0]


async def test_a_controller_that_does_not_keep_the_value(hass: HomeAssistant, entry, freezer) -> None:
    plant = await _start(hass, entry)
    plant.deaf = True
    await _turn(hass, PLANT)
    for _ in range(9):
        await _tick(entry, freezer)
    assert plant.take() == [41.0] * 3
    issue = ir.async_get(hass).async_get_issue("degree_dealer", f"plant_not_keeping_{entry.entry_id}")
    assert issue is not None and issue.translation_placeholders == {"entity": LIMIT}


async def test_the_boiler_follows_the_rooms(hass: HomeAssistant, entry, freezer) -> None:
    plant = await _start(hass, entry, heat_source="boiler", control_mode="none", boiler_entity_id=RELAY)
    assert hass.states.get(PLANT) is None
    await _turn(hass, BOILER)
    assert plant.take() == []  # on already, and the living room wants it
    state = hass.states.get(BOILER)
    assert state.attributes["heating"] is True and state.attributes["rooms"] == ["Living room"]
    hass.states.async_set("sensor.living_heating_power", "0", {"unit_of_measurement": "%"})
    await _tick(entry, freezer)
    assert plant.take() == [False]
    hass.states.async_set("sensor.living_heating_power", "60", {"unit_of_measurement": "%"})
    await _tick(entry, freezer)
    assert plant.take() == [] and hass.states.get(BOILER).attributes["reason"] == "shortest_pause"
    await _tick(entry, freezer, 6)
    assert plant.take() == [True]


@pytest.mark.parametrize(("fallback", "calls"), [("on", [True]), ("off", [])])
async def test_the_boiler_is_left_as_chosen(hass: HomeAssistant, entry, freezer, fallback: str, calls: list) -> None:
    plant = await _start(hass, entry, heat_source="boiler", control_mode="none", boiler_entity_id=RELAY, boiler_fallback=fallback)
    hass.states.async_set("sensor.living_heating_power", "0", {"unit_of_measurement": "%"})
    await _tick(entry, freezer)
    await _turn(hass, BOILER)
    assert plant.take() == [False]
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert plant.take() == calls


async def test_a_failed_update_leaves_the_boiler_as_chosen(hass: HomeAssistant, entry, freezer, monkeypatch) -> None:
    plant = await _start(hass, entry, heat_source="boiler", control_mode="none", boiler_entity_id=RELAY)
    hass.states.async_set("sensor.living_heating_power", "0", {"unit_of_measurement": "%"})
    await _tick(entry, freezer)
    await _turn(hass, BOILER)
    plant.take()

    def broken(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        raise RuntimeError("broken")

    monkeypatch.setattr(entry.runtime_data, "calculate", broken)
    await _tick(entry, freezer)
    await _tick(entry, freezer)
    assert plant.take() == [True]


async def test_the_boiler_by_hand_and_a_relay_that_does_not_answer(hass: HomeAssistant, entry, freezer) -> None:
    plant = await _start(hass, entry, heat_source="boiler", control_mode="none", boiler_entity_id=RELAY)
    await _turn(hass, BOILER)
    await _tick(entry, freezer)
    hass.states.async_set(RELAY, "off")
    await _tick(entry, freezer, 60)
    assert plant.take() == [] and hass.states.get(BOILER).attributes["reason"] == "by_hand"
    plant.deaf = True
    await _tick(entry, freezer, 185)
    for _ in range(3):
        await _tick(entry, freezer)
    assert set(plant.take()) == {True}
    assert ir.async_get(hass).async_get_issue("degree_dealer", f"boiler_not_answering_{entry.entry_id}") is not None


async def test_a_boiler_switched_off_for_service_stays_off(hass: HomeAssistant, entry, freezer) -> None:
    plant = await _start(hass, entry, heat_source="boiler", control_mode="none", boiler_entity_id=RELAY)
    hass.states.async_set("sensor.living_heating_power", "0", {"unit_of_measurement": "%"})
    await _tick(entry, freezer)
    await _turn(hass, BOILER)
    await _turn(hass, BOILER, False)
    assert plant.take() == [False, True]
    hass.states.async_set(RELAY, "off")
    await _tick(entry, freezer, 15)
    assert plant.take() == []


async def test_a_boiler_switched_off_by_hand_just_before_the_control_stays_off(hass: HomeAssistant, entry, freezer) -> None:
    plant = await _start(hass, entry, heat_source="boiler", control_mode="none", boiler_entity_id=RELAY)
    await _turn(hass, BOILER)
    hass.states.async_set(RELAY, "off")
    await _turn(hass, BOILER, False)
    await _tick(entry, freezer, 15)
    assert plant.take() == []


async def test_a_slow_relay_and_hanging_thermostats(hass: HomeAssistant, entry, freezer) -> None:
    plant = await _start(hass, entry, heat_source="boiler", control_mode="none", boiler_entity_id=RELAY)
    hass.states.async_set("sensor.living_heating_power", "0", {"unit_of_measurement": "%"})
    await _tick(entry, freezer)
    plant.deaf = True
    await _turn(hass, BOILER)
    await _turn(hass, BOILER, False)
    assert plant.take() == [False, True]  # it still showed on, but off was on its way
    plant.deaf = False
    await _tick(entry, freezer, 15)
    await _turn(hass, BOILER)
    assert plant.take() == [False]
    await _tick(entry, freezer, 25 * 60)  # no thermostat has said anything for a day
    assert plant.take() == [True]


async def test_a_relay_that_comes_back_off_after_a_power_cut_is_switched_on(hass: HomeAssistant, entry, freezer) -> None:
    plant = await _start(hass, entry, heat_source="boiler", control_mode="none", boiler_entity_id=RELAY)
    await _turn(hass, BOILER)
    for state in ("unavailable", "off"):
        hass.states.async_set(RELAY, state)
    await _tick(entry, freezer)
    assert plant.take() == [True]


async def test_the_boiler_ignores_a_valve_exercise_and_a_house_without_thermostats(hass: HomeAssistant, entry, freezer, monkeypatch) -> None:
    plant = await _start(hass, entry, heat_source="boiler", control_mode="none", boiler_entity_id=RELAY)
    hass.states.async_set("sensor.living_heating_power", "0", {"unit_of_measurement": "%"})
    await _tick(entry, freezer)
    await _turn(hass, BOILER)
    assert plant.take() == [False]
    control = entry.runtime_data.control
    area = entry.options["rooms"][0]["area_id"]
    now = dt_util.now() + timedelta(minutes=20)
    control.room(area).exercised_at = now.isoformat()
    readings = {room["area_id"]: RoomReading("a", demand=100.0 if room["area_id"] == area else 0.0) for room in entry.options["rooms"]}
    control.plant._update_boiler(now + timedelta(minutes=1), readings)
    assert control.plant.boiler.rooms == []
    options = {**control.plant.options, "rooms": [{**room, "climate_entity_ids": []} for room in entry.options["rooms"]]}
    monkeypatch.setattr(PlantControl, "options", options)
    assert control.plant._update_boiler(now, readings) == []
    assert control.plant.boiler.reason == "no_thermostats" and control.plant.leaving[RELAY]["value"] is True


async def test_removing_the_entry_gives_everything_back(hass: HomeAssistant, entry) -> None:
    plant = await _start(hass, entry)
    await _turn(hass, PLANT)
    plant.take()
    assert await hass.config_entries.async_remove(entry.entry_id)
    assert plant.take()[-1] == 42.0
