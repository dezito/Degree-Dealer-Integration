"""A window or door contact that stops answering keeps its last known state for OPENING_KEEP (openings.py)."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.degree_dealer.const import CONF_MIN_ROOM_TEMP, OPENING_KEEP, OPENING_MIN_OPEN
from custom_components.degree_dealer.learning import HouseLearner
from custom_components.degree_dealer.openings import OpeningMemory

from .conftest import set_climate, set_plant
from .test_controller import LIVING, _switch, _tick, _setup as controller_setup

WINDOW = "binary_sensor.living_window"
INDOOR = "sensor.degree_dealer_indoor_temperature"
NOW = datetime(2026, 1, 10, 11, 0, tzinfo=dt_util.UTC)
ENTITY = "binary_sensor.window"


def test_an_open_contact_stays_open_while_it_does_not_answer_then_counts_closed() -> None:
    memory = OpeningMemory()
    assert memory.read(ENTITY, "on", NOW - timedelta(minutes=10), NOW).counted
    assert memory.read(ENTITY, "unavailable", NOW, NOW + timedelta(hours=1)).counted
    assert memory.read(ENTITY, "unknown", NOW, NOW + OPENING_KEEP - timedelta(seconds=1)).counted
    # the last known state is OPENING_KEEP old: a dead contact is closed again, and forgotten
    gone = memory.read(ENTITY, "unavailable", NOW, NOW + OPENING_KEEP)
    assert (gone.on, gone.counted, gone.remembered) == (False, False, False)
    assert ENTITY not in memory.known


def test_a_closed_contact_stays_closed() -> None:
    memory = OpeningMemory()
    memory.read(ENTITY, "off", None, NOW)
    closed = memory.read(ENTITY, "unavailable", None, NOW + timedelta(hours=1))
    assert (closed.on, closed.counted) == (False, False)


def test_an_opening_that_drops_out_before_three_minutes_counts_as_open() -> None:
    memory = OpeningMemory()
    assert not memory.read(ENTITY, "on", NOW, NOW + timedelta(seconds=30)).counted
    dropped = memory.read(ENTITY, "unavailable", None, NOW + timedelta(minutes=1))
    assert dropped.counted and dropped.remembered and dropped.on


def test_a_contact_that_comes_back_open_stays_open_at_once() -> None:
    memory = OpeningMemory()
    memory.read(ENTITY, "on", NOW - timedelta(minutes=10), NOW)
    memory.read(ENTITY, "unavailable", None, NOW + timedelta(minutes=5))
    back = memory.read(ENTITY, "on", NOW + timedelta(hours=1), NOW + timedelta(hours=1))
    assert back.counted and not back.remembered


def test_a_contact_that_is_on_is_not_counted_by_the_same_moment_twice() -> None:
    """Sampling the same moment again must not make a brief opening count (the 3 minute rule)."""
    memory = OpeningMemory()
    assert not memory.read(ENTITY, "on", NOW, NOW).counted
    assert not memory.read(ENTITY, "on", NOW, NOW).counted
    assert memory.read(ENTITY, "on", NOW, NOW + OPENING_MIN_OPEN).counted


def test_a_contact_gone_from_home_assistant_is_closed_not_remembered() -> None:
    """No state at all (removed from the registry) is not unavailable: nothing is kept."""
    memory = OpeningMemory()
    memory.read(ENTITY, "on", NOW - timedelta(hours=1), NOW)
    removed = memory.read(ENTITY, None, None, NOW + timedelta(minutes=5))
    assert (removed.on, removed.counted) == (False, False)
    assert memory.read(ENTITY, "unavailable", None, NOW + timedelta(minutes=10)).counted is False


def test_the_memory_survives_a_restart_and_damaged_entries_are_dropped() -> None:
    memory = OpeningMemory()
    memory.read(ENTITY, "on", NOW - timedelta(hours=1), NOW)
    restored = OpeningMemory.from_dict(memory.to_dict())
    assert restored.read(ENTITY, "unavailable", None, NOW + timedelta(hours=2)).counted
    assert OpeningMemory.from_dict({ENTITY: ["x"]}).known == {}
    assert OpeningMemory.from_dict("junk").known == {}
    assert OpeningMemory.from_dict({ENTITY: [True, True, "not a time", False]}).known == {}


def test_learning_stored_before_the_memory_existed_loads_without_it() -> None:
    assert HouseLearner.from_dict({}).openings.known == {}
    learner = HouseLearner()
    learner.openings.read(ENTITY, "on", None, NOW)
    assert HouseLearner.from_dict(learner.to_dict()).openings.known.keys() == {ENTITY}


async def _setup(hass: HomeAssistant, entry) -> None:  # type: ignore[no-untyped-def]
    hass.config_entries.async_update_entry(entry, options={**entry.options, "control_mode": "supply"})
    set_plant(hass)
    set_climate(hass, "climate.living_trv", 19.0, 21.0, "heating")
    set_climate(hass, "climate.bath_trv", 22.0, 24.0, "heating")
    hass.states.async_set("sensor.living_heating_power", "100", {"unit_of_measurement": "%"})


def _living(hass: HomeAssistant) -> dict:
    return hass.states.get(INDOOR).attributes["rooms"][0]


async def test_a_window_that_stops_answering_stays_open_until_the_limit(hass: HomeAssistant, entry, freezer) -> None:
    await _setup(hass, entry)
    hass.states.async_set(WINDOW, "on")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    freezer.tick(OPENING_MIN_OPEN)
    await entry.runtime_data.async_refresh()
    assert _living(hass)["window_open"] is True

    hass.states.async_set(WINDOW, "unavailable")
    freezer.tick(timedelta(hours=1))
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert _living(hass)["window_open"] is True
    assert _room_reading(entry, hass).opening_on is True

    freezer.tick(OPENING_KEEP)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert _living(hass)["window_open"] is False
    assert _room_reading(entry, hass).opening_on is False


async def test_a_contact_removed_from_home_assistant_is_closed_at_once(hass: HomeAssistant, entry, freezer) -> None:
    await _setup(hass, entry)
    hass.states.async_set(WINDOW, "on")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    freezer.tick(OPENING_MIN_OPEN)
    await entry.runtime_data.async_refresh()
    assert _living(hass)["window_open"] is True
    hass.states.async_remove(WINDOW)
    freezer.tick(timedelta(minutes=5))
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert _living(hass)["window_open"] is False


async def test_a_restart_keeps_an_open_window_while_its_contact_is_unavailable(hass: HomeAssistant, entry, freezer) -> None:
    await _setup(hass, entry)
    hass.states.async_set(WINDOW, "on")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    freezer.tick(OPENING_MIN_OPEN)
    await entry.runtime_data.async_refresh()
    assert _living(hass)["window_open"] is True
    # Home Assistant restarts: the contact answers only after a few minutes
    hass.states.async_set(WINDOW, "unavailable")
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=5))
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert _living(hass)["window_open"] is True


async def test_the_replay_and_the_live_update_read_a_contact_the_same_way(hass: HomeAssistant, entry) -> None:
    """snapshot() with the memory of a replay gives what the live memory gives for the same states."""
    from homeassistant.core import State

    await _setup(hass, entry)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    start = NOW
    samples = [
        (start, "on", start),
        (start + timedelta(minutes=5), "on", start),
        (start + timedelta(minutes=10), "unavailable", start),
        (start + timedelta(minutes=15), "unavailable", start),
    ]
    live = OpeningMemory.from_dict(coordinator.learner.to_dict()["openings"])
    replay = OpeningMemory()
    for moment, value, changed in samples:
        state = State(WINDOW, value, last_changed=changed, last_updated=changed)
        get = {WINDOW: state}.get
        from_live = coordinator.snapshot(get, moment, openings=live).rooms[0][1]
        from_replay = coordinator.snapshot(get, moment, openings=replay).rooms[0][1]
        assert (from_live.window_open, from_live.opening_on) == (from_replay.window_open, from_replay.opening_on)
    assert coordinator.snapshot(get, samples[-1][0], openings=replay).rooms[0][1].window_open is True


async def test_a_window_held_only_by_its_contact_keeps_the_room_at_its_minimum(hass: HomeAssistant, entry, freezer) -> None:
    """Not the frost setpoint: the room is not let below its lowest temperature while the contact is dead."""
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    freezer.move_to("2026-01-10 11:00:00+00:00")
    thermostats = await controller_setup(hass, entry)
    await _switch(hass)
    await _tick(entry, freezer)
    thermostats.take()
    hass.states.async_set("binary_sensor.living_window", "on")
    await _tick(entry, freezer)
    assert thermostats.take() == [(LIVING, 7.0)]

    hass.states.async_set("binary_sensor.living_window", "unavailable")
    await _tick(entry, freezer)
    assert thermostats.take() == [(LIVING, float(entry.options[CONF_MIN_ROOM_TEMP]))]

    # after OPENING_KEEP the contact counts as closed: the room gets its plan again
    await _tick(entry, freezer, 6 * 60 + 1)
    assert entry.runtime_data.snapshot(hass.states.get, dt_util.now(), live=True).rooms[0][1].window_open is False


def _room_reading(entry, hass: HomeAssistant):  # type: ignore[no-untyped-def]
    return entry.runtime_data.snapshot(hass.states.get, dt_util.now(), live=True).rooms[0][1]


async def test_a_thermostat_turned_up_while_a_dead_contact_holds_the_window(hass: HomeAssistant, entry, freezer) -> None:
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    freezer.move_to("2026-01-10 11:00:00+00:00")
    thermostats = await controller_setup(hass, entry)
    await _switch(hass)
    await _tick(entry, freezer)
    for state in ("on", "unavailable"):
        hass.states.async_set("binary_sensor.living_window", state)
        await _tick(entry, freezer)
    await hass.async_block_till_done()
    assert hass.states.get(LIVING).attributes["temperature"] == 16.0
    hass.states.async_set(LIVING, "heat", {**hass.states.get(LIVING).attributes, "temperature": 21.5})
    await _tick(entry, freezer)
    hass.states.async_set("binary_sensor.living_window", "off")
    thermostats.take()
    await _tick(entry, freezer)
    # the temperature it was turned to, not as much above the room's target as it was turned
    assert entry.runtime_data.control.room(entry.options["rooms"][0]["area_id"]).target == 21.5


async def test_the_target_is_sent_at_once_when_a_dead_contact_is_back(hass: HomeAssistant, entry, freezer) -> None:
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    freezer.move_to("2026-01-10 11:00:00+00:00")
    thermostats = await controller_setup(hass, entry)
    await _switch(hass)
    await _tick(entry, freezer)
    for state in ("on", "unavailable"):
        hass.states.async_set("binary_sensor.living_window", state)
        await _tick(entry, freezer)
    thermostats.take()
    hass.states.async_set("binary_sensor.living_window", "off")
    await _tick(entry, freezer)
    assert thermostats.take() == [(LIVING, 21.0)]


def test_closed_and_opened_again_between_two_samples_waits_its_three_minutes() -> None:
    memory, now = OpeningMemory(), datetime(2026, 1, 10, 12, tzinfo=UTC)
    assert memory.read(WINDOW, "on", now - timedelta(minutes=5), now).counted
    later = now + timedelta(minutes=5)
    assert not memory.read(WINDOW, "on", later - timedelta(seconds=10), later).counted
