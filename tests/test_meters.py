"""Meter data adapters: per-day sensors, Dansk Fjernvarme's statistic and its motivation tariff."""
from __future__ import annotations

from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.degree_dealer.meters import (
    day_energy_kwh,
    energy_statistic_id,
    is_per_day_sensor,
    plausible_temperature,
    return_tariff,
)
from custom_components.degree_dealer.model import ReturnTariff

# the shapes Dansk Fjernvarme publishes (Energy (latest day) and Motivation tariff)
LATEST_DAY = {"date": "2026-12-08", "outdoor_temp_c": 4.3, "hdd": 12.7, "expected_kwh": 48.0, "unit_of_measurement": "kWh", "state_class": "measurement"}
TARIFF = {
    "options": ["bonus", "neutral", "penalty"],
    "bonus_temp": 0.0,
    "penalty_temp": 39.3,
    "motivation_bonus": False,
    "motivation_bonus_dkk_per_kwh_per_k": 0.006562,
    "motivation_penalty_dkk_per_kwh_per_k": 0.006562,
    "expected_return_temp": 39.3,
    "forward_temp": 58.5,
    "annual_return_temp": 32.2,
    "return_temp_basis": "annual",
    "adjustment_dkk_per_kwh": 0.0,
    "device_class": "enum",
}


def test_plausible_temperature() -> None:
    assert plausible_temperature(33.5) == 33.5
    # utilities publish 0.0 for a missing value
    assert plausible_temperature(0.0) is None
    assert plausible_temperature(5.0) is None
    assert plausible_temperature(100.0) == 100.0
    assert plausible_temperature(120.0) is None
    assert plausible_temperature(None) is None


def test_day_energy_from_a_per_day_sensor() -> None:
    latest_day = State("sensor.energy_latest_day", "60.0", LATEST_DAY)
    assert is_per_day_sensor(latest_day)
    assert day_energy_kwh(latest_day) == {"2026-12-08": 60.0}
    in_mwh = State("sensor.energy_latest_day", "0.06", {**LATEST_DAY, "unit_of_measurement": "MWh"})
    assert day_energy_kwh(in_mwh) == {"2026-12-08": 60.0}
    # 0 kWh is a day without data, not a day without heat
    assert day_energy_kwh(State("sensor.energy_latest_day", "0.0", LATEST_DAY)) == {}
    assert day_energy_kwh(State("sensor.energy_latest_day", "unavailable", LATEST_DAY)) == {}
    unknown_unit = State("sensor.energy_latest_day", "60", {**LATEST_DAY, "unit_of_measurement": "therm"})
    assert day_energy_kwh(unknown_unit) == {}
    # still a per-day sensor, so it is never diffed, even though its value cannot be used
    assert is_per_day_sensor(unknown_unit)


def test_a_meter_reading_is_not_a_per_day_sensor() -> None:
    # Dansk Fjernvarme's Energy (the month so far) and a real heat meter
    month = State("sensor.energy", "439", {"unit_of_measurement": "kWh", "state_class": "total_increasing", "updated": "2026-12-10"})
    assert not is_per_day_sensor(month)
    assert day_energy_kwh(month) == {}
    assert not is_per_day_sensor(State("sensor.energy_latest_day", "60", {"state_class": "measurement"}))
    assert not is_per_day_sensor(State("sensor.energy_latest_day", "60", {"date": "not a date"}))
    assert not is_per_day_sensor(None)


def _tariff(attributes: dict) -> State:
    return State("sensor.motivation_tariff", "neutral", attributes)


def test_return_tariff_from_the_motivation_tariff_sensor() -> None:
    assert return_tariff(_tariff(TARIFF)) == ReturnTariff(32.2, 39.3, 0.006562, forward_temperature=58.5)


def test_a_bonus_counts_only_when_the_utility_gives_one() -> None:
    bonus = {**TARIFF, "motivation_bonus": True, "bonus_temp": 33.0, "motivation_bonus_dkk_per_kwh_per_k": 0.005}
    assert return_tariff(_tariff(bonus)) == ReturnTariff(32.2, 39.3, 0.006562, 33.0, 0.005, 58.5)
    # a bonus that cannot be read would make losing it look free
    assert return_tariff(_tariff({**TARIFF, "motivation_bonus": True})) is None
    assert return_tariff(_tariff({**bonus, "motivation_bonus_dkk_per_kwh_per_k": None})) is None


def test_an_unusable_tariff_is_none() -> None:
    assert return_tariff(None) is None
    # the current return instead of the year's: not what the tariff is settled on
    assert return_tariff(_tariff({**TARIFF, "return_temp_basis": "current"})) is None
    assert return_tariff(_tariff({**TARIFF, "annual_return_temp": 0.0})) is None
    assert return_tariff(_tariff({**TARIFF, "penalty_temp": None})) is None
    assert return_tariff(_tariff({**TARIFF, "forward_temp": None})) is None
    assert return_tariff(_tariff({**TARIFF, "motivation_penalty_dkk_per_kwh_per_k": -1})) is None
    # a rate of 0 (an empty field) would make every setback free
    assert return_tariff(_tariff({**TARIFF, "motivation_penalty_dkk_per_kwh_per_k": 0.0})) is None
    # a supply not above the return would give the most favourable volume factor
    assert return_tariff(_tariff({**TARIFF, "forward_temp": 32.2})) is None
    assert return_tariff(_tariff({**TARIFF, "forward_temp": 37.0})) is None
    bonus = {**TARIFF, "motivation_bonus": True, "motivation_bonus_dkk_per_kwh_per_k": 0.005}
    assert return_tariff(_tariff({**bonus, "bonus_temp": 40.0})) is None


async def test_the_daily_energy_statistic_of_a_dansk_fjernvarme_entity(hass: HomeAssistant) -> None:
    registry = er.async_get(hass)
    utility = MockConfigEntry(domain="kmd_easy_energy", entry_id="01ABCDEF")
    utility.add_to_hass(hass)
    entity = registry.async_get_or_create("sensor", "kmd_easy_energy", "latest_day_energy", config_entry=utility)
    assert energy_statistic_id(hass, entity.entity_id) == "kmd_easy_energy:energy_01abcdef"
    other = MockConfigEntry(domain="other_meter")
    other.add_to_hass(hass)
    meter = registry.async_get_or_create("sensor", "other_meter", "energy", config_entry=other)
    assert energy_statistic_id(hass, meter.entity_id) is None
    assert energy_statistic_id(hass, "sensor.not_registered") is None
    assert energy_statistic_id(hass, None) is None
