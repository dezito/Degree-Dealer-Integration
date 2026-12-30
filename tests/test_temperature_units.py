"""Which unit is a temperature: a number in a unit that is no temperature gives no temperature (never °C)."""

from __future__ import annotations

import pytest

from homeassistant.core import State

from custom_components.degree_dealer.coordinator import _celsius, weather_celsius
from custom_components.degree_dealer.house_sensors import GONE, fault
from custom_components.degree_dealer.plant_control import _celsius_of, celsius, to_entity
from custom_components.degree_dealer.temperature_units import CELSIUS, FAHRENHEIT, KELVIN, temperature_unit


@pytest.mark.parametrize(
    "unit",
    ["°C", "C", "℃", "° C", "degC", "Celsius", "celsius", "c", " °c "],
)
def test_celsius_spellings(unit: str) -> None:
    assert temperature_unit(unit) == CELSIUS


@pytest.mark.parametrize("unit", ["°F", "F", "℉", "degF", "Fahrenheit", "f"])
def test_fahrenheit_spellings(unit: str) -> None:
    assert temperature_unit(unit) == FAHRENHEIT


@pytest.mark.parametrize("unit", ["K", "kelvin", "Kelvin"])
def test_kelvin_spellings(unit: str) -> None:
    assert temperature_unit(unit) == KELVIN


@pytest.mark.parametrize("unit", ["W", "%", "C/s", "m³", "kWh", "lx", "hPa", "dBm", "°", "Cc", "kelvins", 5, 21.0])
def test_a_unit_that_is_no_temperature_is_none(unit: object) -> None:
    assert temperature_unit(unit) is None
    assert temperature_unit(unit, missing=None) is None


def test_no_unit_is_the_default() -> None:
    assert temperature_unit(None) == CELSIUS
    assert temperature_unit("") == CELSIUS
    assert temperature_unit("  ") == CELSIUS
    assert temperature_unit(None, missing=None) is None
    assert temperature_unit("", missing=None) is None


def test_a_sensor_in_watt_is_no_temperature() -> None:
    get = {"sensor.power": State("sensor.power", "45", {"unit_of_measurement": "W"})}.get
    assert _celsius(get, "sensor.power") is None


def test_a_celsius_spelling_is_read_as_celsius() -> None:
    get = {
        "sensor.a": State("sensor.a", "21.5", {"unit_of_measurement": "℃"}),
        "sensor.b": State("sensor.b", "21.5", {"unit_of_measurement": "degC"}),
    }.get
    assert _celsius(get, "sensor.a") == 21.5
    assert _celsius(get, "sensor.b") == 21.5


def test_a_fahrenheit_spelling_is_converted() -> None:
    get = {"sensor.a": State("sensor.a", "69.8", {"unit_of_measurement": "F"})}.get
    assert _celsius(get, "sensor.a") == pytest.approx(21.0)


def test_weather_temperature_needs_a_temperature_unit() -> None:
    assert weather_celsius("21", "°C") == 21.0
    assert weather_celsius("21", "C") == 21.0
    assert weather_celsius("69.8", "degF") == pytest.approx(21.0)
    assert weather_celsius("21", None) is None  # a weather entity without a unit: no temperature
    assert weather_celsius("21", "W") is None


@pytest.mark.parametrize("unit", ["ºC", "˚C", "º C", "ºc"])
def test_other_keyboards_degree_signs_are_celsius(unit: str) -> None:
    # º (U+00BA) and ˚ (U+02DA) are degree signs on other keyboards; NFKC alone would read º as a plain o
    assert temperature_unit(unit) == CELSIUS


@pytest.mark.parametrize("unit", ["ºF", "˚F"])
def test_other_keyboards_degree_signs_are_fahrenheit(unit: str) -> None:
    assert temperature_unit(unit) == FAHRENHEIT


def test_a_lone_degree_sign_is_no_sensor_temperature() -> None:
    assert temperature_unit("°") is None
    assert _celsius({"sensor.a": State("sensor.a", "21", {"unit_of_measurement": "°"})}.get, "sensor.a") is None


def test_a_lone_degree_sign_is_celsius_for_the_plant_as_before() -> None:
    assert celsius(State("climate.plant", "21", {"unit_of_measurement": "°"})) == 21.0


@pytest.mark.parametrize(
    ("unit", "step"),
    [("°C", 0.5), ("C", 0.5), ("°", 0.5), ("°F", 1.0), ("F", 1.0), ("K", 0.5)],
)
def test_a_plant_limit_is_sent_and_read_back_in_its_own_unit(unit: str, step: float) -> None:
    attributes = {"unit_of_measurement": unit, "step": step}
    plant = State("climate.plant", "50", attributes)
    native = to_entity(plant, 39.0, up=False)  # lowered to 39 °C
    read = State("climate.plant", str(native), attributes)
    # read back in °C it is 39 °C within one step, and _celsius_of agrees with celsius()
    assert celsius(read) == pytest.approx(39.0, abs=step)
    assert _celsius_of(read, native) == pytest.approx(celsius(read))


def test_a_limit_of_313_kelvin_lowered_to_39_is_sent_in_kelvin() -> None:
    plant = State("climate.plant", "313", {"unit_of_measurement": "K", "step": 0.5})
    native = to_entity(plant, 39.0, up=False)
    assert 300 < native < 320  # not 39, which the plant would take as kelvin
    assert celsius(State("climate.plant", str(native), {"unit_of_measurement": "K"})) == pytest.approx(39.0, abs=0.5)


def test_a_plant_in_watt_gives_no_value() -> None:
    assert celsius(State("climate.plant", "45", {"unit_of_measurement": "W"})) is None
    assert celsius(State("climate.plant", "45")) == 45.0
    assert celsius(State("climate.plant", "69.8", {"unit_of_measurement": "F"})) == pytest.approx(21.0)


@pytest.mark.parametrize("kind", ["supply", "return", "outdoor"])
def test_a_house_temperature_in_a_unit_that_is_no_temperature_is_gone(kind: str) -> None:
    state = State(f"sensor.{kind}", "45", {"unit_of_measurement": "W"})
    assert fault(kind, state) == GONE


def test_an_outdoor_sensor_in_percent_gives_way_to_the_weather() -> None:
    state = State("sensor.outdoor", "45", {"unit_of_measurement": "%"})
    assert fault("outdoor", state, weather=True) is None
    assert fault("outdoor", state) == GONE


def test_a_house_temperature_in_a_temperature_unit_is_no_fault() -> None:
    for unit in ("°C", "C", "°F", "K", None):
        attributes = {} if unit is None else {"unit_of_measurement": unit}
        assert fault("supply", State("sensor.supply", "21", attributes)) is None
