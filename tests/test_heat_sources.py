"""What heats the house: district heating, gas, a heat pump or a boiler that only the thermostats control."""
from __future__ import annotations

from dataclasses import replace

import pytest

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError

from custom_components.degree_dealer.const import DOMAIN, default_options, heat_per_unit, heat_price, source_options
from custom_components.degree_dealer.learning import HouseLearner
from custom_components.degree_dealer.meters import energy_factor
from custom_components.degree_dealer.model import SetbackInputs, plan_setback, return_tariff_cost

from .conftest import OUTDOOR, set_climate, set_plant


def _options(source: str, **values) -> dict:  # type: ignore[no-untyped-def]
    return {**default_options(), "heat_source": source, **values}


def test_the_price_of_heat_from_the_price_of_the_fuel() -> None:
    assert heat_price(_options("district_heating", fuel_price=10.0)) == 0.75
    assert heat_price(_options("gas_boiler", fuel_price=10.5, heat_per_unit=10.5)) == 1.0
    # not entered: no guess that enlarges the heat, and no fuel price taken for the price of heat
    assert heat_price(_options("gas_boiler", fuel_price=10.5)) == 0.75 and heat_per_unit(_options("heat_pump")) == 1.0
    assert heat_price(_options("heat_pump", fuel_price=2.4, heat_per_unit=4)) == pytest.approx(0.6)
    assert heat_price(_options("boiler")) == 0.75  # not chosen yet
    assert heat_per_unit(_options("district_heating", heat_per_unit=9)) == 1.0


def test_only_district_heating_has_a_return_tariff() -> None:
    stored = {"return_tariff_entity_id": "sensor.tariff", "expected_return_entity_id": "sensor.expected", "return_penalty": 5.0}
    assert source_options(_options("district_heating", **stored))["return_penalty"] == 5.0
    used = source_options(_options("gas_boiler", **stored))
    assert used["control_mode"] == "supply" and source_options(_options("boiler"))["control_mode"] == "none"
    assert used["return_penalty"] == 0.0 and not {"return_tariff_entity_id", "expected_return_entity_id"} & used.keys()


def test_the_units_of_the_meter() -> None:
    assert energy_factor("MWh", None) == 1000 and energy_factor("m³", None) is None
    assert energy_factor("m³", 10.5) == 10.5 and energy_factor("L", 8.5) == 8.5
    assert energy_factor("kWh", 3.0) == 3.0 and energy_factor("bar", 3.0) is None


def test_a_new_efficiency_converts_the_stored_readings() -> None:
    learner = HouseLearner(days=[{"date": "2026-01-05", "meter_kwh": 100.0}, {"date": "2026-01-06", "meter_kwh": None}], meter_days={"2026-01-05": 10.0})
    learner.use_meter_factor(1.0, "sensor.power")
    learner.use_meter_factor(3.0, "sensor.power")
    learner.use_meter_factor(3.0, "sensor.power")
    assert learner.days[0]["meter_kwh"] == 300.0 and learner.meter_days == {"2026-01-05": 30.0}
    again = HouseLearner.from_dict(learner.to_dict())
    again.use_meter_factor(4.0, "sensor.power")
    assert again.days[0]["meter_kwh"] == pytest.approx(400.0)
    again.use_meter_factor(10.5, "sensor.gas")  # another meter: the days from before are heat already
    assert again.days[0]["meter_kwh"] == pytest.approx(400.0) and again.meter_factor == 10.5


def test_heating_back_up_costs_a_heat_pump_efficiency() -> None:
    inputs = SetbackInputs(
        comfort=21, outdoor=0, hours=8, ua=150, time_constant=40, heat_up_rate=1.0, heat_price=1.0, return_penalty=0,
        recovery_return_rise=3, min_room_temperature=16,
    )
    pump = replace(inputs, recovery_loss=0.15)
    assert return_tariff_cost(inputs, 10) == 0 and return_tariff_cost(pump, 10) == pytest.approx(1.5)
    nights = [plan_setback(item, 4, 0)[1] for item in (pump, inputs)]
    assert nights[0] and all(dear.net < cheap.net for dear, cheap in zip(*nights, strict=True))


@pytest.mark.parametrize(
    ("source", "mode", "asked", "hidden"),
    [
        ("boiler", "none", {"heat_per_unit"}, {"return_tariff_entity_id", "expected_return_entity_id", "target_return_temperature"}),
        ("gas_boiler", "supply", {"heat_per_unit", "target_return_temperature"}, {"return_tariff_entity_id"}),
        ("heat_pump", "supply", {"heat_per_unit"}, {"return_tariff_entity_id", "target_return_temperature"}),
    ],
)
async def test_a_house_without_district_heating(
    hass: HomeAssistant, areas: dict[str, str], source: str, mode: str, asked: set[str], hidden: set[str]
) -> None:
    """Set up without a supply and a return sensor, controlled by the thermostats, with a fuel meter."""
    set_plant(hass)
    set_climate(hass, "climate.bath_trv", 21.0, 21.0)
    hass.states.async_set("sensor.fuel", "1000", {"unit_of_measurement": "m³" if source == "gas_boiler" else "kWh", "state_class": "total_increasing"})
    flow = hass.config_entries.flow
    result = await flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await flow.async_configure(result["flow_id"], {"name": "House"})
    result = await flow.async_configure(result["flow_id"], {"outdoor_temperature_entity_id": OUTDOOR})
    assert result["errors"] == {"base": "plant_sensors_required"}
    result = await flow.async_configure(result["flow_id"], {"heat_source": source, "outdoor_temperature_entity_id": OUTDOOR})
    result = await flow.async_configure(result["flow_id"], {"areas": [areas["bath"]]})
    result = await flow.async_configure(result["flow_id"], {"climate_entity_ids": ["climate.bath_trv"]})
    assert result["step_id"] == "meter"
    fields = {str(key) for key in result["data_schema"].schema}
    assert asked <= fields and not hidden & fields
    result = await flow.async_configure(result["flow_id"], {"heat_energy_entity_id": "sensor.fuel"})
    fields = {str(key) for key in result["data_schema"].schema}
    assert "fuel_price" in fields and not {"heat_price", "return_penalty"} & fields
    result = await flow.async_configure(result["flow_id"], {"fuel_price": 9.0})
    result = await flow.async_configure(result["flow_id"], {})
    result = await flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    entry = result["result"]
    assert entry.options["control_mode"] == mode
    assert (entry.options.get("night_mode") == "economy") is (source == "heat_pump")
    coordinator = entry.runtime_data
    assert coordinator.last_update_success and coordinator.data.advice is None
    assert coordinator._snapshot.meter_kwh == pytest.approx(1000 * heat_per_unit(coordinator.options))
    assert (coordinator.data.return_target is not None) is (source == "gas_boiler")
    assert hass.states.get("select.house_heat_source").state == source


async def _choose(hass: HomeAssistant, source: str) -> None:
    await hass.services.async_call("select", "select_option", {"entity_id": "select.degree_dealer_heat_source", "option": source}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_another_source_on_the_dashboard_enlarges_nothing(hass: HomeAssistant, entry) -> None:
    """The price and the efficiency of the source before are not used, nor a guess."""
    set_plant(hass)
    set_climate(hass, "climate.living_trv", 21.0, 21.0)
    hass.config_entries.async_update_entry(entry, options={**entry.options, "heat_energy_entity_id": "sensor.heat"})
    hass.states.async_set("sensor.heat", "1000", {"unit_of_measurement": "kWh", "state_class": "total_increasing"})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    price = heat_price(entry.runtime_data.options)
    await _choose(hass, "heat_pump")
    coordinator = entry.runtime_data
    assert heat_price(coordinator.options) == price and coordinator.learner.meter_factor == 1.0
    assert coordinator._snapshot.meter_kwh == 1000 and coordinator.data.control_mode == "supply"
    modes = [state.attributes["options"] for state in hass.states.async_all("select") if "supply" in state.attributes["options"]]
    assert modes == [["supply", "none"]]
    hass.config_entries.async_update_entry(entry, options={**entry.options, "heat_per_unit": 3.0, "fuel_price": 2.4})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.runtime_data._snapshot.meter_kwh == 3000
    await _choose(hass, "gas_boiler")
    assert not {"heat_per_unit", "fuel_price"} & entry.options.keys() and entry.runtime_data._snapshot.meter_kwh == 1000
    await _choose(hass, "district_heating")
    assert entry.runtime_data.data.control_mode == "return"


async def test_district_heating_needs_its_sensors(hass: HomeAssistant, entry) -> None:
    set_plant(hass)
    options = {key: value for key, value in entry.options.items() if not key.startswith("return_temperature")}
    hass.config_entries.async_update_entry(entry, options={**options, "heat_source": "boiler"})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    with pytest.raises(ServiceValidationError):
        await _choose(hass, "district_heating")
    assert entry.options["heat_source"] == "boiler"
