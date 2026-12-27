"""The night setback a house had before Degree Dealer (earlier.py): its times from the setpoints, its saving from hourly temperatures."""
from __future__ import annotations

from datetime import datetime, time, timedelta
import math
from zoneinfo import ZoneInfo

from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import async_import_statistics
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant.components.recorder.common import async_wait_recording_done

from custom_components.degree_dealer.earlier import OwnSetpoints, assumed_day, earlier_lowering, usual_levels, usual_setbacks
from custom_components.degree_dealer.learning import HouseLearner

from .conftest import set_climate, set_plant

ZONE = ZoneInfo("Europe/Copenhagen")
MONDAY = datetime(2026, 1, 5, tzinfo=ZONE)
TIMES = {day: (time(23, 30), time(7)) if day in (4, 5) else (time(22, 30), time(5, 30)) for day in range(7)}


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(recorder_mock, enable_custom_integrations) -> None:  # type: ignore[no-untyped-def]
    """The recorder has to start before hass."""


def at_night(now: datetime) -> bool:
    start, _ = TIMES[now.weekday()]
    _, end = TIMES[(now.weekday() - 1) % 7]
    return now.time() >= start or now.time() < end


def setpoints(days: int, night: float = 18.0, controlled=lambda now: False) -> OwnSetpoints:
    own = OwnSetpoints()
    for step in range(days * 288):
        now = (MONDAY.astimezone(dt_util.UTC) + timedelta(minutes=5 * step)).astimezone(ZONE)
        own.add(now, "living", night if at_night(now) else 21.0, controlled(now))
    return own


def temperatures(start: datetime, days: int, low: float = 18.0, outdoor: float = 0.0, lowered=at_night) -> dict[datetime, float]:
    """Hourly means of a room with a time constant of 40 hours that heats up 1 K an hour."""
    value, hours = 21.0, {}
    begin = start.astimezone(dt_util.UTC)
    for hour in range(days * 24):
        total = 0.0
        for step in range(12):
            now = (begin + timedelta(hours=hour, minutes=5 * step)).astimezone(ZONE)
            target = low if lowered(now) else 21.0
            value = max(value - (value - outdoor) / 40 / 12, target) if value > target else min(value + 1 / 12, target)
            total += value
        hours[begin + timedelta(hours=hour)] = total / 12
    return hours


def test_the_usual_setback_is_read_from_the_setpoints() -> None:
    usual = usual_setbacks(setpoints(9), MONDAY + timedelta(days=9))["living"]
    assert usual["0"] == [630.0, 1050.0, 21.0, 18.0]  # 22:30 and 05:30 in minutes after noon
    assert usual["4"] == usual["5"] == [690.0, 1140.0, 21.0, 18.0]
    # only Monday to Thursday seen: the other nights are taken to be like them
    assert usual_setbacks(setpoints(4), MONDAY + timedelta(days=4))["living"]["5"] == usual["0"]


def test_no_usual_setback_without_enough_nights_of_the_thermostats_own() -> None:
    until = MONDAY + timedelta(days=9)
    assert usual_setbacks(setpoints(9, night=21.0), until) == {"living": {}}
    assert usual_setbacks(setpoints(3), MONDAY + timedelta(days=3)) == {}  # too few to know
    # Degree Dealer's own lowering is not the thermostats': nothing was seen, which is not the same as no setback
    assert usual_setbacks(setpoints(9, controlled=lambda now: True), until) == {}


def test_a_day_nothing_was_recorded_of_takes_the_usual_setback() -> None:
    own = setpoints(8)
    setbacks, levels = usual_setbacks(own, MONDAY + timedelta(days=8)), usual_levels(own, MONDAY + timedelta(days=8))
    assert levels == {"living": 21.0}
    wednesday = (MONDAY + timedelta(days=30)).date()
    day = assumed_day(wednesday, 0.0, ["living"], setbacks, levels, {"living": 40.0})
    # 00:00-05:30 and 22:30-24:00 at 18 °C
    assert day["setpoint_mean"] == pytest.approx(21 - 3 * 7 / 24, abs=0.01) and day["setpoint_drop"] == 3
    # the same room by its hourly temperatures counts the heating up too, so rather more
    hours = temperatures(MONDAY + timedelta(days=28), 4)
    measured = earlier_lowering({"living": hours}, dict.fromkeys(hours, 0.0), setbacks, {"living": 40.0}, ZONE)[wednesday.isoformat()]
    assert 0.7 * measured["lowered"] < day["lowered"] < measured["lowered"]
    assert day["regained"] == pytest.approx(measured["regained"], rel=0.25)
    # a room without a setback counts as not lowered; without any setpoint nothing is known
    half = assumed_day(wednesday, 0.0, ["living", "bath"], setbacks, levels, {"living": 40.0, "bath": 40.0})
    assert half["lowered"] == pytest.approx(day["lowered"] / 2)
    assert assumed_day(wednesday, 0.0, ["bath"], {}, {}, {"bath": 40.0}) is None


def test_a_window_mode_and_a_thermostat_that_is_away_change_nothing() -> None:
    own = OwnSetpoints()
    for setpoint in (21.0, 5.0, None, 21.0):
        own.add(MONDAY, "living", setpoint, False)
    assert own.changes == {"living": [(MONDAY, 21.0)]}


def estimate(hours: dict[datetime, float], outdoor: float = 0.0, **rooms: dict[datetime, float]) -> dict[str, dict[str, float]]:
    usual = usual_setbacks(setpoints(9), MONDAY + timedelta(days=9))
    return earlier_lowering({"living": hours, **rooms}, dict.fromkeys(hours, outdoor), usual, {"living": 40.0}, ZONE)


def test_an_older_night_counts_what_the_room_was_colder() -> None:
    start = datetime(2025, 11, 3, tzinfo=ZONE)
    hours = temperatures(start, 6)
    day = estimate(hours)["2025-11-05"]
    true = sum(21 - value for hour, value in hours.items() if hour.astimezone(ZONE).date().isoformat() == "2025-11-05") / 24
    assert 0.8 * true < day["lowered"] <= true and true > 0.5
    assert day["regained"] > 2 and 0 < day["recovering"] < 0.25
    # a second room without a setback: the house is colder by half
    assert estimate(hours, office=dict.fromkeys(hours, 21.0))["2025-11-05"]["lowered"] == pytest.approx(day["lowered"] / 2, abs=0.001)
    # also a room nothing is known of, or not at that time: the living room does not stand for the whole house
    assert estimate(hours, office={})["2025-11-05"]["lowered"] == pytest.approx(day["lowered"] / 2, abs=0.001)


def test_what_is_no_night_setback_counts_as_nothing() -> None:
    start = datetime(2025, 11, 3, tzinfo=ZONE)
    nothing = {"lowered": 0.0, "recovering": 0.0, "regained": 0.0}
    warm = temperatures(start, 6, low=21.0)
    assert estimate(warm)["2025-11-05"] == nothing
    # the heating failed: the room gets colder for days and is not heated up
    fallen = {hour: 21 * math.exp(-index / 200) for index, hour in enumerate(warm)}
    assert estimate(fallen)["2025-11-05"]["lowered"] == 0
    # an evening warmed by guests falls back to its setpoint, not below it
    evening = {hour: 23.0 if 18 <= hour.astimezone(ZONE).hour < 23 else 21.0 for hour in warm}
    assert estimate(evening)["2025-11-05"] == nothing
    # the winter before it was 20 °C day and night: a warm evening, and people and sun in the morning, are no setback
    level = {**{hour: 21.0 for hour in range(18, 24)}, 7: 20.2, 8: 20.5, 9: 20.7}
    warmed = {hour: level.get(hour.astimezone(ZONE).hour, 20.0) for hour in warm}
    assert estimate(warmed)["2025-11-05"] == nothing
    # a day with a gap is not known
    gap = {hour: value for hour, value in temperatures(start, 6).items() if hour.astimezone(ZONE).hour > 5}
    assert "2025-11-05" not in estimate(gap)


@pytest.mark.parametrize("start", [datetime(2025, 10, 24, tzinfo=ZONE), datetime(2026, 3, 27, tzinfo=ZONE)])
def test_the_schedule_follows_the_clock_over_a_clock_change(start: datetime) -> None:
    days = estimate(temperatures(start, 6))
    later = (start + timedelta(days=4)).date().isoformat()
    usual = estimate(temperatures(datetime(2025, 11, 3, tzinfo=ZONE), 6))["2025-11-04"]
    assert days[later]["lowered"] == pytest.approx(usual["lowered"], abs=0.05)


def test_a_measured_day_replaces_an_estimated_one_and_a_new_estimate_an_old() -> None:
    def learner(**values) -> HouseLearner:  # type: ignore[no-untyped-def]
        return HouseLearner(days=[{"date": "2026-01-05", "samples": 288, "indoor": 20.0, "outdoor": 0.0, **values}])

    old = {"lowered": 0.9, "recovering": 0.1, "regained": 2.0, "estimated": True}
    new = {"lowered": 0.4, "recovering": 0.1, "regained": 1.0}
    for kept, live, wanted in (
        (learner(**new, estimated=True), learner(**new), new),
        (learner(**new), learner(**old), new),
        (learner(**new, estimated=True), learner(**old), {**new, "estimated": True}),
        (learner(), learner(**old), old),
    ):
        kept.keep_lowering(live)
        assert {key: kept.days[0][key] for key in (*new, "estimated") if key in kept.days[0]} == wanted
    stored = HouseLearner(own_setbacks={"living": {"0": [630.0, 1050.0, 21.0, 18.0]}})
    assert HouseLearner.from_dict(stored.to_dict()).own_setbacks == stored.own_setbacks
    assert HouseLearner.from_dict({"own_setbacks": "damaged"}).own_setbacks == {}


@pytest.mark.parametrize("heater", [False, True])
async def test_the_replay_estimates_the_days_of_the_statistics(hass: HomeAssistant, entry, freezer, heater: bool) -> None:
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    first = MONDAY
    room, outdoor = next(item for item in entry.options["rooms"] if item["temperature_entity_ids"]), entry.options["outdoor_temperature_entity_id"]
    sensor, thermostat = room["temperature_entity_ids"][0], room["climate_entity_ids"][0]
    if heater:
        rooms = [{**item, "heater_entity_id": "switch.heater"} if item is room else item for item in entry.options["rooms"]]
        hass.config_entries.async_update_entry(entry, options={**entry.options, "rooms": rooms})
    freezer.move_to(first)
    set_plant(hass, outdoor=0)
    # the statistics: from 30 to 11 days before
    hours = temperatures(first - timedelta(days=30), 31)
    for statistic_id, values in ((sensor, hours), (outdoor, dict.fromkeys(hours, 0.0))):
        async_import_statistics(
            hass,
            {"mean_type": StatisticMeanType.ARITHMETIC, "has_sum": False, "name": None, "source": "recorder", "statistic_id": statistic_id,
             "unit_class": "temperature", "unit_of_measurement": "°C"},
            [{"start": hour, "mean": value, "min": value, "max": value} for hour, value in values.items()],
        )
    for day in range(6):
        for clock, setpoint in ((0, 18.0), (5.5, 21.0), (22.5, 18.0)):
            freezer.move_to(first + timedelta(days=day, hours=clock))
            set_climate(hass, thermostat, 20.0, setpoint, "idle")
            await hass.async_block_till_done()
    await async_wait_recording_done(hass)
    freezer.move_to(first + timedelta(days=6, hours=12))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    learner = entry.runtime_data.learner
    assert learner.history["status"] == "done"
    assert learner.own_setbacks[room["area_id"]]["1"][:2] == [630.0, 1050.0]
    estimated = [record for record in learner.days if record.get("estimated")]
    if heater:
        assert not estimated  # when it ran is not known
        return
    assert len(estimated) >= 15 and all(record["source"] == "statistics" for record in estimated)
    assert sum(record["lowered"] > 0.1 for record in estimated) >= 12
    # the bathroom has no sensor: it counts as not lowered, half of the house
    alone = earlier_lowering({room["area_id"]: hours}, dict.fromkeys(hours, 0.0), learner.own_setbacks, {room["area_id"]: 40.0}, ZONE)
    assert estimated[-2]["lowered"] < 0.7 * alone[estimated[-2]["date"]]["lowered"]


@pytest.mark.parametrize("state", [CoreState.not_running, CoreState.starting])
async def test_what_loads_after_degree_dealer_is_read_when_home_assistant_has_started(hass: HomeAssistant, entry, hass_storage, state: CoreState) -> None:
    key = f"degree_dealer.{entry.entry_id}"
    # learnt already: no replay, whose own refresh would hide a missing one
    stored = HouseLearner(history={"status": "done", "learnt_at": "2026-12-20T10:00:00+01:00"}).to_dict()
    hass_storage[key] = {"version": 1, "minor_version": 1, "key": key, "data": stored}
    hass.set_state(state)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.data.outdoor is None
    set_plant(hass, outdoor=3.5)
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.runtime_data.data.outdoor == 3.5
