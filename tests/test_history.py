"""Learning from the recorder: statistics, recorded states and the replay."""
from __future__ import annotations

from datetime import date, datetime, timedelta
import math

import pytest

from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import async_add_external_statistics
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.components.recorder.common import async_wait_recording_done

from custom_components.degree_dealer.const import CONF_OUTDOOR, CONF_SUN, CONF_WEATHER
from custom_components.degree_dealer.history import (
    FULL_DAY,
    HistoryReader,
    async_learn_from_history,
    carry_over,
    daily_records_from_statistics,
    drop_statistics_readings,
    energy_days_from_statistics,
)
from custom_components.degree_dealer.learning import HouseLearner
from custom_components.degree_dealer.solar import sun_elevation

from .conftest import set_climate, set_plant


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(recorder_mock, enable_custom_integrations) -> None:  # type: ignore[no-untyped-def]
    """The recorder has to start before hass, so it is requested first in this module."""


def _state(entity_id: str, value: str, when: datetime) -> State:
    return State(entity_id, value, last_changed=when, last_updated=when)


def test_history_reader_moves_forward_through_the_changes() -> None:
    start = datetime(2026, 1, 10, 22, 0, tzinfo=dt_util.UTC)
    reader = HistoryReader(
        {"sensor.t": [_state("sensor.t", "20", start + timedelta(hours=1)), _state("sensor.t", "21", start)]}
    )
    reader.advance(start - timedelta(minutes=5))
    assert reader.get("sensor.t") is None
    reader.advance(start + timedelta(minutes=30))
    assert reader.get("sensor.t").state == "21"  # type: ignore[union-attr]
    reader.advance(start + timedelta(hours=2))
    assert reader.get("sensor.t").state == "20"  # type: ignore[union-attr]
    assert reader.get("sensor.unknown") is None


def test_daily_records_from_statistics() -> None:
    day = dt_util.start_of_local_day(datetime(2025, 12, 1))
    ts = [(day + timedelta(days=i)).timestamp() for i in range(3)]
    statistics = {
        "sensor.room": [{"start": ts[0], "mean": 21.0}, {"start": ts[1], "mean": 20.0}],
        "sensor.outdoor": [{"start": ts[0], "mean": 2.0}, {"start": ts[1], "mean": 4.0}],
        "sensor.meter": [{"start": t, "state": 1000.0 + 60 * i} for i, t in enumerate(ts)],
    }
    records = daily_records_from_statistics(statistics, ["sensor.room", "sensor.missing"], "sensor.outdoor", "sensor.meter")
    assert [record["date"] for record in records] == ["2025-12-01", "2025-12-02", "2025-12-03"]
    assert records[0] == {
        "date": "2025-12-01", "meter_kwh": 1000.0, "samples": FULL_DAY, "indoor": 21.0, "outdoor": 2.0, "source": "statistics"
    }
    # the last day only has a meter reading: it is not a full day, but closes the one before
    assert records[2]["samples"] == 0 and records[2]["meter_kwh"] == 1120.0


def test_statistics_readings_of_a_per_day_meter_are_dropped() -> None:
    learner = HouseLearner(
        days=[
            {"date": "2025-12-01", "meter_kwh": 55.0, "source": "statistics"},
            {"date": "2026-12-01", "meter_kwh": None, "samples": 288},
        ]
    )
    drop_statistics_readings(learner)
    assert [day["meter_kwh"] for day in learner.days] == [None, None]


async def test_learns_a_night_from_the_recorded_states(hass: HomeAssistant, entry, freezer) -> None:
    tau = 40.0
    night = dt_util.start_of_local_day() - timedelta(days=2) + timedelta(hours=22)
    freezer.move_to(night)
    set_plant(hass, outdoor=0)
    set_climate(hass, "climate.bath_trv", 21.0, 21.0, "idle")
    hass.states.async_set("sensor.living_heating_power", "0", {"unit_of_measurement": "%"})
    for step in range(16):  # the valve stays closed for 8 hours while the room cools
        freezer.move_to(night + timedelta(minutes=30 * step))
        temperature = round(21 * math.exp(-step * 0.5 / tau), 3)
        hass.states.async_set("sensor.living_temperature", str(temperature))
        set_climate(hass, "climate.living_trv", temperature, 17.0, "idle")
        await hass.async_block_till_done()
    freezer.move_to(night + timedelta(hours=8))
    hass.states.async_set("sensor.living_heating_power", "100", {"unit_of_measurement": "%"})
    set_climate(hass, "climate.living_trv", 18.0, 21.0, "heating")
    await async_wait_recording_done(hass)

    freezer.move_to(night + timedelta(days=1, hours=12))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    learner = entry.runtime_data.learner
    assert learner.history["status"] == "done"
    assert learner.history["state_days"] >= 2
    living = learner.rooms[entry.options["rooms"][0]["area_id"]]
    # 22:30 (after the radiator has settled) to the end of the night
    assert living.time_constant == pytest.approx(tau, rel=0.15)
    state = hass.states.get("sensor.degree_dealer_cooling_time_constant")
    assert state is not None and float(state.state) == pytest.approx(tau, rel=0.15)


async def test_a_per_day_meter_is_not_read_from_the_statistics(hass: HomeAssistant, entry, freezer) -> None:
    """The statistics of a per-day sensor are amounts, not readings: only its dated days are used."""
    now = dt_util.start_of_local_day() + timedelta(hours=12)
    freezer.move_to(now - timedelta(days=1))
    day = (now - timedelta(days=1)).date().isoformat()
    hass.config_entries.async_update_entry(entry, options={**entry.options, "heat_energy_entity_id": "sensor.energy_used"})
    attributes = {"unit_of_measurement": "kWh", "state_class": "measurement", "date": day}
    hass.states.async_set("sensor.energy_used", "60", attributes)
    set_plant(hass)
    await async_wait_recording_done(hass)
    freezer.move_to(now)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    learner = entry.runtime_data.learner
    assert learner.history["status"] == "done"
    assert learner.meter_per_day == "sensor.energy_used"
    assert learner.meter_days == {day: 60.0}
    # no day was given the sensor's state as a meter reading
    assert all(record.get("meter_kwh") is None for record in learner.days)


async def test_learning_again_keeps_the_nights_and_the_plan(hass: HomeAssistant, entry, freezer) -> None:
    """The replay does not know a past night's plan: the live records keep their comfort verdict."""
    now = dt_util.start_of_local_day() + timedelta(hours=12)
    freezer.move_to(now - timedelta(days=2))
    set_plant(hass)
    set_climate(hass, "climate.living_trv", 21.0, 21.0, "idle")
    await async_wait_recording_done(hass)
    freezer.move_to(now)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    coordinator = entry.runtime_data
    assert coordinator.learner.history["status"] == "done"
    # a cold morning last night, inside the recorded states
    night = (now - timedelta(days=1)).replace(hour=22).isoformat()
    record = {"date": night[:10], "start": night, "depth": 2.0, "valid": True, "comfort_reached": False}
    plan = {"start": now.replace(hour=22).isoformat(), "depth": 1.0, "mode": "test"}
    coordinator.learner.nights = [record]
    coordinator.learner.exploring = True
    coordinator.learner.night_plan = plan
    # the living room kept unheated with a level held over a holiday longer than the recorder
    # keeps; the bath counts from its setpoint
    living, bath = (room["area_id"] for room in entry.options["rooms"])
    samples = [[(now - timedelta(hours=hour)).isoformat(), 18.0] for hour in range(1, 25)]
    coordinator.learner.room(living).unheated_since = (now - timedelta(days=30)).isoformat()
    coordinator.learner.room(living).level_samples = list(samples)
    coordinator.learner.room(bath).level_samples = list(samples)
    await coordinator.async_learn_from_history()
    learner = coordinator.learner
    assert learner.history["status"] == "done"
    assert (learner.exploring, learner.night_plan) == (True, plan)
    assert (learner.room(living).typical_level(now), learner.room(bath).typical_level(now)) == (18.0, None)
    # the recorded night once, with its verdict
    assert [night for night in learner.nights if night["date"] == record["date"]] == [record]


def test_energy_days_are_local_days_also_when_the_clock_changes() -> None:
    copenhagen = dt_util.get_time_zone("Europe/Copenhagen")

    def midnight(day: str) -> float:
        return datetime.fromisoformat(day).replace(tzinfo=copenhagen).timestamp()

    default = dt_util.get_default_time_zone()
    dt_util.set_default_time_zone(copenhagen)
    try:
        _check_clock_change(midnight)
    finally:
        dt_util.set_default_time_zone(default)


def _check_clock_change(midnight) -> None:  # type: ignore[no-untyped-def]
    rows = [
        {"start": midnight("2026-03-28"), "change": 70.0},
        {"start": midnight("2026-03-29"), "change": 66.0},  # 23 hours
        {"start": midnight("2026-10-25"), "change": 40.0},  # 25 hours
        {"start": midnight("2026-10-26"), "change": 0.0},  # no data yet
        {"start": midnight("2026-10-27"), "change": None},
    ]
    assert energy_days_from_statistics(rows) == {"2026-03-28": 70.0, "2026-03-29": 66.0, "2026-10-25": 40.0}


async def test_dansk_fjernvarme_days_come_from_its_statistic(hass: HomeAssistant, entry, freezer) -> None:
    """Every day the statistic has, as far back as it goes, also before the recorded states."""
    now = dt_util.start_of_local_day() + timedelta(hours=12)
    freezer.move_to(now)
    utility = MockConfigEntry(domain="kmd_easy_energy", entry_id="01ABCDEF")
    utility.add_to_hass(hass)
    energy = er.async_get(hass).async_get_or_create("sensor", "kmd_easy_energy", "latest_day_energy", config_entry=utility)
    statistic_id = "kmd_easy_energy:energy_01abcdef"
    metadata = {
        "has_mean": False,
        "has_sum": True,
        "mean_type": StatisticMeanType.NONE,
        "name": "Utility energy (hourly)",
        "source": "kmd_easy_energy",
        "statistic_id": statistic_id,
        "unit_of_measurement": "kWh",
        "unit_class": "energy",
    }
    days = [dt_util.start_of_local_day(now - timedelta(days=offset)) for offset in (400, 2, 1)]
    values = [80.0, 54.0, 60.0]
    total = 0.0
    rows = []
    for start, value in zip(days, values, strict=True):
        total += value
        rows.append({"start": start, "state": value, "sum": total})
    async_add_external_statistics(hass, metadata, rows)
    await async_wait_recording_done(hass)
    hass.config_entries.async_update_entry(entry, options={**entry.options, "heat_energy_entity_id": energy.entity_id})
    hass.states.async_set(energy.entity_id, "60", {"unit_of_measurement": "kWh", "date": days[2].date().isoformat()})
    set_plant(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    coordinator = entry.runtime_data
    assert coordinator.statistic_available is True
    learner = coordinator.learner
    assert learner.history["status"] == "done"
    assert learner.meter_days == {day.date().isoformat(): value for day, value in zip(days, values, strict=True)}
    assert learner.meter_per_day == energy.entity_id


async def test_the_replay_keeps_the_last_tariff_read(hass: HomeAssistant, entry, freezer) -> None:
    """Losing the tariff would charge the whole rise at the fixed rate until the next read."""
    now = dt_util.start_of_local_day() + timedelta(hours=12)
    freezer.move_to(now)
    set_plant(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    coordinator = entry.runtime_data
    tariff = {"annual_return": 32.2, "penalty_temperature": 39.3, "penalty_rate": 0.5}
    coordinator.learner.last_tariff = tariff
    learner = await async_learn_from_history(hass, coordinator)
    assert learner.history["status"] == "done"
    assert learner.last_tariff == tariff


@pytest.mark.parametrize("source", ["cloud", "sensor"])
async def test_the_replay_learns_nothing_from_a_weather_entity_or_sun_sensor_that_stopped(
    hass: HomeAssistant, entry, freezer, source: str
) -> None:
    """A weather entity or solar sensor that stopped, replayed from the real recorder.

    The recorder gives each day's first state the day's midnight as its time; the replay keeps the
    real time of a state that did not change (history.carry_over), so a weather entity that stopped
    gives no temperature after the next midnight, as live (coordinator.snapshot), and the day and
    night with part of it are no means (learning.OUTDOOR_SHARE_MIN, nights.MAX_MISSING_SHARE).
    The sun of a stopped source is lost by the rule of solar.stuck as live."""
    day = [dt_util.start_of_local_day(date(2026, 1, 10)) + timedelta(days=offset) for offset in range(4)]
    stopped = day[1] + timedelta(hours=10)
    options = {**entry.options, CONF_WEATHER: "weather.home"}
    if source == "cloud":
        options[CONF_OUTDOOR] = None  # the outdoor temperature from the weather entity
    else:
        options[CONF_SUN] = "sensor.pv_power"
    hass.config_entries.async_update_entry(entry, options=options)
    latitude, longitude = hass.config.latitude, hass.config.longitude
    now = day[0] - timedelta(hours=2)
    freezer.move_to(now)
    set_plant(hass, outdoor=3.5)
    set_climate(hass, "climate.living_trv", 21.0, 21.0, "idle")
    set_climate(hass, "climate.bath_trv", 21.0, 21.0, "idle")
    step = 0
    while now <= stopped:  # updated every 30 minutes until it stops (each write differs, or it is no update)
        freezer.move_to(now)
        hass.states.async_set("weather.home", "cloudy", {"temperature": 3.5, "temperature_unit": "°C", "cloud_coverage": (40, 60)[step % 2]})
        sunny = sun_elevation(now, latitude, longitude) > 0
        hass.states.async_set("sensor.pv_power", (("0", "0.0"), ("800", "810"))[sunny][step % 2], {"unit_of_measurement": "W"})
        await hass.async_block_till_done()
        now += timedelta(minutes=30)
        step += 1
    await async_wait_recording_done(hass)

    freezer.move_to(day[3] + timedelta(hours=12))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    learner = entry.runtime_data.learner
    assert learner.history["status"] == "done"
    records = {record["date"]: record for record in learner.days}
    dates = [start.date().isoformat() for start in day[:3]]
    before, last_update, after = (records[found] for found in dates)
    assert all(record["samples"] == 288 for record in (before, last_update, after))
    # the sun only while its source still moved
    assert (before["sun_source"], before["sun"] > 0) == ("cloud" if source == "cloud" else "sensor:sensor.pv_power", True)
    assert "sun" not in last_update and "sun" not in after
    if source == "cloud":
        # the whole day; three hours past the last update (13 h); none (not the three hours past
        # midnight the recorder's start state alone would give)
        assert [record["outdoor_samples"] for record in (before, last_update, after)] == [288, 13 * 12, 0]
        learner.add_meter_days(dict.fromkeys(dates, 50.0))
        assert [found for found, _, _ in learner.heat_loss_days()] == [day[0].date()]
        # the night before the stop has its outdoor temperature; the two after it have none
        nights = {night["date"]: night["outdoor"] for night in learner.nights}
        assert [nights[found] for found in dates] == [3.5, None, None]


def test_a_start_state_that_did_not_change_keeps_its_real_times() -> None:
    """The recorder gives a period's start state the period's start as its time (carry_over)."""
    midnight = datetime(2026, 1, 11, 8, 0, tzinfo=dt_util.UTC)
    evening = midnight - timedelta(hours=3)
    weather = State("weather.home", "cloudy", {"temperature": 3.5}, last_changed=evening - timedelta(hours=5), last_updated=evening)
    window = _state("binary_sensor.living_window", "on", evening)
    previous = {weather.entity_id: weather, window.entity_id: window}
    later = _state("binary_sensor.living_window", "off", midnight + timedelta(hours=2))
    states = {
        # unchanged: the start state is the state of the evening, with its times
        weather.entity_id: [State(weather.entity_id, "cloudy", {"temperature": 3.5}, last_changed=midnight, last_updated=midnight)],
        window.entity_id: [_state(window.entity_id, "on", midnight), later],
        # no chunk before it: as recorded
        "sensor.new": [_state("sensor.new", "1", midnight)],
    }
    carried = carry_over(states, previous, midnight)
    # a State compares without its times: the very states are checked
    assert len(carried[weather.entity_id]) == 1 and carried[weather.entity_id][0] is weather
    assert [state is expected for state, expected in zip(carried[window.entity_id], (window, later), strict=True)] == [True, True]
    assert carried["sensor.new"][0] is states["sensor.new"][0]

    # changed, also only in an attribute, or a first state that is no start state: as recorded
    for first in (
        State(weather.entity_id, "rainy", {"temperature": 3.5}, last_changed=midnight, last_updated=midnight),
        State(weather.entity_id, "cloudy", {"temperature": 2.0}, last_changed=midnight, last_updated=midnight),
        State(weather.entity_id, "cloudy", {"temperature": 3.5}, last_changed=midnight, last_updated=midnight + timedelta(minutes=1)),
    ):
        assert carry_over({weather.entity_id: [first]}, previous, midnight)[weather.entity_id][0] is first
