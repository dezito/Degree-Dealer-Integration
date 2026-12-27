"""An extra heat source is switched on only when it should be, and never left on."""
from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry

from custom_components.degree_dealer.const import CONF_HEATERS, CONF_POWER_PRICE, CONF_ROOMS, ROOM_CONTROL, ROOM_HEATER, ROOM_HEATER_POWER

from .test_controller import LIVING, SWITCH, _setup, _switch, _tick

HEATER, PRICE, PUMP = "switch.fan_heater", "sensor.power_price", "climate.heat_pump"
SENSOR = "sensor.degree_dealer_living_room_extra_heat"


@pytest.fixture(autouse=True)
async def noon(hass: HomeAssistant, freezer) -> None:  # type: ignore[no-untyped-def]
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    freezer.move_to("2026-01-10 11:00:00+00:00")
    hass.config.currency = "DKK"


class Heater:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass, self.calls, self.deaf = hass, [], False
        for service in ("turn_on", "turn_off"):
            real = hass.services.async_services_internal()["switch"][service]

            async def route(call: ServiceCall, real: Any = real) -> None:
                ids = call.data["entity_id"]
                if ids not in (HEATER, [HEATER]):
                    await real.job.target(call)
                    return
                self.calls.append(call.service)
                if not self.deaf:
                    hass.states.async_set(HEATER, "on" if call.service == "turn_on" else "off")

            hass.services.async_register("switch", service, route)

    def take(self) -> list[str]:
        calls, self.calls = self.calls, []
        return calls


def price(hass: HomeAssistant, value: Any, unit: str = "kr/kWh") -> None:
    hass.states.async_set(PRICE, str(value), {"unit_of_measurement": unit}, force_update=True)


def options(entry, **changes: Any) -> dict[str, Any]:  # type: ignore[no-untyped-def]
    rooms = [dict(room) for room in entry.options[CONF_ROOMS]]
    rooms[0].update({ROOM_HEATER: HEATER, ROOM_HEATER_POWER: 1800})
    return {**entry.options, CONF_ROOMS: rooms, CONF_HEATERS: True, CONF_POWER_PRICE: PRICE, "heat_price": 0.8, **changes}


async def setup(hass: HomeAssistant, entry, temperature: float = 21.0, **changes: Any):  # type: ignore[no-untyped-def]
    hass.config_entries.async_update_entry(entry, options=options(entry, **changes))
    hass.states.async_set(HEATER, "off")
    price(hass, 0.5)
    thermostats = await _setup(hass, entry, temperature)
    heater = Heater(hass)
    await _switch(hass)
    thermostats.take()
    return thermostats, heater


async def step(hass: HomeAssistant, entry, freezer, temperature: float = 21.0, minutes: float = 5) -> None:  # type: ignore[no-untyped-def]
    freezer.tick(timedelta(minutes=minutes))
    hass.states.async_set("sensor.living_temperature", str(temperature), {"unit_of_measurement": "°C"}, force_update=True)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()


async def test_cheap_power_heats_the_room_and_the_radiators_wait(hass: HomeAssistant, entry, freezer) -> None:
    thermostats, heater = await setup(hass, entry)
    assert heater.take() == ["turn_on"]
    await step(hass, entry, freezer)
    assert thermostats.take() == [(LIVING, 20.0)]
    state = hass.states.get(SENSOR)
    assert state.state == "cheaper" and state.attributes["heating"] is True and state.attributes["limit"] == 0.76
    await step(hass, entry, freezer)
    assert thermostats.take() == [] and heater.take() == []
    # the room's target is as before: neither the plan nor the learning sees a colder one
    assert hass.states.get("climate.degree_dealer_living_room").attributes["temperature"] == 21.0
    price(hass, 0.9)
    await step(hass, entry, freezer)
    assert heater.take() == ["turn_off"] and hass.states.get(SENSOR).state == "too_expensive"
    assert thermostats.take() == [(LIVING, 21.0)]
    assert hass.states.get("climate.degree_dealer_living_room").attributes["preset_mode"] == "plan"
    assert hass.states.get(SENSOR).attributes["saved_total"] > 0


@pytest.mark.parametrize("changes", [{CONF_HEATERS: False}, {CONF_POWER_PRICE: "sensor.missing"}])
async def test_off_by_default_and_without_a_price(hass: HomeAssistant, entry, freezer, changes) -> None:  # type: ignore[no-untyped-def]
    _, heater = await setup(hass, entry, **changes)
    await step(hass, entry, freezer)
    assert heater.take() == []


async def test_nothing_without_the_control_switch(hass: HomeAssistant, entry, freezer) -> None:
    hass.config_entries.async_update_entry(entry, options=options(entry))
    hass.states.async_set(HEATER, "off")
    price(hass, 0.5)
    await _setup(hass, entry)
    heater = Heater(hass)
    await step(hass, entry, freezer)
    assert heater.take() == [] and hass.states.get(SENSOR).state == "control_off"


async def test_an_old_price_or_one_in_another_unit_is_none(hass: HomeAssistant, entry, freezer) -> None:
    _, heater = await setup(hass, entry)
    await step(hass, entry, freezer)
    heater.take()
    price(hass, 0.5, "kr")
    await step(hass, entry, freezer)
    assert heater.take() == ["turn_off"] and hass.states.get(SENSOR).state == "no_price"
    price(hass, 0.5)
    await step(hass, entry, freezer)
    assert heater.take() == ["turn_on"]
    for _ in range(4):
        await step(hass, entry, freezer, minutes=61)
    assert hass.states.get(HEATER).state == "off" and hass.states.get(SENSOR).state == "no_price"


async def test_a_window_stops_it_before_it_counts_as_open(hass: HomeAssistant, entry, freezer) -> None:
    _, heater = await setup(hass, entry)
    await step(hass, entry, freezer)
    heater.take()
    hass.states.async_set("binary_sensor.living_window", "on")
    await step(hass, entry, freezer, minutes=1)
    assert heater.take() == ["turn_off"] and hass.states.get(SENSOR).state == "window"


async def test_a_room_sensor_that_hangs_stops_it(hass: HomeAssistant, entry, freezer) -> None:
    _, heater = await setup(hass, entry, heater_run_minutes=0)
    for _ in range(30):
        price(hass, 0.5)
        await _tick(entry, freezer)
    assert hass.states.get(HEATER).state == "off" and hass.states.get(SENSOR).state == "no_temperature"


async def test_every_way_out_switches_it_off(hass: HomeAssistant, entry, freezer) -> None:
    _, heater = await setup(hass, entry)
    await step(hass, entry, freezer)
    heater.take()
    await hass.services.async_call("switch", "turn_off", {"entity_id": SWITCH}, blocking=True)
    assert heater.take()[0] == "turn_off"
    await _switch(hass)
    assert heater.take() == ["turn_on"]
    await step(hass, entry, freezer)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert heater.take() == ["turn_off"] and hass.states.get(HEATER).state == "off"


async def test_home_assistant_stops(hass: HomeAssistant, entry, freezer) -> None:
    thermostats, heater = await setup(hass, entry)
    await step(hass, entry, freezer)
    heater.take()
    assert thermostats.take() == [(LIVING, 20.0)]
    for shutdown in list(hass._shutdown_jobs):
        await hass.async_add_hass_job(shutdown.job, *shutdown.args)
    # off before the stop event, and the radiators are not left lower than the room's target
    assert heater.take() == ["turn_off"] and thermostats.take() == [(LIVING, 21.0)]
    await step(hass, entry, freezer)
    assert heater.take() == []


async def test_a_room_or_source_taken_out_is_switched_off(hass: HomeAssistant, entry, freezer) -> None:
    _, heater = await setup(hass, entry)
    await step(hass, entry, freezer)
    heater.take()
    rooms = [dict(room) for room in entry.options[CONF_ROOMS]]
    rooms[0][ROOM_CONTROL] = False
    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_ROOMS: rooms})
    await hass.async_block_till_done()
    assert hass.states.get(HEATER).state == "off" and "turn_on" not in heater.take()
    assert hass.states.get(SENSOR) is None


async def test_one_switched_on_by_hand_is_left_alone(hass: HomeAssistant, entry, freezer) -> None:
    thermostats, heater = await setup(hass, entry, heat_price=0.1)
    hass.states.async_set(HEATER, "on")
    await step(hass, entry, freezer)
    assert heater.take() == [] and thermostats.take() == [] and hass.states.get(SENSOR).state == "manual"


async def test_one_that_does_not_switch_off_raises_a_repair(hass: HomeAssistant, entry, freezer) -> None:
    _, heater = await setup(hass, entry)
    await step(hass, entry, freezer)
    heater.deaf = True
    price(hass, 5)
    for _ in range(8):
        await step(hass, entry, freezer)
    issue = (("degree_dealer", f"heater_stuck_on_{entry.entry_id}"))
    assert issue in ir.async_get(hass).issues
    heater.deaf = False
    await step(hass, entry, freezer)
    await step(hass, entry, freezer)
    assert issue not in ir.async_get(hass).issues


async def test_its_heat_is_no_stove_and_the_day_is_kept_out_of_the_heat_loss(hass: HomeAssistant, entry, freezer) -> None:
    _, heater = await setup(hass, entry, temperature=19.0)
    hass.states.async_set("sensor.living_heating_power", "0", {"unit_of_measurement": "%"})
    for index in range(8):
        await step(hass, entry, freezer, 19.0 + 0.25 * index)
    learner = entry.runtime_data.learner
    room = learner.room(entry.options[CONF_ROOMS][0]["area_id"])
    assert hass.states.get(SENSOR).state == "cheaper" and not room.extra_heated and room.heater_at is not None
    assert learner.sums["heater"] > 0
    # such a day has heat the meter does not know of
    day = {"samples": 288, "outdoor_samples": 288, "indoor": 21.0, "outdoor": 2.0, "meter_kwh": None}
    learner.days = [{**day, "date": "2026-01-08", "heater": 0.0}, {**day, "date": "2026-01-09", "heater": 0.2}]
    learner.meter_days = {"2026-01-08": 50.0, "2026-01-09": 40.0}
    assert [energy for *_, energy in learner.heat_loss_days()] == [50.0]
    assert set(learner.metered_days().values()) == {50.0, 40.0}


# -- BattMind -----------------------------------------------------------------------------------


def battmind(hass: HomeAssistant, action: str = "discharge_allowed", buy: float = 0.5, minutes: float = 15) -> MockConfigEntry:
    """BattMind's config entry and sensor, as BattMind has them (price_chart rows in local time without offset)."""
    found = hass.config_entries.async_entries("battmind")
    if found:
        battery = found[0]
    else:
        battery = MockConfigEntry(domain="battmind", state=ConfigEntryState.LOADED)
        battery.add_to_hass(hass)
        er.async_get(hass).async_get_or_create("sensor", "battmind", f"{battery.entry_id}_powerwall_action", suggested_object_id="battmind_powerwall_action")
    now = dt_util.now()
    start = now.replace(minute=0, second=0, microsecond=0, tzinfo=None)
    rows = [{"time": (start + timedelta(hours=hour)).isoformat(), "buy": buy, "sell": 0.1, "forecast": hour > 10} for hour in range(24)]
    hass.states.async_set("sensor.battmind_powerwall_action", action, {"valid_until": (now + timedelta(minutes=minutes)).isoformat(), "price_chart": rows})
    return battery


def hold(hass: HomeAssistant, held: bool = True) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def answer(call: ServiceCall) -> dict[str, Any]:
        calls.append(dict(call.data))
        return {"held": held and call.data["minutes"] > 0, "until": None, "reason": None if held else "planned_sale"}

    hass.services.async_register("battmind", "hold_battery", answer, supports_response=SupportsResponse.OPTIONAL)
    return calls


async def test_battminds_prices_and_its_battery_is_held_while_it_runs(hass: HomeAssistant, entry, freezer) -> None:
    battery = battmind(hass)
    calls = hold(hass)
    _, heater = await setup(hass, entry, **{CONF_POWER_PRICE: None})
    area = entry.options[CONF_ROOMS][0]["area_id"]
    assert heater.take() == ["turn_on"]
    assert calls == [{"config_entry_id": battery.entry_id, "minutes": 15, "source": f"degree_dealer.{area}"}]
    battmind(hass)
    await step(hass, entry, freezer)
    assert len(calls) == 2 and hass.states.get(SENSOR).attributes["battery"] == "held"
    battmind(hass, buy=2.0)
    await step(hass, entry, freezer, minutes=15)
    battmind(hass, buy=2.0)
    await step(hass, entry, freezer)
    assert heater.take() == ["turn_off"] and calls[-1]["minutes"] == 0


async def test_a_plan_that_is_no_longer_valid_has_no_price(hass: HomeAssistant, entry, freezer) -> None:
    battmind(hass, minutes=4)
    hold(hass)
    _, heater = await setup(hass, entry, **{CONF_POWER_PRICE: None})
    await step(hass, entry, freezer)
    assert heater.take() == ["turn_on", "turn_off"] and hass.states.get(SENSOR).state == "no_price"


async def test_a_battery_that_cannot_be_held_keeps_it_off(hass: HomeAssistant, entry, freezer) -> None:
    battmind(hass, "force_discharge", minutes=600)
    hold(hass, held=False)
    thermostats, heater = await setup(hass, entry)
    for _ in range(3):
        await step(hass, entry, freezer)
    assert heater.take() == [] and thermostats.take() == [] and hass.states.get(SENSOR).state == "battery"
    # the option off: the battery does not matter
    hass.config_entries.async_update_entry(entry, options={**entry.options, "heater_hold_battery": False})
    await hass.async_block_till_done()
    for _ in range(4):
        await step(hass, entry, freezer)
    assert heater.take() == ["turn_on"]


async def test_a_sale_that_begins_stops_it(hass: HomeAssistant, entry, freezer) -> None:
    battmind(hass, minutes=600)
    hold(hass)
    _, heater = await setup(hass, entry)
    await step(hass, entry, freezer)
    hold(hass, held=False)
    heater.take()
    await step(hass, entry, freezer)
    assert heater.take() == ["turn_off"]


@pytest.mark.parametrize(("action", "calls"), [("discharge_allowed", []), ("force_solar_only_charging", ["turn_on"])])
async def test_a_battmind_from_before_the_action(hass: HomeAssistant, entry, action, calls) -> None:  # type: ignore[no-untyped-def]
    battmind(hass, action)
    _, heater = await setup(hass, entry)
    assert heater.take() == calls


async def pump(hass: HomeAssistant, entry, action: str = "idle", mode: str = "off", **extra: Any) -> list[tuple[str, dict[str, Any]]]:  # type: ignore[no-untyped-def]
    """A heat pump as the source, with the control on; the calls it gets."""
    rooms = [dict(room) for room in entry.options[CONF_ROOMS]]
    rooms[0].update({ROOM_HEATER: PUMP, "heater_efficiency": 3.0, **extra})
    hass.config_entries.async_update_entry(entry, options=options(entry, **{CONF_ROOMS: rooms}))
    hass.states.async_set(PUMP, mode, {"temperature": 18, "min_temp": 16, "max_temp": 30, "target_temp_step": 1, "hvac_action": action})
    price(hass, 2.0)
    await _setup(hass, entry)
    sent: list[tuple[str, dict[str, Any]]] = []
    for service in ("set_temperature", "set_hvac_mode"):
        real = hass.services.async_services_internal()["climate"][service]

        async def route(call: ServiceCall, real: Any = real) -> None:
            if call.data["entity_id"] != PUMP:
                await real.job.target(call)
                return
            sent.append((call.service, dict(call.data)))
            state = hass.states.get(PUMP)
            hass.states.async_set(
                PUMP, call.data.get("hvac_mode", state.state), {**state.attributes, "temperature": call.data.get("temperature", 18), "hvac_action": action}
            )

        hass.services.async_register("climate", service, route)
    await _switch(hass)
    return sent


async def test_a_heat_pump_gets_the_target(hass: HomeAssistant, entry, freezer) -> None:
    sent = await pump(hass, entry)
    assert sent == [
        ("set_hvac_mode", {"entity_id": "climate.heat_pump", "hvac_mode": "heat"}),
        ("set_temperature", {"entity_id": "climate.heat_pump", "temperature": 21.0}),
    ]
    # idle at its setpoint is no hand that switched it off, and it has no longest run
    for _ in range(20):
        price(hass, 2.0)
        await step(hass, entry, freezer)
    assert len(sent) == 2 and hass.states.get(SENSOR).state == "cheaper"
    price(hass, 3.0)
    await step(hass, entry, freezer)
    assert sent[-1] == ("set_hvac_mode", {"entity_id": "climate.heat_pump", "hvac_mode": "off"})


async def test_a_meter_without_a_value_is_not_guessed_from_the_label(hass: HomeAssistant, entry, freezer) -> None:
    """The meter's next value holds that use too, so a guess would count it twice."""
    rooms = options(entry)[CONF_ROOMS]
    rooms[0]["heater_meter_entity_id"] = "sensor.heater_energy"
    hass.states.async_set("sensor.heater_energy", "10", {"unit_of_measurement": "kWh"})
    await setup(hass, entry, **{CONF_ROOMS: rooms})
    for value in ("10", "10", "10.1", "unavailable", "unavailable"):
        hass.states.async_set("sensor.heater_energy", value, {"unit_of_measurement": "kWh"})
        await step(hass, entry, freezer)
    assert hass.states.get(HEATER).state == "on"
    assert hass.states.get(SENSOR).attributes["kwh_total"] == 0.1 and hass.states.get(SENSOR).attributes["estimated"] is False


OFF = ("set_hvac_mode", {"entity_id": PUMP, "hvac_mode": "off"})


@pytest.mark.parametrize("way", ["control", "unload", "stop", "room"])
async def test_a_heat_pump_that_waits_at_its_setpoint_is_switched_off_too(hass: HomeAssistant, entry, freezer, way) -> None:  # type: ignore[no-untyped-def]
    sent = await pump(hass, entry)
    price(hass, 2.0)
    await step(hass, entry, freezer)
    assert sent[-1] != OFF
    if way == "control":
        await hass.services.async_call("switch", "turn_off", {"entity_id": SWITCH}, blocking=True)
    elif way == "unload":
        assert await hass.config_entries.async_unload(entry.entry_id)
    elif way == "stop":
        await entry.runtime_data.control.async_stop_heaters()
    else:
        rooms = [dict(room) for room in entry.options[CONF_ROOMS]]
        rooms[0].pop(ROOM_HEATER)
        hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_ROOMS: rooms})
        await hass.async_block_till_done()
        await step(hass, entry, freezer)
    assert OFF in sent and hass.states.get(PUMP).state == "off"


@pytest.mark.parametrize("mode", ["heat", "dry", "cool", "heat_cool"])
async def test_a_heat_pump_somebody_uses_is_theirs_also_while_it_waits(hass: HomeAssistant, entry, freezer, mode) -> None:  # type: ignore[no-untyped-def]
    sent = await pump(hass, entry, mode=mode)
    await step(hass, entry, freezer)
    assert sent == [] and hass.states.get(SENSOR).state == "manual"


async def test_a_heat_pump_set_to_cooling_meanwhile_is_let_go(hass: HomeAssistant, entry, freezer) -> None:
    sent = await pump(hass, entry)
    price(hass, 2.0)
    await step(hass, entry, freezer)
    sent.clear()
    hass.states.async_set(PUMP, "cool", hass.states.get(PUMP).attributes)
    price(hass, 9.0)
    await step(hass, entry, freezer)
    assert sent == [] and hass.states.get(SENSOR).state == "manual"


async def test_a_heat_pump_without_a_meter_counts_no_savings(hass: HomeAssistant, entry, freezer) -> None:
    await pump(hass, entry, action="heating", heater_power=1000)
    for _ in range(4):
        price(hass, 2.0)
        await step(hass, entry, freezer)
    shown = hass.states.get(SENSOR).attributes
    assert shown["heating"] is True and shown["kwh_total"] == 0 and shown["saved_total"] == 0


async def test_a_failing_update_stops_it(hass: HomeAssistant, entry, freezer, monkeypatch) -> None:
    thermostats, heater = await setup(hass, entry)
    await step(hass, entry, freezer)
    heater.take()

    def broken(*args: Any, **kwargs: Any) -> None:
        raise ValueError("a fault")

    with monkeypatch.context() as patch:
        patch.setattr(entry.runtime_data, "calculate", broken)
        await step(hass, entry, freezer)
        assert heater.take() == ["turn_off"] and thermostats.take()[-1] == (LIVING, 21.0)
    price(hass, 0.5)
    await step(hass, entry, freezer)
    assert heater.take() == ["turn_on"]
    await step(hass, entry, freezer)
    with monkeypatch.context() as patch:
        patch.setattr(entry.runtime_data.control, "_control_room", broken)
        await step(hass, entry, freezer)
        assert heater.take() == ["turn_off"]


async def test_a_replaced_source_that_is_offline_is_switched_off_when_it_is_back(hass: HomeAssistant, entry, freezer) -> None:
    _, heater = await setup(hass, entry)
    await step(hass, entry, freezer)
    heater.take()
    hass.states.async_set(HEATER, "unavailable")
    rooms = [dict(room) for room in entry.options[CONF_ROOMS]]
    rooms[0][ROOM_HEATER] = "switch.another"
    hass.states.async_set("switch.another", "unavailable")
    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_ROOMS: rooms})
    await hass.async_block_till_done()
    await step(hass, entry, freezer)
    assert heater.take() == []
    hass.states.async_set(HEATER, "on")
    await step(hass, entry, freezer)
    assert heater.take() == ["turn_off"]
    await step(hass, entry, freezer)
    await step(hass, entry, freezer)
    assert heater.take() == [] and list(entry.runtime_data.control.heaters.rooms) == [rooms[0]["area_id"]]


async def test_switched_on_by_hand_right_after_a_stop(hass: HomeAssistant, entry, freezer) -> None:
    _, heater = await setup(hass, entry)
    await step(hass, entry, freezer)
    price(hass, "unavailable")
    await step(hass, entry, freezer)
    assert heater.take()[-1] == "turn_off"
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=2))
    hass.states.async_set(HEATER, "on")
    await hass.async_block_till_done()
    await step(hass, entry, freezer)
    assert heater.take() == [] and hass.states.get(SENSOR).state == "manual"


async def test_one_that_said_off_before_it_was_is_switched_off_again(hass: HomeAssistant, entry, freezer) -> None:
    _, heater = await setup(hass, entry)
    await step(hass, entry, freezer)
    price(hass, "unavailable")
    await step(hass, entry, freezer)
    heater.take()
    freezer.tick(timedelta(seconds=10))
    hass.states.async_set(HEATER, "on")  # the command was lost
    await hass.async_block_till_done()
    await step(hass, entry, freezer)
    assert heater.take() == ["turn_off"]


async def test_a_battery_that_is_not_running_is_not_held(hass: HomeAssistant, entry, freezer) -> None:
    other = MockConfigEntry(domain="battmind", entry_id="battery")
    other.add_to_hass(hass)
    other.mock_state(hass, ConfigEntryState.SETUP_RETRY)
    er.async_get(hass).async_get_or_create("sensor", "battmind", "battery_powerwall_action", config_entry=other)
    _, heater = await setup(hass, entry)
    assert "turn_on" not in heater.take()


async def test_a_setpoint_the_heat_pump_refused_is_sent_again(hass: HomeAssistant, entry, freezer) -> None:
    sent = await pump(hass, entry)
    real = hass.services.async_services_internal()["climate"]["set_temperature"]
    entry.runtime_data.control.heaters.rooms[entry.options[CONF_ROOMS][0]["area_id"]].setpoint = 19.0

    async def refuse(call: ServiceCall) -> None:
        if call.data["entity_id"] == PUMP:
            raise HomeAssistantError("busy")
        await real.job.target(call)

    hass.services.async_register("climate", "set_temperature", refuse)
    price(hass, 2.0)
    await step(hass, entry, freezer)
    hass.services.async_register("climate", "set_temperature", real.job.target)
    sent.clear()
    price(hass, 2.0)
    await step(hass, entry, freezer)
    assert sent == [("set_temperature", {"entity_id": PUMP, "temperature": 21.0})]


async def test_every_house_battery_is_held(hass: HomeAssistant, entry, freezer) -> None:
    """One that can still discharge would feed the heater."""
    asked: list[str] = []
    for index in (1, 2):
        other = MockConfigEntry(domain="battmind", entry_id=f"battery_{index}")
        other.add_to_hass(hass)
        other.mock_state(hass, ConfigEntryState.LOADED)
        er.async_get(hass).async_get_or_create("sensor", "battmind", f"battery_{index}_powerwall_action", config_entry=other)

    async def hold(call: ServiceCall) -> dict[str, Any]:
        asked.append(call.data["config_entry_id"])
        return {"held": call.data["config_entry_id"] == "battery_1", "until": None, "reason": None}

    hass.services.async_register("battmind", "hold_battery", hold, supports_response=SupportsResponse.OPTIONAL)
    _, heater = await setup(hass, entry)
    assert set(asked) == {"battery_1", "battery_2"} and "turn_on" not in heater.take()
    assert hass.states.get(SENSOR).state in ("battery", "cheaper")
    assert list(entry.runtime_data.control.heaters.batteries.values()) == ["not_held"]
