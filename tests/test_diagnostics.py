"""Diagnostics download (diagnostics.py): options, latest calculation and learning, names redacted."""
from __future__ import annotations

import json

from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from pytest_homeassistant.common import MockConfigEntry

from custom_components.degree_dealer.diagnostics import _aliases, async_get_config_entry_diagnostics, redact_room_names

from .conftest import set_plant


async def test_diagnostics(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    set_plant(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    data = await async_get_config_entry_diagnostics(hass, entry)
    text = json.dumps(data)

    assert data["options"]["rooms"]
    assert data["data"]["supply"] == 45.0
    assert "rooms" in data["learning"]
    assert {room["area_id"] for room in data["options"]["rooms"]} == {"room_1", "room_2"}
    for name in ("Living room", "Bathroom", "living_room", "bathroom"):
        assert name not in text, name


def _find(value, key):
    """Every value stored under key, at any depth."""
    if isinstance(value, dict):
        for name, inner in value.items():
            if name == key:
                yield inner
            yield from _find(inner, key)
    elif isinstance(value, list):
        for inner in value:
            yield from _find(inner, key)


async def test_diagnostics_hide_names_a_json_text_would_get_wrong(hass: HomeAssistant, entry: MockConfigEntry, areas: dict[str, str]) -> None:
    """A quote or a backslash is escaped in JSON text, and a name like true or 2 is a literal there: both were wrong."""
    registry = ar.async_get(hass)
    registry.async_update(areas["living"], name="Mia's \"den\" \\ Søren", aliases={"Kidsroom"})
    registry.async_update(areas["bath"], name="true")
    set_plant(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    data = await async_get_config_entry_diagnostics(hass, entry)
    text = json.dumps(data, ensure_ascii=False)

    # the file is still valid JSON and the rooms are still told apart
    assert json.loads(text) == data
    assert {room["area_id"] for room in data["options"]["rooms"]} == {"room_1", "room_2"}
    for name in ("Mia", "den\\", "Søren", "Kidsroom"):
        assert name not in text, name
    # a room called "true" must not touch the booleans of the data
    assert any(value is True or value is False for value in _find(data, "exclude"))


async def test_diagnostics_hide_when_the_rooms_were_last_seen_moving(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    hass.states.async_set("binary_sensor.living_motion", "on")
    set_plant(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    data = await async_get_config_entry_diagnostics(hass, entry)

    values = list(_find(data, "last_motion"))
    assert values, "the rooms are in the diagnostics"
    assert all(value in (None, "**REDACTED**") for value in values), values


def test_names_are_replaced_in_text_values_and_dictionary_keys_but_not_inside_other_words() -> None:
    aliases = {"living room": "room_1", "living_room": "room_1", "sovevaerelse": "room_2", "den": "room_3"}
    data = {
        "climate.living_room_trv": ["Living room", "sensor.sovevaerelse_temperature", "garden", "Den"],
        "living_room": {"note": "a LIVING ROOM again", "count": 3, "ok": True, "none": None},
    }

    assert redact_room_names(data, aliases) == {
        "climate.room_1_trv": ["room_1", "sensor.room_2_temperature", "garden", "room_3"],
        "room_1": {"note": "a room_1 again", "count": 3, "ok": True, "none": None},
    }


def test_numbers_and_literals_are_never_taken_for_names() -> None:
    assert redact_room_names({"a": 2, "b": True, "c": None, "d": 2.5, "e": "x2"}, {"2": "room_1", "true": "room_2"}) == {
        "a": 2,
        "b": True,
        "c": None,
        "d": 2.5,
        "e": "x2",
    }
    assert redact_room_names({"d": "2", "e": "true"}, {"2": "room_1", "true": "room_2"}) == {"d": "room_1", "e": "room_2"}


def test_without_names_nothing_changes() -> None:
    assert redact_room_names({"a": ["b"]}, {}) == {"a": ["b"]}


async def test_the_aliases_cover_area_aliases_and_the_slug_of_the_name(hass: HomeAssistant, entry: MockConfigEntry, areas: dict[str, str]) -> None:
    """An entity id carries the slug of the area name (Soveværelse -> sovevaerelse), and an area can have aliases."""
    ar.async_get(hass).async_update(areas["living"], name="Soveværelse", aliases={"Kidsroom"})
    aliases = _aliases(hass, {**entry.options})

    assert aliases["sovevaerelse"] == "room_1"
    assert aliases["soveværelse"] == "room_1"
    assert aliases["kidsroom"] == "room_1"
    assert aliases[areas["living"].lower()] == "room_1"
    data = {"entity": "sensor.sovevaerelse_temperature", "text": "In the Kidsroom", "other": "garden"}
    assert redact_room_names(data, aliases) == {"entity": "sensor.room_1_temperature", "text": "In the room_1", "other": "garden"}


async def test_an_area_id_is_never_taken_over_by_the_name_of_another_room(hass: HomeAssistant, entry: MockConfigEntry, areas: dict[str, str]) -> None:
    """Room 1's name slugs to the area id of room 2: both rooms must stay apart."""
    registry = ar.async_get(hass)
    registry.async_update(areas["bath"], name="Spa")  # its id stays "bathroom"
    registry.async_update(areas["living"], name="Bathroom")  # room 1 is now called like room 2's id
    aliases = _aliases(hass, {**entry.options})

    assert aliases[areas["bath"].lower()] == "room_2"
    assert aliases["spa"] == "room_2"
    assert aliases[areas["living"].lower()] == "room_1"


async def test_a_name_that_slugs_to_nothing_does_not_hide_the_word_unknown(hass: HomeAssistant, entry: MockConfigEntry, areas: dict[str, str]) -> None:
    ar.async_get(hass).async_update(areas["living"], name="🙂")
    assert "unknown" not in _aliases(hass, {**entry.options})


def test_a_character_the_folding_of_lower_and_ignorecase_treat_differently_does_not_fail() -> None:
    """re.IGNORECASE matches the dotless i with an i, str.lower() does not turn it into one."""
    assert redact_room_names({"a": "Kapı and kapi"}, {"kapi": "room_1"})["a"].endswith(" room_1")


async def test_a_capital_dotted_i_is_found_as_it_is_written(hass: HomeAssistant, entry: MockConfigEntry, areas: dict[str, str]) -> None:
    """"İç oda".lower() is two characters longer than a pattern of it would find: the name as written is an alias too."""
    ar.async_get(hass).async_update(areas["living"], name="İç oda")
    aliases = _aliases(hass, {**entry.options})
    assert redact_room_names({"key_room": "İç oda"}, aliases) == {"key_room": "room_1"}


async def test_a_room_that_is_no_longer_in_the_options_is_still_hidden(hass: HomeAssistant, entry: MockConfigEntry, areas: dict[str, str]) -> None:
    """What was learnt keeps a removed room under its area id (a child's room): it must not be readable in the file."""
    removed = ar.async_get(hass).async_create("Mia's room")
    aliases = _aliases(hass, {**entry.options}, [areas["living"], removed.id])
    assert aliases[removed.id.lower()] == "room_3"
    assert aliases["mia's room"] == "room_3"
    assert redact_room_names({"rooms": {removed.id: {"time_constant": 30.0}}}, aliases) == {"rooms": {"room_3": {"time_constant": 30.0}}}


async def test_an_area_called_motion_does_not_switch_off_the_redaction_of_last_motion(hass: HomeAssistant, entry: MockConfigEntry, areas: dict[str, str]) -> None:
    """The keys to redact are redacted before the names are replaced: last_motion would otherwise become last_room_1."""
    ar.async_get(hass).async_update(areas["living"], name="Motion")
    hass.states.async_set("binary_sensor.living_motion", "on")
    set_plant(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    data = await async_get_config_entry_diagnostics(hass, entry)

    renamed = list(_find(data, "last_room_1"))
    assert renamed, "the key was renamed after its value was redacted"
    assert all(value in (None, "**REDACTED**") for value in renamed), renamed
    assert all(value in (None, "**REDACTED**") for value in _find(data, "last_motion"))


async def test_diagnostics_hide_a_room_that_was_learnt_and_removed(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """The file is built with the learnt rooms too: a removed room's area id is not readable in it."""
    set_plant(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    removed = ar.async_get(hass).async_create("Mias vaerelse")
    room = next(iter(entry.runtime_data.learner.rooms.values()))
    entry.runtime_data.learner.rooms[removed.id] = room

    text = json.dumps(await async_get_config_entry_diagnostics(hass, entry))

    assert removed.id not in text and "Mias" not in text


async def test_diagnostics_hide_whether_a_room_is_occupied(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Like the last motion, it shows whether somebody is at home right now."""
    hass.states.async_set("binary_sensor.living_motion", "on")
    set_plant(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    values = list(_find(await async_get_config_entry_diagnostics(hass, entry), "occupied"))

    assert values, "the rooms are in the diagnostics"
    assert all(value in (None, "**REDACTED**") for value in values), values
