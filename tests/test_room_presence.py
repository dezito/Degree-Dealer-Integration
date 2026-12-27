"""A room whose own presence entities say nobody is in it gets the away temperature (the house's rules, per room)."""
from __future__ import annotations

from datetime import datetime, timedelta

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.degree_dealer.const import CONF_ROOMS, ROOM_AREA, ROOM_PRESENCE
from custom_components.degree_dealer.control import (
    AWAY_DELAY,
    MODE_AUTO,
    MODE_HOME,
    OVERRIDE_KEEP,
    PRESENCE_SILENT,
    RoomControl,
    hold_override,
    plan_room,
    plan_temperature,
    presence_state,
)
from custom_components.degree_dealer.discovery import discover_room
from custom_components.degree_dealer.weekly import Level

from .test_controller import LIVING, ROOM, _setup, _switch, _tick

PERSON = "person.anna"
NOW = datetime(2026, 1, 10, 11, 0, tzinfo=dt_util.UTC)


def test_one_at_home_is_enough_and_away_needs_every_one_away_for_the_delay() -> None:
    away, silent, home = presence_state(False, None, [True, False], NOW, NOW + AWAY_DELAY * 3)
    assert (away, silent, home) == (False, None, True)
    assert presence_state(False, None, [True, True], NOW, NOW + AWAY_DELAY - timedelta(seconds=1))[0] is False
    assert presence_state(False, None, [True, True], NOW, NOW + AWAY_DELAY)[0] is True


def test_no_answer_keeps_the_last_state_and_counts_as_home_after_the_silent_limit() -> None:
    away, silent, home = presence_state(True, None, [None], NOW, NOW + timedelta(hours=1))
    assert (away, home) == (True, False) and silent == NOW + timedelta(hours=1)
    away, silent, _ = presence_state(True, silent, [None], NOW, NOW + timedelta(hours=1) + PRESENCE_SILENT)
    assert away is False


def test_no_entities_is_never_away() -> None:
    assert presence_state(True, None, [], None, NOW) == (False, None, False)


def test_a_stored_room_without_the_new_keys_is_as_before() -> None:
    room = RoomControl.from_dict({"offset": 1.0})
    assert room.room_away is False and room.room_silent_since is None


async def test_a_room_with_presence_entities_is_away_while_nobody_in_it_is_home(hass: HomeAssistant, entry, freezer) -> None:
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    freezer.move_to("2026-01-10 11:00:00+00:00")
    rooms = [dict(room) for room in entry.options[CONF_ROOMS]]
    rooms[0][ROOM_PRESENCE] = [PERSON]
    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_ROOMS: rooms})
    hass.states.async_set(PERSON, "not_home")
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    await _tick(entry, freezer, 10)
    assert hass.states.get(ROOM).attributes["reason"] != "room_away"  # not for the delay yet
    await _tick(entry, freezer, 30)
    assert hass.states.get(ROOM).attributes["reason"] == "room_away"
    away_sent = [value for entity_id, value in thermostats.take() if entity_id == LIVING]
    assert away_sent and away_sent[-1] < 21.0

    # the person comes home: the room heats at once, not after a way-home approach
    hass.states.async_set(PERSON, "home")
    await _tick(entry, freezer)
    assert hass.states.get(ROOM).attributes["reason"] != "room_away"
    home_sent = [value for entity_id, value in thermostats.take() if entity_id == LIVING]
    assert home_sent and home_sent[-1] > away_sent[-1]


async def test_a_room_without_presence_entities_is_as_before(hass: HomeAssistant, entry, freezer) -> None:
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    freezer.move_to("2026-01-10 11:00:00+00:00")
    hass.states.async_set(PERSON, "not_home")
    await _setup(hass, entry)
    await _switch(hass)
    await _tick(entry, freezer, 60)
    assert hass.states.get(ROOM).attributes["reason"] != "room_away"
    assert entry.runtime_data.control.room(entry.options[CONF_ROOMS][0][ROOM_AREA]).room_away is False


async def test_home_mode_beats_the_room_presence(hass: HomeAssistant, entry, freezer) -> None:
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    freezer.move_to("2026-01-10 11:00:00+00:00")
    rooms = [dict(room) for room in entry.options[CONF_ROOMS]]
    rooms[0][ROOM_PRESENCE] = [PERSON]
    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_ROOMS: rooms})
    hass.states.async_set(PERSON, "not_home")
    await _setup(hass, entry)
    await _switch(hass)
    entry.runtime_data.control.mode = MODE_HOME
    await _tick(entry, freezer, 60)
    assert hass.states.get(ROOM).attributes["reason"] != "room_away"
    entry.runtime_data.control.mode = MODE_AUTO
    await _tick(entry, freezer)
    assert hass.states.get(ROOM).attributes["reason"] == "room_away"


async def test_a_restart_keeps_a_room_away(hass: HomeAssistant, entry, freezer) -> None:
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    freezer.move_to("2026-01-10 11:00:00+00:00")
    rooms = [dict(room) for room in entry.options[CONF_ROOMS]]
    rooms[0][ROOM_PRESENCE] = [PERSON]
    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_ROOMS: rooms})
    hass.states.async_set(PERSON, "not_home")
    await _setup(hass, entry)
    await _switch(hass)
    await _tick(entry, freezer, 60)
    assert hass.states.get(ROOM).attributes["reason"] == "room_away"
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await _tick(entry, freezer)
    assert hass.states.get(ROOM).attributes["reason"] == "room_away"


async def test_a_presence_entity_that_is_gone_or_silent_does_not_make_the_room_away(hass: HomeAssistant, entry, freezer) -> None:
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    freezer.move_to("2026-01-10 11:00:00+00:00")
    rooms = [dict(room) for room in entry.options[CONF_ROOMS]]
    rooms[0][ROOM_PRESENCE] = [PERSON]
    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_ROOMS: rooms})
    await _setup(hass, entry)  # no state for the person at all
    await _switch(hass)
    await _tick(entry, freezer, 60)
    assert hass.states.get(ROOM).attributes["reason"] != "room_away"


def test_discovery_does_not_pre_fill_room_presence(hass: HomeAssistant, areas) -> None:  # type: ignore[no-untyped-def]
    assert ROOM_PRESENCE not in discover_room(hass, areas["living"])


async def test_an_empty_room_does_not_lower_what_the_night_sets_back_from(hass: HomeAssistant, entry, freezer) -> None:
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    freezer.move_to("2026-01-10 11:00:00+00:00")
    rooms = [dict(room) for room in entry.options[CONF_ROOMS]]
    rooms[0][ROOM_PRESENCE] = [PERSON]
    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_ROOMS: rooms})
    hass.states.async_set(PERSON, "home")
    await _setup(hass, entry)
    await _switch(hass)
    await _tick(entry, freezer)
    before = entry.runtime_data.data.comfort
    hass.states.async_set(PERSON, "not_home")
    for _ in range(12):
        await _tick(entry, freezer, 10)
    assert hass.states.get(ROOM).attributes["reason"] == "room_away"
    assert entry.runtime_data.data.comfort == before
    # taken out of the control, or switched off: no longer away for the learning
    control, area = entry.runtime_data.control, rooms[0][ROOM_AREA]
    assert control.room_is_away(area)
    control.room(area).enabled = False
    assert not control.room_is_away(area)
    control.room(area).enabled = True
    rooms = [{**rooms[0], "control_thermostats": False}, *rooms[1:]]
    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_ROOMS: rooms})
    await hass.async_block_till_done()
    assert not entry.runtime_data.control.room_is_away(area)


def test_a_long_change_by_hand_waits_while_the_room_is_away_also_in_a_cold_spell() -> None:
    room = RoomControl(offset=0.0)
    day = plan_room(room, NOW, Level(False, 21.0, 21.0), None, None, "", None, 16.0)
    room.override = 23.0
    assert hold_override(room, day, NOW, OVERRIDE_KEEP, 3) == 23.0
    for reason in ("away", "room_away"):
        for cold in (None, 1.0):
            away = plan_room(room, NOW, Level(False, 21.0, 21.0), None, 17.0, reason, None, 16.0, cold=cold)
            assert away.reason == (reason if cold is None else "cold_snap")
            assert hold_override(room, away, NOW, OVERRIDE_KEEP, 3) is None
    assert hold_override(room, day, NOW, OVERRIDE_KEEP, 3) == 23.0


def test_a_cold_spell_counts_from_each_days_own_temperature() -> None:
    room = RoomControl(offset=0.0)
    morning = Level(True, 16.0, 19.0)
    assert plan_temperature(room, morning, None, 1.0) == 18.0
