"""Setting up the entry and the sensors it publishes."""
from __future__ import annotations

import asyncio
from datetime import date, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry

from custom_components.degree_dealer.coordinator import DegreeDealerCoordinator
from custom_components.degree_dealer.learning import HouseLearner

from .conftest import set_climate, set_plant


def _state(hass: HomeAssistant, entity_id: str):
    state = hass.states.get(entity_id)
    assert state is not None, entity_id
    return state


def _supply_mode(hass: HomeAssistant, entry) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, "control_mode": "supply"})


async def test_sensors_from_the_rooms(hass: HomeAssistant, entry) -> None:
    _supply_mode(hass, entry)
    set_plant(hass, supply=45, ret=33, outdoor=5)
    set_climate(hass, "climate.living_trv", 20.4, 21.0, "heating")
    hass.states.async_set("sensor.living_temperature", "20.0")
    hass.states.async_set("sensor.living_heating_power", "20", {"unit_of_measurement": "%"})
    hass.states.async_set("sensor.living_humidity", "48")
    hass.states.async_set("binary_sensor.living_window", "off")
    hass.states.async_set("binary_sensor.living_motion", "on")
    # the bathroom is fully open but excluded
    set_climate(hass, "climate.bath_trv", 22.0, 24.0, "heating")

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED

    indoor = _state(hass, "sensor.degree_dealer_indoor_temperature")
    # room sensor (20.0) instead of the thermostat (20.4), mean with the bathroom
    assert float(indoor.state) == 21.0
    living = indoor.attributes["rooms"][0]
    assert living["name"] == "Living room"
    assert living["occupied"] is True
    assert living["humidity"] == 48
    # the mean setpoint of the rooms with thermostats (21.0 and 24.0; the room sensor alone has none)
    assert float(_state(hass, "sensor.degree_dealer_mean_setpoint").state) == 22.5

    advice = _state(hass, "sensor.degree_dealer_recommended_supply_temperature")
    assert float(advice.state) == 43.0
    assert advice.attributes["action"] == "lower"
    assert advice.attributes["key_room"] == "Living room"
    assert hass.states.get("sensor.degree_dealer_recommended_return_limit") is None
    # no recorder in this test: it learns from now on
    assert _state(hass, "sensor.degree_dealer_days_learnt").attributes["history_status"] == "no_recorder"

    assert float(_state(hass, "sensor.degree_dealer_cooling_supply_return").state) == 12.0
    assert float(_state(hass, "sensor.degree_dealer_return_above_target").state) == -2.0
    # nothing learnt yet: the setback is unknown and says why
    setback = _state(hass, "sensor.degree_dealer_night_setback")
    assert setback.state == "unknown"
    assert "heat_loss_coefficient" in setback.attributes["missing"]


async def test_return_limit_advice_for_direct_district_heating(hass: HomeAssistant, entry) -> None:
    """The default control mode: only the return can be limited."""
    hass.config_entries.async_update_entry(entry, options={**entry.options, "return_limit_entity_id": "number.ecl_return_limit"})
    set_plant(hass, supply=70, ret=38, outdoor=5)
    hass.states.async_set("number.ecl_return_limit", "40")
    set_climate(hass, "climate.living_trv", 21.0, 21.0, "idle")
    hass.states.async_set("sensor.living_heating_power", "40", {"unit_of_measurement": "%"})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.degree_dealer_recommended_supply_temperature") is None
    advice = _state(hass, "sensor.degree_dealer_recommended_return_limit")
    # the limit (40) is above the target (35): lower it so the water gives off more heat
    assert float(advice.state) == 39.0
    assert (advice.attributes["action"], advice.attributes["reason"], advice.attributes["current"]) == ("lower", "above_target", 40.0)


# Dansk Fjernvarme's Motivation tariff sensor, as a utility without a bonus has it
TARIFF = {
    "bonus_temp": 0.0,
    "penalty_temp": 39.3,
    "motivation_bonus": False,
    "motivation_bonus_dkk_per_kwh_per_k": 0.006562,
    "motivation_penalty_dkk_per_kwh_per_k": 0.006562,
    "expected_return_temp": 39.3,
    "annual_return_temp": 32.2,
    "forward_temp": 58.5,
    "return_temp_basis": "annual",
}


def _tariff(hass: HomeAssistant, entry, attributes: dict | None = None) -> None:
    """Control mode none with the expected return and the motivation tariff."""
    hass.config_entries.async_update_entry(
        entry,
        options={
            **entry.options,
            "control_mode": "none",
            "expected_return_entity_id": "sensor.expected_return",
            "return_tariff_entity_id": "sensor.motivation_tariff",
        },
    )
    hass.states.async_set("sensor.expected_return", "39.0", {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.motivation_tariff", "neutral", attributes or TARIFF)


def _fresh_days(coordinator, *values: float) -> None:
    """Heat used on the last days (the tariff is only trusted while this data is fresh)."""
    today = dt_util.now().date()
    coordinator.learner.meter_days = {
        (today - timedelta(days=len(values) - index)).isoformat(): value for index, value in enumerate(values)
    }


async def test_heat_demand_and_the_years_return_without_control(hass: HomeAssistant, entry) -> None:
    _tariff(hass, entry)
    set_plant(hass, ret=30)
    set_climate(hass, "climate.living_trv", 21.0, 21.0, "idle")
    hass.states.async_set("sensor.living_heating_power", "40", {"unit_of_measurement": "%"})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    _fresh_days(entry.runtime_data, 54.0, 60.0)
    await entry.runtime_data.async_refresh()
    # no advice in control mode none, but the heat demand is still known
    assert float(_state(hass, "sensor.degree_dealer_heat_demand").state) == 40.0
    excess = _state(hass, "sensor.degree_dealer_return_above_target")
    # the year's return (what the tariff is settled on) against the penalty temperature, not the return now
    assert float(excess.state) == -7.1
    assert (excess.attributes["basis"], excess.attributes["annual_return"], excess.attributes["penalty_temperature"]) == (
        "annual",
        32.2,
        39.3,
    )
    data = entry.runtime_data.data
    assert data.tariff is not None
    # the tariff is kept for when it is missing
    assert entry.runtime_data.learner.last_tariff == {
        "annual_return": 32.2,
        "penalty_temperature": 39.3,
        "penalty_rate": 0.006562,
        "bonus_temperature": None,
        "bonus_rate": 0.0,
        "forward_temperature": 58.5,
    }


async def test_a_tariff_behind_old_data_is_not_trusted(hass: HomeAssistant, entry) -> None:
    """Dansk Fjernvarme rewrites its sensors from its cache also when its sync fails."""
    _tariff(hass, entry)
    set_plant(hass, ret=30)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    today = dt_util.now().date()
    # three days old is still current
    coordinator.learner.meter_days = {(today - timedelta(days=3)).isoformat(): 60.0}
    await coordinator.async_refresh()
    assert coordinator.data.tariff is not None
    coordinator.learner.meter_days = {(today - timedelta(days=4)).isoformat(): 60.0}
    await coordinator.async_refresh()
    assert coordinator.data.tariff is None
    assert coordinator.data.return_excess_basis == "measured"


async def test_a_tariff_behind_old_data_is_still_remembered(hass: HomeAssistant, entry, freezer) -> None:
    # by day: in the night window no comfort temperature is learnt, so no setback is planned
    freezer.move_to("2026-01-10 12:00:00-08:00")
    # data never fresh and no fixed tariff: the rates are still kept, so the whole rise is charged
    # at them instead of the setback looking free or being blocked
    _tariff(hass, entry)
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "manual_heat_loss_coefficient": 150.0, "min_saving": 0.0}
    )
    set_plant(hass, ret=30, outdoor=0)
    set_climate(hass, "climate.living_trv", 21.0, 21.0, "idle")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    coordinator.learner.room(entry.options["rooms"][0]["area_id"]).time_constant = 40.0
    await coordinator.async_refresh()
    assert coordinator.data.tariff is None
    assert coordinator.learner.last_tariff is not None
    assert coordinator.learner.last_tariff["penalty_rate"] == 0.006562
    assert "return_tariff" not in coordinator.data.setback_missing
    assert coordinator.data.setback_options and all(option.penalty_cost > 0 for option in coordinator.data.setback_options)
    # a last tariff stored by another version does not break the update; with nothing left the
    # tariff is missing
    coordinator.hass.states.async_remove("sensor.motivation_tariff")
    coordinator.learner.last_tariff = {"rate": 1.0}
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert coordinator.learner.last_tariff is None
    assert "return_tariff" in coordinator.data.setback_missing


async def test_a_chosen_tariff_that_cannot_be_used_blocks_a_free_setback(hass: HomeAssistant, entry) -> None:
    # no fixed tariff and no rate read before: the setback cost is unknown, so none is advised
    _tariff(hass, entry, {**TARIFF, "return_temp_basis": "current"})
    hass.config_entries.async_update_entry(entry, options={**entry.options, "manual_heat_loss_coefficient": 150.0})
    set_plant(hass, ret=30, outdoor=0)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    assert "return_tariff" in coordinator.data.setback_missing


async def test_a_stale_tariff_never_makes_a_setback_cheaper(hass: HomeAssistant, entry, freezer) -> None:
    # by day: in the night window no comfort temperature is learnt, so no setback is planned
    freezer.move_to("2026-01-10 12:00:00-08:00")
    # the year's return right at the penalty temperature: every K of rise costs
    _tariff(hass, entry, {**TARIFF, "annual_return_temp": 39.3, "motivation_penalty_dkk_per_kwh_per_k": 0.5})
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "manual_heat_loss_coefficient": 150.0, "min_saving": 0.0}
    )
    set_plant(hass, ret=30, outdoor=0)
    set_climate(hass, "climate.living_trv", 21.0, 21.0, "idle")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    coordinator.learner.room(entry.options["rooms"][0]["area_id"]).time_constant = 40.0
    _fresh_days(coordinator, 54.0, 60.0)
    await coordinator.async_refresh()
    fresh = {option.depth: option.penalty_cost for option in coordinator.data.setback_options}
    assert fresh and all(cost > 0 for cost in fresh.values())
    # the utility's sync fails: its newest day is four days old, the last tariff is charged on the whole rise
    today = dt_util.now().date()
    coordinator.learner.meter_days = {(today - timedelta(days=offset)).isoformat(): 60.0 for offset in (5, 4)}
    await coordinator.async_refresh()
    assert coordinator.data.tariff is None
    stale = {option.depth: option.penalty_cost for option in coordinator.data.setback_options}
    assert stale.keys() == fresh.keys()
    assert all(stale[depth] >= fresh[depth] for depth in fresh)
    # 0.5 kr per K per kWh * 1000 = 500 kr per K per MWh, more than the fixed 0 kr
    assert "return_tariff" not in coordinator.data.setback_missing


async def test_the_years_heat_counts_only_this_year(hass: HomeAssistant, entry, freezer) -> None:
    freezer.move_to("2026-03-15 12:00:00+01:00")
    _tariff(hass, entry)
    set_plant(hass, ret=30)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    coordinator.learner.meter_days = {"2025-12-31": 70.0, "2026-01-01": 60.0, "2026-03-14": 55.0, "2026-03-20": 50.0}
    await coordinator.async_refresh()
    # last year's 31 December and a future day are not part of it
    assert coordinator.data.year_kwh == 115.0
    assert _state(hass, "sensor.degree_dealer_return_above_target").attributes["year_kwh"] == 115
    # a future day does not keep the tariff fresh
    coordinator.learner.meter_days = {"2026-03-01": 60.0, "2026-04-01": 60.0}
    await coordinator.async_refresh()
    assert coordinator.data.tariff is None


async def test_the_statistic_is_read_from_the_start_of_the_year(hass: HomeAssistant, entry, monkeypatch, freezer) -> None:
    freezer.move_to("2026-03-15 12:00:00+01:00")
    utility = MockConfigEntry(domain="kmd_easy_energy", entry_id="01ABCDEF")
    utility.add_to_hass(hass)
    energy = er.async_get(hass).async_get_or_create("sensor", "kmd_easy_energy", "latest_day_energy", config_entry=utility)
    hass.config_entries.async_update_entry(entry, options={**entry.options, "heat_energy_entity_id": energy.entity_id})
    hass.config.components.add("recorder")
    starts = []

    async def read(hass: HomeAssistant, statistic_id: str, start):  # type: ignore[no-untyped-def]
        starts.append((statistic_id, start))
        return {"2026-03-14": 55.0}

    monkeypatch.setattr("custom_components.degree_dealer.history.async_energy_days", read)
    set_plant(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert starts == [("kmd_easy_energy:energy_01abcdef", dt_util.start_of_local_day(dt_util.parse_datetime("2026-01-01 12:00:00+01:00")))]
    assert entry.runtime_data.statistic_available is True
    assert entry.runtime_data.learner.meter_days == {"2026-03-14": 55.0}


async def test_an_unusable_tariff_falls_back_to_the_measured_return(hass: HomeAssistant, entry) -> None:
    # the current return instead of the year's: not what the tariff is settled on
    _tariff(hass, entry, {**TARIFF, "return_temp_basis": "current"})
    set_plant(hass, ret=30)
    set_climate(hass, "climate.living_trv", 21.0, 21.0, "idle")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    excess = _state(hass, "sensor.degree_dealer_return_above_target")
    # the measured return against the expected return; no tariff, so a setback is charged in full
    assert float(excess.state) == -9.0
    assert excess.attributes["basis"] == "measured"
    assert entry.runtime_data.data.tariff is None


# Dansk Fjernvarme's Energy (latest day)
LATEST_DAY = {"date": "2026-12-08", "unit_of_measurement": "kWh", "state_class": "measurement"}


async def test_a_per_day_sensor_is_learnt_without_a_meter_reading(hass: HomeAssistant, entry) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, "heat_energy_entity_id": "sensor.energy_latest_day"})
    hass.states.async_set("sensor.energy_latest_day", "60.0", LATEST_DAY)
    set_plant(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    assert coordinator.learner.meter_days == {"2026-12-08": 60.0}
    # the state is a day's amount, not a meter reading: it must not be diffed with the meter lag
    assert coordinator.snapshot(hass.states.get, dt_util.now()).meter_kwh is None
    assert coordinator.learner.meter_per_day == "sensor.energy_latest_day"
    # a recorded state without the date: the sensor is still remembered as per-day
    hass.states.async_set("sensor.energy_latest_day", "61", {"unit_of_measurement": "kWh"})
    assert coordinator.snapshot(hass.states.get, dt_util.now()).meter_kwh is None


async def test_a_per_day_sensor_with_an_unknown_unit_is_never_diffed(hass: HomeAssistant, entry) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, "heat_energy_entity_id": "sensor.energy_latest_day"})
    hass.states.async_set("sensor.energy_latest_day", "60", {**LATEST_DAY, "unit_of_measurement": "therm"})
    set_plant(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    assert coordinator.learner.meter_days == {}
    assert coordinator.learner.meter_per_day == "sensor.energy_latest_day"
    assert coordinator.snapshot(hass.states.get, dt_util.now()).meter_kwh is None


async def test_any_dansk_fjernvarme_energy_sensor_is_read_from_its_statistic(hass: HomeAssistant, entry) -> None:
    # Energy (the month so far) looks like a meter reading but resets every month: never diff it
    utility = MockConfigEntry(domain="kmd_easy_energy", entry_id="01ABCDEF")
    utility.add_to_hass(hass)
    energy = er.async_get(hass).async_get_or_create("sensor", "kmd_easy_energy", "energy", config_entry=utility)
    hass.config_entries.async_update_entry(entry, options={**entry.options, "heat_energy_entity_id": energy.entity_id})
    hass.states.async_set(energy.entity_id, "439", {"unit_of_measurement": "kWh", "state_class": "total_increasing"})
    set_plant(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    assert coordinator.energy_statistic == "kmd_easy_energy:energy_01abcdef"
    assert coordinator.learner.meter_per_day == energy.entity_id
    assert coordinator.snapshot(hass.states.get, dt_util.now()).meter_kwh is None
    # no recorder in this test: the statistic cannot be read
    assert coordinator.statistic_available is False


async def test_a_failing_recorder_does_not_break_the_advice(hass: HomeAssistant, entry, monkeypatch) -> None:
    utility = MockConfigEntry(domain="kmd_easy_energy", entry_id="01ABCDEF")
    utility.add_to_hass(hass)
    energy = er.async_get(hass).async_get_or_create("sensor", "kmd_easy_energy", "latest_day_energy", config_entry=utility)
    hass.config_entries.async_update_entry(entry, options={**entry.options, "heat_energy_entity_id": energy.entity_id})
    hass.config.components.add("recorder")

    async def broken(*args: object) -> None:
        raise RuntimeError("database is locked")

    monkeypatch.setattr("custom_components.degree_dealer.history.async_energy_days", broken)
    set_plant(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.last_update_success is True
    assert entry.runtime_data.statistic_available is False


async def test_another_meter_drops_the_days_of_the_old_one(hass: HomeAssistant, entry) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, "heat_energy_entity_id": "sensor.heat_meter"})
    hass.states.async_set("sensor.heat_meter", "2873", {"unit_of_measurement": "MWh", "state_class": "total_increasing"})
    set_plant(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    coordinator.learner.meter_per_day = "sensor.energy_latest_day"
    coordinator.learner.meter_days = {"2026-12-09": 60.0}
    assert coordinator.meter_is_per_day() is False
    assert (coordinator.learner.meter_per_day, coordinator.learner.meter_days) == (None, {})


async def test_removing_the_meter_drops_its_days(hass: HomeAssistant, entry) -> None:
    set_plant(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    coordinator.learner.meter_per_day = "sensor.energy_latest_day"
    coordinator.learner.meter_days = {"2026-12-09": 60.0}
    assert coordinator.meter_is_per_day() is False
    assert (coordinator.learner.meter_per_day, coordinator.learner.meter_days) == (None, {})


async def test_a_missing_expected_return_is_not_the_target(hass: HomeAssistant, entry) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, "expected_return_entity_id": "sensor.expected_return"})
    hass.states.async_set("sensor.expected_return", "0.0")
    set_plant(hass, ret=30)
    set_climate(hass, "climate.living_trv", 21.0, 21.0, "idle")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.data.return_target_source == "configured"


async def test_a_meter_reading_is_still_diffed(hass: HomeAssistant, entry) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, "heat_energy_entity_id": "sensor.heat_meter"})
    hass.states.async_set("sensor.heat_meter", "2873", {"unit_of_measurement": "MWh", "state_class": "total_increasing"})
    set_plant(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    assert coordinator.learner.meter_per_day is None
    assert coordinator.snapshot(hass.states.get, dt_util.now()).meter_kwh == 2873000.0


async def test_learn_from_history_button(hass: HomeAssistant, entry) -> None:
    set_plant(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    await hass.services.async_call("button", "press", {"entity_id": "button.degree_dealer_learn_from_history"}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.runtime_data.learner.history["status"] == "no_recorder"
    assert entry.runtime_data.history_running is False


async def test_learn_from_history_keeps_the_last_tariff(hass: HomeAssistant, entry) -> None:
    # also when there is no recorder: losing it would charge the fallback at the fixed rate only
    _tariff(hass, entry)
    set_plant(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    hass.states.async_remove("sensor.motivation_tariff")
    last = {"annual_return": 32.2, "penalty_temperature": 39.3, "penalty_rate": 0.5}
    entry.runtime_data.learner.last_tariff = last
    await hass.services.async_call("button", "press", {"entity_id": "button.degree_dealer_learn_from_history"}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.runtime_data.learner.history["status"] == "no_recorder"
    assert entry.runtime_data.learner.last_tariff == last


async def test_open_window_keeps_the_room_out_of_the_supply_advice(hass: HomeAssistant, entry, freezer) -> None:
    _supply_mode(hass, entry)
    set_plant(hass)
    set_climate(hass, "climate.living_trv", 19.0, 21.0, "heating")
    set_climate(hass, "climate.bath_trv", 22.0, 24.0, "heating")
    hass.states.async_set("sensor.living_heating_power", "100", {"unit_of_measurement": "%"})
    hass.states.async_set("binary_sensor.living_window", "on")
    freezer.tick(timedelta(minutes=5))  # open long enough to count (tests/test_openings.py)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    advice = _state(hass, "sensor.degree_dealer_recommended_supply_temperature")
    # every room is excluded (bathroom by choice, living room by the open window)
    assert advice.state == "unknown"
    rooms = _state(hass, "sensor.degree_dealer_indoor_temperature").attributes["rooms"]
    assert rooms[0]["window_open"] is True


async def test_manual_heat_loss_gives_a_setback_plan(hass: HomeAssistant, entry, monkeypatch, freezer) -> None:
    # daytime: during the night no plan is fixed any more and the sensor is unknown
    freezer.move_to(dt_util.now().replace(hour=12, minute=0, second=0, microsecond=0))
    # a learnt heat-up rate: with a guessed one the setback is held to 1 K
    from custom_components.degree_dealer.nights import HeatUp

    monkeypatch.setattr(
        "custom_components.degree_dealer.coordinator.coordinator.learnt_heat_up", lambda nights, now: HeatUp(1.0, None, None, 3)
    )
    coordinator_options = {**entry.options, "manual_heat_loss_coefficient": 200.0}
    hass.config_entries.async_update_entry(entry, options=coordinator_options)
    set_plant(hass, outdoor=0)
    set_climate(hass, "climate.living_trv", 21.0, 21.0, "idle")
    set_climate(hass, "climate.bath_trv", 21.0, 21.0, "idle")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    for room in coordinator.learner.rooms.values():
        room.time_constant = 30.0
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    setback = _state(hass, "sensor.degree_dealer_night_setback")
    assert float(setback.state) > 0
    assert setback.attributes["worth_it"] is True
    assert setback.attributes["best_saving_kwh"] > 0
    assert _state(hass, "sensor.degree_dealer_heat_loss_coefficient").attributes["source"] == "manual"


async def test_unload_saves_what_was_learnt(hass: HomeAssistant, entry, hass_storage) -> None:
    set_plant(hass)
    set_climate(hass, "climate.living_trv", 21.0, 21.0, "idle")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(entry.entry_id)
    stored = hass_storage[f"degree_dealer.{entry.entry_id}"]["data"]
    assert stored["day"] is not None


@pytest.mark.parametrize(
    ("history", "replays"),
    [
        (None, True),
        ({"status": "running", "started_at": "2026-12-20T10:00:00+01:00"}, True),
        ({"status": "failed", "learnt_at": "2026-12-20T10:00:00+01:00"}, True),
        ({"status": "no_recorder", "learnt_at": "2026-12-20T10:00:00+01:00"}, True),
        ({"status": "done", "learnt_at": "2026-12-20T10:00:00+01:00"}, False),
        ({"unexpected": "shape"}, True),
        ("not a dict", True),
    ],
)
async def test_an_unfinished_replay_is_started_again_at_the_next_start(
    hass: HomeAssistant, entry, hass_storage, history, replays: bool
) -> None:
    """The status is stored while the replay runs: one that never finished (restart, reload, no recorder yet) must not stay so for ever."""
    stored = HouseLearner().to_dict()
    stored["history"] = history
    hass_storage[f"degree_dealer.{entry.entry_id}"] = {"version": 1, "minor_version": 1, "key": f"degree_dealer.{entry.entry_id}", "data": stored}
    set_plant(hass)

    with patch.object(DegreeDealerCoordinator, "async_learn_from_history", new=AsyncMock()) as replay:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)

    assert replay.await_count == (1 if replays else 0)


async def test_a_replay_cut_short_by_a_restart_finishes_at_the_next_start(hass: HomeAssistant, entry, hass_storage) -> None:
    stored = HouseLearner().to_dict()
    stored["history"] = {"status": "running", "started_at": "2026-12-20T10:00:00+01:00"}
    hass_storage[f"degree_dealer.{entry.entry_id}"] = {"version": 1, "minor_version": 1, "key": f"degree_dealer.{entry.entry_id}", "data": stored}
    set_plant(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    # the replay ran again (there is no recorder in this test, so that is its result) and nothing is left "running"
    assert entry.runtime_data.learner.history["status"] == "no_recorder"
    assert entry.runtime_data.history_running is False


def _stored(hass_storage, entry, history, days: int = 0) -> None:
    stored = HouseLearner().to_dict()
    stored["history"] = history
    dates = [(date(2026, 10, 1) + timedelta(days=day)).isoformat() for day in range(days)]
    stored["days"] = [{"date": day, "meter_kwh": None, "samples": 288} for day in dates]
    stored["meter_days"] = {day: 40.0 for day in dates}
    hass_storage[f"degree_dealer.{entry.entry_id}"] = {"version": 1, "minor_version": 1, "key": f"degree_dealer.{entry.entry_id}", "data": stored}


@pytest.mark.parametrize(("days", "replays"), [(6, True), (7, False), (40, False)])
async def test_an_unfinished_replay_does_not_start_again_over_a_week_of_live_learning(
    hass: HomeAssistant, entry, hass_storage, days: int, replays: bool
) -> None:
    """The replay replaces what was learnt with what the recorder still has: by itself only while little was learnt live."""
    _stored(hass_storage, entry, {"status": "running", "started_at": "2026-12-20T10:00:00+01:00"}, days)
    set_plant(hass)

    with patch.object(DegreeDealerCoordinator, "async_learn_from_history", new=AsyncMock()) as replay:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)

    assert replay.await_count == (1 if replays else 0)


async def test_without_a_recorder_what_was_learnt_live_is_kept(hass: HomeAssistant, entry, hass_storage) -> None:
    """The replay of a start without a recorder returns an empty learner: it must not replace the one that has learnt."""
    _stored(hass_storage, entry, {"status": "failed", "learnt_at": "2026-12-20T10:00:00+01:00"}, days=3)
    set_plant(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    learner = entry.runtime_data.learner
    assert learner.history["status"] == "no_recorder"
    assert [day["date"] for day in learner.days] == ["2026-10-01", "2026-10-02", "2026-10-03"]
    assert learner.meter_days == {"2026-10-01": 40.0, "2026-10-02": 40.0, "2026-10-03": 40.0}


async def test_a_damaged_status_is_not_replayed_over_a_week_of_live_learning(hass: HomeAssistant, entry, hass_storage) -> None:
    """A status that is no dictionary reads as none: it must not bypass the days that were learnt."""
    _stored(hass_storage, entry, "not a dict", days=7)
    set_plant(hass)
    with patch.object(DegreeDealerCoordinator, "async_learn_from_history", new=AsyncMock()) as replay:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert replay.await_count == 0


async def test_a_replay_that_was_cut_short_and_is_not_started_again_does_not_stay_running(hass: HomeAssistant, entry, hass_storage) -> None:
    _stored(hass_storage, entry, {"status": "running", "started_at": "2026-12-20T10:00:00+01:00"}, days=7)
    set_plant(hass)
    with patch.object(DegreeDealerCoordinator, "async_learn_from_history", new=AsyncMock()) as replay:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert replay.await_count == 0
    assert entry.runtime_data.learner.history["status"] == "failed"
    assert entry.runtime_data.data.history["status"] == "failed"  # settled before the first refresh
    assert len(entry.runtime_data.learner.days) == 7


async def test_a_replay_cut_short_by_an_unload_is_started_again_when_little_was_learnt(hass: HomeAssistant, entry, hass_storage, monkeypatch) -> None:
    """The replay is cancelled with the entry: nothing stays marked as running in the coordinator, and the next start replays."""
    started = asyncio.Event()

    async def blocked(hass: HomeAssistant, coordinator) -> HouseLearner:  # type: ignore[no-untyped-def]
        started.set()
        await asyncio.Event().wait()
        raise AssertionError("never finishes")

    monkeypatch.setattr("custom_components.degree_dealer.history.async_learn_from_history", blocked)
    set_plant(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await asyncio.wait_for(started.wait(), 5)
    coordinator = entry.runtime_data
    assert coordinator.history_running is True
    assert coordinator.learner.history["status"] == "running"

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert coordinator.history_running is False
    assert hass_storage[f"degree_dealer.{entry.entry_id}"]["data"]["history"]["status"] == "running"

    with patch.object(DegreeDealerCoordinator, "async_learn_from_history", new=AsyncMock()) as replay:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert replay.await_count == 1


def test_the_learning_is_saved_well_before_the_next_update() -> None:
    """The store postpones a pending write at every new request: a delay as long as the update interval would never write."""
    from custom_components.degree_dealer.const import SAVE_DELAY, UPDATE_INTERVAL

    assert SAVE_DELAY <= UPDATE_INTERVAL.total_seconds() / 2
