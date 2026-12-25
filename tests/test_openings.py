"""A window or door counts as open only once it has been open for OPENING_MIN_OPEN."""
from __future__ import annotations

from datetime import datetime, timedelta

from homeassistant.core import HomeAssistant, State
from homeassistant.util import dt as dt_util

from custom_components.degree_dealer.const import CONF_ROOMS, OPENING_MIN_OPEN, ROOM_AREA

from .conftest import set_climate, set_plant

WINDOW = "binary_sensor.living_window"
ADVICE = "sensor.degree_dealer_recommended_supply_temperature"
INDOOR = "sensor.degree_dealer_indoor_temperature"


async def _setup(hass: HomeAssistant, entry) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, "control_mode": "supply"})
    set_plant(hass)
    set_climate(hass, "climate.living_trv", 19.0, 21.0, "heating")
    set_climate(hass, "climate.bath_trv", 22.0, 24.0, "heating")
    hass.states.async_set("sensor.living_heating_power", "100", {"unit_of_measurement": "%"})


def _living(hass: HomeAssistant) -> dict:
    return hass.states.get(INDOOR).attributes["rooms"][0]


async def test_a_window_counts_as_open_after_three_minutes(hass: HomeAssistant, entry, freezer) -> None:
    await _setup(hass, entry)
    hass.states.async_set(WINDOW, "on")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    # just opened: the room still decides the advice and keeps learning
    assert _living(hass)["window_open"] is False
    assert hass.states.get(ADVICE).state != "unknown"

    freezer.tick(OPENING_MIN_OPEN - timedelta(seconds=1))
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert _living(hass)["window_open"] is False

    freezer.tick(timedelta(seconds=1))
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert _living(hass)["window_open"] is True
    # every room is excluded now (the bathroom by choice)
    assert hass.states.get(ADVICE).state == "unknown"


async def test_a_door_opened_briefly_is_not_seen(hass: HomeAssistant, entry, freezer) -> None:
    await _setup(hass, entry)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    # someone passes: the door is open for a few seconds, and an update happens to fall within them
    hass.states.async_set(WINDOW, "on")
    freezer.tick(timedelta(seconds=13))
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert _living(hass)["window_open"] is False
    assert hass.states.get(ADVICE).state != "unknown"


async def test_a_recorded_opening_counts_from_when_it_opened(hass: HomeAssistant, entry) -> None:
    """The history replay reads recorded states the same way (their last_changed)."""
    await _setup(hass, entry)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    now = datetime(2026, 1, 10, 23, 0, tzinfo=dt_util.get_default_time_zone())

    def reader(opened: datetime, state: str = "on"):
        recorded = {WINDOW: State(WINDOW, state, last_changed=opened, last_updated=opened)}
        return recorded.get

    def living_open(get) -> bool:
        return coordinator.snapshot(get, now).rooms[0][1].window_open

    assert living_open(reader(now - timedelta(seconds=22))) is False
    assert living_open(reader(now - OPENING_MIN_OPEN)) is True
    assert living_open(reader(now - timedelta(hours=2))) is True
    assert living_open(reader(now - timedelta(hours=2), "off")) is False
    assert living_open(reader(now - timedelta(hours=2), "unavailable")) is False


async def test_a_brief_opening_does_not_void_the_night(hass: HomeAssistant, entry) -> None:
    """Learning sees the same open state as the advice: only an opening of three minutes or more."""
    await _setup(hass, entry)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    seen: list[bool] = []
    learner = coordinator.learner
    observe = learner.observe_night

    def recording(now, window, indoor, setpoint, return_temperature, outdoor, window_open, *args):
        seen.append(window_open)
        return observe(now, window, indoor, setpoint, return_temperature, outdoor, window_open, *args)

    learner.observe_night = recording  # type: ignore[method-assign]
    now = datetime(2026, 1, 10, 23, 0, tzinfo=dt_util.get_default_time_zone())
    for opened in (now - timedelta(seconds=22), now - timedelta(minutes=10)):
        recorded = {WINDOW: State(WINDOW, "on", last_changed=opened, last_updated=opened)}
        coordinator.learn(learner, now, coordinator.snapshot(recorded.get, now))
    assert seen == [False, True]


async def test_the_night_record_knows_each_room(hass: HomeAssistant, entry) -> None:
    """learn() gives the night each room, so a window leaves only its own room out of the night."""
    hass.config_entries.async_update_entry(entry, options={**entry.options, "night_start": "21:00:00", "night_end": "07:00:00"})
    await _setup(hass, entry)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    learner = coordinator.learner
    learner.comfort = 22.0
    start = datetime(2026, 1, 10, 21, 5, tzinfo=dt_util.get_default_time_zone())
    opened = start - timedelta(minutes=10)
    states = {WINDOW: State(WINDOW, "on", last_changed=opened, last_updated=opened)}
    coordinator.learn(learner, start, coordinator.snapshot(lambda entity_id: states.get(entity_id) or hass.states.get(entity_id), start))
    night = learner.night
    assert night is not None and set(night["room_start"]) == {room[ROOM_AREA] for room in entry.options[CONF_ROOMS]}
    assert len(night["opened"]) == 1 and night["invalid"] is None
