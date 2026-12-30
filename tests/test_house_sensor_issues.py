"""The repairs for a chosen house sensor that gives no value: the wait, the refresh wiring, restarts, downtime, damaged data,
unload, removal."""
from __future__ import annotations

import dataclasses
from datetime import timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from custom_components.degree_dealer import history as history_module
from custom_components.degree_dealer.const import (
    CONF_HEAT_ENERGY,
    CONF_HEAT_PER_UNIT,
    CONF_HEAT_SOURCE,
    CONF_SUPPLY,
    CONF_WEATHER,
    DOMAIN,
    SOURCE_GAS,
)
from custom_components.degree_dealer.learning import HouseLearner

from .conftest import OUTDOOR, RETURN, SUPPLY, set_climate, set_plant

METER = "sensor.heat_total"
OTHER_SUPPLY = "sensor.ecl_supply_new"


async def _setup(hass: HomeAssistant, entry: Any, before_setup: Any = None, **options: Any) -> Any:
    set_plant(hass)
    set_climate(hass, "climate.living_trv", 18.0, 21.0, "heating")
    set_climate(hass, "climate.bath_trv", 23.0, 23.0)
    hass.states.async_set("sensor.living_temperature", "18.0", {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.living_humidity", "70", {"unit_of_measurement": "%"})
    hass.states.async_set("sensor.living_heating_power", "100", {"unit_of_measurement": "%"})
    if before_setup is not None:
        before_setup()
    if options:
        hass.config_entries.async_update_entry(entry, options={**entry.options, **options})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry.runtime_data


async def _later(hass: HomeAssistant, freezer: Any, **delta: float) -> None:
    """Move the clock on and run a real update (the coordinator's async_refresh → _async_update_all)."""
    freezer.tick(timedelta(**delta))
    await _coordinator(hass).async_refresh()
    await hass.async_block_till_done()


async def _running(hass: HomeAssistant, freezer: Any, **delta: float) -> None:
    """Like _later, but the time passes in steps of 5 minutes, each with an update: a meter's fault time counts at most
    two update intervals per update (the coordinator's cap), so a long wait is one update per step, as in a real run."""
    left = timedelta(**delta)
    while left > timedelta(0):
        part = min(timedelta(minutes=5), left)
        await _later(hass, freezer, seconds=part.total_seconds())
        left -= part


async def _restart(hass: HomeAssistant, entry: Any) -> None:
    """A real reload: unload, then setup again (what a restart of Home Assistant does to the coordinator)."""
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()


def _coordinator(hass: HomeAssistant) -> Any:
    return next(iter(hass.config_entries.async_entries(DOMAIN))).runtime_data


def _issue(hass: HomeAssistant, entry: Any, kind: str) -> Any:
    return ir.async_get(hass).async_get_issue(DOMAIN, f"house_sensor_{kind}_{entry.entry_id}")


def _temperature(hass: HomeAssistant, entity_id: str, value: str = "30.0", unit: str = "°C") -> None:
    hass.states.async_set(entity_id, value, {"unit_of_measurement": unit, "device_class": "temperature"})


async def test_a_missing_supply_sensor_is_a_repair_after_two_hours(hass: HomeAssistant, entry: Any, freezer: Any) -> None:
    await _setup(hass, entry)
    assert _issue(hass, entry, "supply") is None
    hass.states.async_remove(SUPPLY)
    await _later(hass, freezer, minutes=1)  # the wait starts at the first update that sees the fault
    await _later(hass, freezer, hours=1, minutes=58)
    assert _issue(hass, entry, "supply") is None  # not raised too early
    await _later(hass, freezer, minutes=2)
    issue = _issue(hass, entry, "supply")
    assert issue is not None
    assert issue.translation_key == "house_sensor_supply"
    assert issue.translation_placeholders == {"entity": SUPPLY}
    assert _issue(hass, entry, "return") is None  # the other sensors are fine


async def test_a_short_outage_or_a_restart_gives_no_repair(hass: HomeAssistant, entry: Any, freezer: Any) -> None:
    await _setup(hass, entry)
    hass.states.async_set(SUPPLY, "unavailable")
    await _later(hass, freezer, minutes=1)  # the wait starts
    await _later(hass, freezer, minutes=59)  # 59 minutes into it
    await _restart(hass, entry)  # the restart starts the temperature's wait again
    await _later(hass, freezer, hours=1, minutes=59)  # 1 h 59 min since the restart's first update
    assert _issue(hass, entry, "supply") is None
    await _later(hass, freezer, minutes=2)
    assert _issue(hass, entry, "supply") is not None


async def test_a_short_outage_that_ends_gives_no_repair(hass: HomeAssistant, entry: Any, freezer: Any) -> None:
    await _setup(hass, entry)
    hass.states.async_set(SUPPLY, "unavailable")
    await _later(hass, freezer, minutes=1)
    await _later(hass, freezer, minutes=89)
    _temperature(hass, SUPPLY, "45.0")  # back: the wait is over
    await _later(hass, freezer, minutes=10)
    hass.states.async_set(SUPPLY, "unavailable")
    await _later(hass, freezer, hours=1)  # a new outage: its wait starts now
    assert _issue(hass, entry, "supply") is None
    await _later(hass, freezer, hours=2, minutes=1)
    assert _issue(hass, entry, "supply") is not None


async def test_a_repair_goes_away_when_the_sensor_is_back(hass: HomeAssistant, entry: Any, freezer: Any) -> None:
    await _setup(hass, entry)
    hass.states.async_remove(SUPPLY)
    await _later(hass, freezer, minutes=1)
    await _later(hass, freezer, hours=3)
    assert _issue(hass, entry, "supply") is not None
    _temperature(hass, SUPPLY, "45.0")
    await _later(hass, freezer, minutes=5)
    assert _issue(hass, entry, "supply") is None


async def test_a_steady_value_whose_state_is_three_days_old_gives_no_repair(hass: HomeAssistant, entry: Any, freezer: Any) -> None:
    await _setup(hass, entry)
    state = hass.states.get(SUPPLY)
    assert state is not None
    for _ in range(12):  # three days, a refresh every six hours; nobody sets the state again
        await _later(hass, freezer, hours=6)
    state = hass.states.get(SUPPLY)
    assert state is not None and state.state == "45.0"
    assert dt_util.utcnow() - state.last_updated >= timedelta(days=3)  # really old
    assert _issue(hass, entry, "supply") is None
    assert _issue(hass, entry, "return") is None
    assert _issue(hass, entry, "outdoor") is None


async def test_a_temperature_in_a_unit_that_is_no_temperature_gives_a_repair(hass: HomeAssistant, entry: Any, freezer: Any) -> None:
    await _setup(hass, entry)
    _temperature(hass, RETURN, "30.0", unit="W")  # no temperature: gone like a sensor without a number
    await _later(hass, freezer, hours=1)
    assert _issue(hass, entry, "return") is None  # the wait is 2 h
    for _ in range(2):
        await _later(hass, freezer, hours=1)
    assert _issue(hass, entry, "return") is not None


async def test_outdoor_with_a_working_weather_entity_is_no_repair_until_the_weather_stops(
    hass: HomeAssistant, entry: Any, freezer: Any
) -> None:
    await _setup(hass, entry, **{CONF_WEATHER: "weather.home"})
    hass.states.async_set("weather.home", "sunny", {"temperature": 4.0, "temperature_unit": "°C"})
    hass.states.async_remove(OUTDOOR)
    await _later(hass, freezer, minutes=1)
    await _later(hass, freezer, hours=2)  # the weather still reports: no repair
    assert _issue(hass, entry, "outdoor") is None
    await _later(hass, freezer, hours=2)  # the weather is now older than its stale limit: the wait starts
    assert _issue(hass, entry, "outdoor") is None
    await _later(hass, freezer, hours=2, minutes=1)
    assert _issue(hass, entry, "outdoor") is not None


async def test_outdoor_that_gives_nan_is_taken_over_by_a_working_weather_entity(
    hass: HomeAssistant, entry: Any, freezer: Any
) -> None:
    # coordinator._number reads nan as no value, so the house takes the weather entity's temperature for it
    await _setup(hass, entry, **{CONF_WEATHER: "weather.home"})
    hass.states.async_set("weather.home", "sunny", {"temperature": 4.0, "temperature_unit": "°C"})
    hass.states.async_set(OUTDOOR, "nan", {"unit_of_measurement": "°C"})
    await _later(hass, freezer, minutes=1)
    await _later(hass, freezer, hours=2, minutes=1)
    assert _issue(hass, entry, "outdoor") is None


async def test_outdoor_that_gives_nan_without_weather_is_a_repair(hass: HomeAssistant, entry: Any, freezer: Any) -> None:
    await _setup(hass, entry)
    hass.states.async_set(OUTDOOR, "nan", {"unit_of_measurement": "°C"})
    await _later(hass, freezer, minutes=1)
    await _later(hass, freezer, hours=2, minutes=1)
    assert _issue(hass, entry, "outdoor") is not None


async def test_startup_with_a_sensor_not_loaded_yet_waits_from_the_first_update(
    hass: HomeAssistant, entry: Any, freezer: Any
) -> None:
    await _setup(hass, entry, before_setup=lambda: hass.states.async_remove(SUPPLY))
    assert _issue(hass, entry, "supply") is None  # the first update only starts the wait
    await _later(hass, freezer, hours=1, minutes=58)
    assert _issue(hass, entry, "supply") is None
    await _later(hass, freezer, minutes=3)
    assert _issue(hass, entry, "supply") is not None


async def test_a_restart_starts_the_temperature_wait_again(hass: HomeAssistant, entry: Any, freezer: Any) -> None:
    await _setup(hass, entry, before_setup=lambda: hass.states.async_remove(SUPPLY))
    await _later(hass, freezer, hours=1)
    await _restart(hass, entry)  # the temperature's wait is in memory only
    await _later(hass, freezer, hours=0, minutes=59)
    assert _issue(hass, entry, "supply") is None  # 59 min since the restart's first update
    await _later(hass, freezer, hours=1, minutes=2)
    assert _issue(hass, entry, "supply") is not None


async def test_three_days_off_with_a_temperature_wait_give_no_repair_after_setup(
    hass: HomeAssistant, entry: Any, freezer: Any
) -> None:
    await _setup(hass, entry, before_setup=lambda: hass.states.async_remove(SUPPLY))
    await _later(hass, freezer, hours=1)  # a wait in progress
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    freezer.tick(timedelta(days=3))  # Home Assistant is off
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _issue(hass, entry, "supply") is None  # the first update after the start starts the wait
    await _later(hass, freezer, hours=1, minutes=59)
    assert _issue(hass, entry, "supply") is None
    await _later(hass, freezer, minutes=2)
    assert _issue(hass, entry, "supply") is not None


async def test_three_days_off_with_a_meter_wait_count_only_the_time_on(hass: HomeAssistant, entry: Any, freezer: Any) -> None:
    def meter_gone() -> None:
        hass.states.async_set(METER, "unknown", {"unit_of_measurement": "kWh", "date": "2026-12-28"})

    await _setup(hass, entry, before_setup=meter_gone, **{CONF_HEAT_ENERGY: METER})
    await _running(hass, freezer, hours=30)  # 30 h of fault seen
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    freezer.tick(timedelta(days=3))  # Home Assistant is off: not counted
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    await _running(hass, freezer, hours=5, minutes=59)  # 35 h 59 min counted, the stored 30 h plus this run
    assert _issue(hass, entry, "meter") is None
    await _running(hass, freezer, minutes=2)
    assert _issue(hass, entry, "meter") is not None


async def test_a_restart_does_not_raise_a_meter_repair_before_two_hours_are_seen_in_the_new_run(
    hass: HomeAssistant, entry: Any, freezer: Any
) -> None:
    def meter_gone() -> None:
        hass.states.async_set(METER, "unknown", {"unit_of_measurement": "kWh", "date": "2026-12-28"})

    await _setup(hass, entry, before_setup=meter_gone, **{CONF_HEAT_ENERGY: METER})
    await _running(hass, freezer, hours=35)  # stored: 35 h
    await _restart(hass, entry)
    await _running(hass, freezer, hours=1, minutes=30)  # stored 36 h 30 min, but only 1 h 30 min seen in this run
    assert _issue(hass, entry, "meter") is None
    await _running(hass, freezer, minutes=40)  # 2 h 10 min seen in this run
    assert _issue(hass, entry, "meter") is not None


async def test_a_daily_restart_does_not_stop_the_meter_repair(hass: HomeAssistant, entry: Any, freezer: Any) -> None:
    def meter_gone() -> None:
        hass.states.async_set(METER, "unknown", {"unit_of_measurement": "kWh", "date": "2026-12-28"})

    await _setup(hass, entry, before_setup=meter_gone, **{CONF_HEAT_ENERGY: METER})
    await _running(hass, freezer, hours=20)
    assert _issue(hass, entry, "meter") is None
    await _restart(hass, entry)  # the nightly restart
    await _running(hass, freezer, hours=15, minutes=59)
    assert _issue(hass, entry, "meter") is None  # 35 h 59 min
    await _running(hass, freezer, minutes=2)
    assert _issue(hass, entry, "meter") is not None


async def test_a_per_day_meter_that_gives_its_value_again_starts_the_wait_over(
    hass: HomeAssistant, entry: Any, freezer: Any
) -> None:
    hass.states.async_set(METER, "12.5", {"unit_of_measurement": "kWh", "date": "2026-12-28"})
    await _setup(hass, entry, **{CONF_HEAT_ENERGY: METER})
    hass.states.async_set(METER, "unknown", {"unit_of_measurement": "kWh", "date": "2026-12-28"})
    await _running(hass, freezer, hours=30)  # a day's value is late
    assert _issue(hass, entry, "meter") is None
    hass.states.async_set(METER, "12.5", {"unit_of_measurement": "kWh", "date": "2026-12-29"})
    await _running(hass, freezer, minutes=5)
    hass.states.async_set(METER, "unknown", {"unit_of_measurement": "kWh", "date": "2026-12-29"})
    await _running(hass, freezer, minutes=1)  # the new gap is seen: its wait starts now
    await _running(hass, freezer, hours=35)  # 35 h into the new gap: still waiting
    assert _issue(hass, entry, "meter") is None
    await _running(hass, freezer, hours=2)
    assert _issue(hass, entry, "meter") is not None


async def test_a_fuel_meter_without_heat_per_unit_is_a_repair(hass: HomeAssistant, entry: Any, freezer: Any) -> None:
    def fuel() -> None:
        hass.states.async_set(METER, "120", {"unit_of_measurement": "m³"})

    await _setup(hass, entry, before_setup=fuel, **{CONF_HEAT_ENERGY: METER})
    await _running(hass, freezer, hours=35)
    assert _issue(hass, entry, "meter") is None
    await _running(hass, freezer, hours=1, minutes=1)
    assert _issue(hass, entry, "meter") is not None


async def test_a_fuel_meter_with_heat_per_unit_gives_no_repair(hass: HomeAssistant, entry: Any, freezer: Any) -> None:
    def fuel() -> None:
        hass.states.async_set(METER, "120", {"unit_of_measurement": "m³"})

    await _setup(hass, entry, before_setup=fuel, **{CONF_HEAT_ENERGY: METER, CONF_HEAT_SOURCE: SOURCE_GAS, CONF_HEAT_PER_UNIT: 10.0})
    await _later(hass, freezer, hours=40)
    assert _issue(hass, entry, "meter") is None


async def test_a_meter_read_from_the_daily_statistic_is_not_judged(hass: HomeAssistant, entry: Any) -> None:
    # Unit level: a refresh sets statistic_available itself, and a real recorder statistic cannot be faked here.
    coordinator = await _setup(hass, entry, **{CONF_HEAT_ENERGY: METER})  # the meter is missing
    coordinator.statistic_available = True  # what a per-day meter with a daily statistic sets
    now = dt_util.now()
    coordinator._update_house_sensor_issues(now)
    coordinator._update_house_sensor_issues(now + timedelta(days=4))
    assert _issue(hass, entry, "meter") is None


async def test_waiting_keeps_an_existing_repair_and_its_ignore(hass: HomeAssistant, entry: Any) -> None:
    issue_id = f"house_sensor_supply_{entry.entry_id}"
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="house_sensor_supply",
        translation_placeholders={"entity": SUPPLY},
    )
    ir.async_ignore_issue(hass, DOMAIN, issue_id, True)
    registry = ir.async_get(hass)
    # after a restart Home Assistant loads a non-persistent issue as inactive, without its placeholders
    loaded = registry.async_get_issue(DOMAIN, issue_id)
    registry.issues[(DOMAIN, issue_id)] = dataclasses.replace(
        loaded, active=False, translation_key=None, translation_placeholders=None, severity=None, is_fixable=None
    )
    await _setup(hass, entry, before_setup=lambda: hass.states.async_remove(SUPPLY))
    issue = _issue(hass, entry, "supply")
    assert issue is not None  # the wait is not over: neither created nor deleted
    assert issue.dismissed_version is not None  # the user's ignore is still there


async def test_a_clock_jump_is_no_meter_fault_time(hass: HomeAssistant, entry: Any, freezer: Any) -> None:
    def meter_gone() -> None:
        hass.states.async_set(METER, "unknown", {"unit_of_measurement": "kWh", "date": "2026-12-28"})

    await _setup(hass, entry, before_setup=meter_gone, **{CONF_HEAT_ENERGY: METER})
    await _later(hass, freezer, hours=72)  # one update after three days: the clock jumped or the machine was suspended
    assert _issue(hass, entry, "meter") is None  # at most two update intervals count per update


async def test_a_changed_sensor_takes_the_old_repair_away_at_once(hass: HomeAssistant, entry: Any, freezer: Any) -> None:
    await _setup(hass, entry)
    hass.states.async_remove(SUPPLY)
    await _later(hass, freezer, minutes=1)
    await _later(hass, freezer, hours=3)
    assert _issue(hass, entry, "supply") is not None  # the repair names the old sensor
    # the new sensor is chosen and is missing too: the repair goes at once, and its own wait starts
    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_SUPPLY: OTHER_SUPPLY})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _issue(hass, entry, "supply") is None
    await _later(hass, freezer, hours=1)
    assert _issue(hass, entry, "supply") is None
    await _later(hass, freezer, hours=1, minutes=2)
    issue = _issue(hass, entry, "supply")
    assert issue is not None
    assert issue.translation_placeholders == {"entity": OTHER_SUPPLY}


async def test_a_damaged_stored_meter_wait_does_not_stop_the_update(hass: HomeAssistant, entry: Any, freezer: Any) -> None:
    def meter_gone() -> None:
        hass.states.async_set(METER, "unknown", {"unit_of_measurement": "kWh", "date": "2026-12-28"})

    coordinator = await _setup(hass, entry, before_setup=meter_gone, **{CONF_HEAT_ENERGY: METER})
    coordinator.learner.house_sensor_gone = {"meter": [METER, "not a number"]}  # past the loader: a damaged value
    await _later(hass, freezer, hours=1)
    assert coordinator.last_update_success  # the update ran through; the repair logic logged and went on
    assert coordinator.data is not None


async def test_the_history_replay_keeps_the_meter_wait(hass: HomeAssistant, entry: Any, freezer: Any, monkeypatch: Any) -> None:
    def meter_gone() -> None:
        hass.states.async_set(METER, "unknown", {"unit_of_measurement": "kWh", "date": "2026-12-28"})

    coordinator = await _setup(hass, entry, before_setup=meter_gone, **{CONF_HEAT_ENERGY: METER})
    await _later(hass, freezer, hours=3)
    before = dict(coordinator.learner.house_sensor_gone)
    assert before

    async def replayed(_hass: HomeAssistant, _coordinator: Any) -> HouseLearner:
        return HouseLearner()  # a new learner from the history: it knows nothing of the meter's wait

    old_learner = coordinator.learner
    monkeypatch.setattr(history_module, "async_learn_from_history", replayed)
    await coordinator.async_learn_from_history()
    assert coordinator.learner is not old_learner  # the replay's learner really was swapped in
    assert coordinator.learner.house_sensor_gone == before


async def test_the_repair_stays_over_an_unload_like_the_other_repairs(hass: HomeAssistant, entry: Any, freezer: Any) -> None:
    await _setup(hass, entry)
    hass.states.async_remove(SUPPLY)
    await _later(hass, freezer, minutes=1)
    await _later(hass, freezer, hours=3)
    assert _issue(hass, entry, "supply") is not None
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert _issue(hass, entry, "supply") is not None


async def test_removing_the_entry_removes_the_house_sensor_repairs(hass: HomeAssistant, entry: Any) -> None:
    await _setup(hass, entry)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    # put back what an unload leaves: only the removal of the entry may clear it now
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"house_sensor_supply_{entry.entry_id}",
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="house_sensor_supply",
        translation_placeholders={"entity": SUPPLY},
    )
    assert _issue(hass, entry, "supply") is not None
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert _issue(hass, entry, "supply") is None


async def test_a_sensor_that_is_not_chosen_gives_no_repair(hass: HomeAssistant, entry: Any, freezer: Any) -> None:
    await _setup(hass, entry, **{CONF_SUPPLY: ""})
    hass.states.async_remove(SUPPLY)
    await _later(hass, freezer, hours=3)
    assert _issue(hass, entry, "supply") is None
