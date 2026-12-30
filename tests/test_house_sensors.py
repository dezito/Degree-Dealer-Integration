"""The rules of house_sensors.py: when a chosen house sensor gives no value."""
from __future__ import annotations

from datetime import timedelta

import pytest

from homeassistant.core import State

from custom_components.degree_dealer.house_sensors import GONE, GONE_AFTER, METER_GONE_AFTER, fault, gone_after


def _state(value: str, unit: str | None = "°C") -> State:
    return State("sensor.house", value, {} if unit is None else {"unit_of_measurement": unit})


def test_a_number_gives_a_value() -> None:
    assert fault("supply", _state("45.0")) is None


def test_a_missing_sensor_gives_no_value() -> None:
    assert fault("return", None) == GONE


@pytest.mark.parametrize("value", ["unavailable", "unknown", "abc", ""])
def test_a_state_that_is_no_number_gives_no_value(value: str) -> None:
    assert fault("supply", _state(value)) == GONE


@pytest.mark.parametrize("value", ["nan", "inf", "-inf"])
def test_a_number_that_is_not_finite_gives_no_value(value: str) -> None:
    # coordinator._number reads nan and inf as no value, so the house does not use them either
    assert fault("supply", _state(value)) == GONE
    assert fault("outdoor", _state(value)) == GONE
    assert fault("outdoor", _state(value), weather=True) is None  # the weather entity takes over, as for no number


def test_a_temperature_in_a_unit_that_is_no_temperature_is_gone() -> None:
    # a number in W or % is no temperature (never read as °C, coordinator._celsius)
    assert fault("supply", _state("45", unit="W")) == GONE
    assert fault("return", _state("45", unit="%")) == GONE


def test_a_temperature_in_another_temperature_unit_is_no_fault() -> None:
    assert fault("supply", _state("69.8", unit="°F")) is None
    assert fault("return", _state("294.15", unit="K")) is None


@pytest.mark.parametrize("state", [None, _state("unavailable"), _state("unknown"), _state("abc")])
def test_a_working_weather_entity_replaces_an_outdoor_sensor_without_a_number(state: State | None) -> None:
    assert fault("outdoor", state, weather=True) is None
    assert fault("outdoor", state, weather=False) == GONE


def test_a_weather_entity_replaces_no_other_sensor() -> None:
    assert fault("supply", None, weather=True) == GONE
    assert fault("return", _state("unknown"), weather=True) == GONE


def test_the_meter_needs_a_unit_the_house_can_read() -> None:
    assert fault("meter", _state("1234.5", unit="kWh")) is None
    assert fault("meter", _state("12", unit="°C")) == GONE


def test_a_fuel_meter_needs_its_heat_per_unit() -> None:
    assert fault("meter", _state("12", unit="m³"), per_unit=None) == GONE
    assert fault("meter", _state("12", unit="m³"), per_unit=10.0) is None


def test_thresholds() -> None:
    assert gone_after("supply") == GONE_AFTER == timedelta(hours=2)
    assert gone_after("outdoor") == timedelta(hours=2)
    assert gone_after("meter") == METER_GONE_AFTER == timedelta(hours=36)


@pytest.mark.parametrize("value", ["nan", "inf", "-inf", "abc"])
def test_the_house_reads_no_number_for_nan_inf_and_text(value: str) -> None:
    from custom_components.degree_dealer.coordinator import _number

    assert _number(lambda _entity: State("sensor.x", value), "sensor.x") is None


def test_the_house_reads_a_number() -> None:
    from custom_components.degree_dealer.coordinator import _number

    assert _number(lambda _entity: State("sensor.x", "45.5"), "sensor.x") == 45.5


# the stored meter wait: a damaged form is dropped, never an error (the integration must start and keep running)
GOOD = ["sensor.heat_total", 3600.0]


@pytest.mark.parametrize(
    ("stored", "kept"),
    [
        ({"meter": GOOD}, {"meter": GOOD}),
        (None, {}),  # no key (older data)
        ("text", {}),
        (["meter", GOOD], {}),  # a list instead of a dictionary
        ({"meter": "sensor.heat_total"}, {}),
        ({"meter": ["sensor.heat_total"]}, {}),  # one value only
        ({"meter": ["sensor.heat_total", 1, 2]}, {}),  # three values
        ({"meter": ["sensor.heat_total", None]}, {}),
        ({"meter": ["sensor.heat_total", "3600"]}, {}),  # a text is no number
        ({"meter": ["sensor.heat_total", True]}, {}),  # a bool is no time
        ({"meter": ["sensor.heat_total", -5]}, {}),
        ({"meter": ["sensor.heat_total", float("nan")]}, {}),
        ({"meter": ["sensor.heat_total", float("inf")]}, {}),
        ({"meter": ["", 3600]}, {}),  # no entity
        ({"meter": [None, 3600]}, {}),
        ({"meter": [7, 3600]}, {}),
        ({"supply": ["sensor.ecl_supply", "2026-12-29T10:00:00+00:00"]}, {}),  # the round 2 form, no longer used
    ],
)
def test_a_stored_meter_wait_that_does_not_fit_is_dropped(stored: object, kept: dict) -> None:
    from custom_components.degree_dealer.learning import HouseLearner

    data = HouseLearner().to_dict()
    if stored is None:
        data.pop("house_sensor_gone", None)
    else:
        data["house_sensor_gone"] = stored
    assert HouseLearner.from_dict(data).house_sensor_gone == kept
