"""The repairs for room temperature sensors (one combined repair), the supply reference and the return limit.

A wait starts at the first update that sees the fault, so every test takes one short update (_start) after a change
before it counts the two hours."""
from __future__ import annotations

import dataclasses
from typing import Any

from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import issue_registry as ir

from custom_components.degree_dealer.const import (
    CONF_CONTROL_MODE,
    CONF_RETURN_LIMIT,
    CONF_ROOMS,
    CONF_SUPPLY_REFERENCE,
    CONTROL_RETURN,
    CONTROL_SUPPLY,
    DOMAIN,
    ROOM_EXCLUDE,
    ROOM_TEMPERATURES,
)
from custom_components.degree_dealer.house_sensors import GONE, fault

from .test_house_sensor_issues import _later, _restart, _setup

LIVING = "sensor.living_temperature"
BATH = "sensor.bath_temperature"
REFERENCE = "sensor.supply_reference"
LIMIT = "sensor.return_limit"
CELSIUS = {"unit_of_measurement": "°C", "device_class": "temperature"}


async def _start(hass: HomeAssistant, freezer: Any) -> None:
    """The update that first sees a change: the wait starts here."""
    await _later(hass, freezer, minutes=1)


def _named(hass: HomeAssistant, entry: Any, key: str) -> Any:
    return ir.async_get(hass).async_get_issue(DOMAIN, f"{key}_{entry.entry_id}")


def _room(hass: HomeAssistant, entry: Any) -> Any:
    return _named(hass, entry, "house_sensor_room")


def _rooms(entry: Any, living: list[str], bath: list[str], bath_excluded: bool = True) -> list[dict[str, Any]]:
    """The entry's rooms with the given temperature sensors (the bath is excluded unless said otherwise)."""
    first, second = (dict(room) for room in entry.options[CONF_ROOMS])
    first[ROOM_TEMPERATURES] = living
    second[ROOM_TEMPERATURES] = bath
    second[ROOM_EXCLUDE] = bath_excluded
    return [first, second]


def _bath_sensor(hass: HomeAssistant) -> None:
    hass.states.async_set(BATH, "19.0", CELSIUS)


async def test_a_room_sensor_gone_for_two_hours_gives_one_repair(hass: HomeAssistant, entry: Any, freezer: Any) -> None:
    await _setup(hass, entry)
    hass.states.async_remove(LIVING)
    await _start(hass, freezer)
    await _later(hass, freezer, hours=1)
    assert _room(hass, entry) is None  # the wait is 2 h
    await _later(hass, freezer, hours=1, minutes=2)
    issue = _room(hass, entry)
    assert issue is not None
    assert LIVING in issue.translation_placeholders["sensors"]


async def test_an_excluded_room_is_still_judged(hass: HomeAssistant, entry: Any, freezer: Any) -> None:
    # ROOM_EXCLUDE keeps a room out of the supply and return advice only; the room is still regulated and judged
    _bath_sensor(hass)
    await _setup(hass, entry, **{CONF_ROOMS: _rooms(entry, living=[], bath=[BATH], bath_excluded=True)})
    hass.states.async_remove(BATH)
    await _start(hass, freezer)
    await _later(hass, freezer, hours=2, minutes=1)
    issue = _room(hass, entry)
    assert issue is not None and f"({BATH})" in issue.translation_placeholders["sensors"]


async def test_a_room_without_a_sensor_gives_no_repair(hass: HomeAssistant, entry: Any, freezer: Any) -> None:
    await _setup(hass, entry, **{CONF_ROOMS: _rooms(entry, living=[], bath=[])})
    await _start(hass, freezer)
    await _later(hass, freezer, hours=3)
    assert _room(hass, entry) is None


async def test_two_rooms_give_one_repair_naming_both_sensors(hass: HomeAssistant, entry: Any, freezer: Any) -> None:
    _bath_sensor(hass)
    await _setup(hass, entry, **{CONF_ROOMS: _rooms(entry, living=[LIVING], bath=[BATH], bath_excluded=False)})
    hass.states.async_remove(LIVING)
    hass.states.async_remove(BATH)
    await _start(hass, freezer)
    await _later(hass, freezer, hours=2, minutes=1)
    sensors = _room(hass, entry).translation_placeholders["sensors"]
    assert f"({LIVING})" in sensors and f"({BATH})" in sensors  # one repair; each sensor as "Room (sensor)"


async def test_a_room_with_two_sensors_lists_only_the_one_that_is_gone(hass: HomeAssistant, entry: Any, freezer: Any) -> None:
    other = "sensor.living_temperature_2"
    hass.states.async_set(other, "18.5", CELSIUS)
    await _setup(hass, entry, **{CONF_ROOMS: _rooms(entry, living=[LIVING, other], bath=[])})
    hass.states.async_remove(LIVING)
    await _start(hass, freezer)
    await _later(hass, freezer, hours=2, minutes=1)
    sensors = _room(hass, entry).translation_placeholders["sensors"]
    assert LIVING in sensors and other not in sensors  # the other one still works: the room uses it


async def test_a_room_sensor_in_a_unit_that_is_no_temperature_is_gone(hass: HomeAssistant, entry: Any, freezer: Any) -> None:
    await _setup(hass, entry)
    hass.states.async_set(LIVING, "18.0", {"unit_of_measurement": "W", "device_class": "power"})
    await _start(hass, freezer)
    await _later(hass, freezer, hours=2, minutes=1)
    assert _room(hass, entry) is not None


async def test_back_again_removes_the_room_repair(hass: HomeAssistant, entry: Any, freezer: Any) -> None:
    await _setup(hass, entry)
    hass.states.async_remove(LIVING)
    await _start(hass, freezer)
    await _later(hass, freezer, hours=2, minutes=1)
    assert _room(hass, entry) is not None
    hass.states.async_set(LIVING, "18.0", CELSIUS)
    await _later(hass, freezer, minutes=1)
    assert _room(hass, entry) is None


async def test_a_repair_keeps_its_ignore_when_the_list_changes(hass: HomeAssistant, entry: Any, freezer: Any) -> None:
    _bath_sensor(hass)
    await _setup(hass, entry, **{CONF_ROOMS: _rooms(entry, living=[LIVING], bath=[BATH], bath_excluded=False)})
    hass.states.async_remove(LIVING)
    await _start(hass, freezer)
    await _later(hass, freezer, hours=2, minutes=1)
    ir.async_ignore_issue(hass, DOMAIN, f"house_sensor_room_{entry.entry_id}", True)
    hass.states.async_remove(BATH)  # a second sensor is due: the list changes, the ignore stays
    await _start(hass, freezer)
    await _later(hass, freezer, hours=2, minutes=1)
    issue = _room(hass, entry)
    assert BATH in issue.translation_placeholders["sensors"]
    assert issue.dismissed_version is not None


async def test_a_restart_keeps_the_room_repair_while_its_sensor_is_gone(hass: HomeAssistant, entry: Any, freezer: Any) -> None:
    await _setup(hass, entry)
    hass.states.async_remove(LIVING)
    await _start(hass, freezer)
    await _later(hass, freezer, hours=2, minutes=1)
    ir.async_ignore_issue(hass, DOMAIN, f"house_sensor_room_{entry.entry_id}", True)
    await _restart(hass, entry)
    await _later(hass, freezer, minutes=1)  # the wait starts again: nothing is deleted meanwhile
    issue = _room(hass, entry)
    assert issue is not None and issue.dismissed_version is not None


async def test_the_reference_is_judged_only_in_supply_mode(hass: HomeAssistant, entry: Any, freezer: Any) -> None:
    hass.states.async_set(REFERENCE, "60.0", CELSIUS)
    await _setup(hass, entry, **{CONF_CONTROL_MODE: CONTROL_RETURN, CONF_SUPPLY_REFERENCE: REFERENCE})
    hass.states.async_remove(REFERENCE)
    await _start(hass, freezer)
    await _later(hass, freezer, hours=2, minutes=1)
    assert _named(hass, entry, "house_sensor_reference") is None  # not in use in return mode
    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_CONTROL_MODE: CONTROL_SUPPLY})
    await hass.async_block_till_done(wait_background_tasks=True)
    await _start(hass, freezer)
    await _later(hass, freezer, hours=2, minutes=1)
    issue = _named(hass, entry, "house_sensor_reference")
    assert issue is not None and issue.translation_placeholders == {"entity": REFERENCE}


async def test_a_reference_that_is_a_number_entity_gives_no_repair(hass: HomeAssistant, entry: Any, freezer: Any) -> None:
    await _setup(hass, entry, **{CONF_CONTROL_MODE: CONTROL_SUPPLY, CONF_SUPPLY_REFERENCE: "number.supply_reference"})
    await _start(hass, freezer)
    await _later(hass, freezer, hours=3)
    assert _named(hass, entry, "house_sensor_reference") is None


async def test_the_return_limit_is_judged_only_in_return_mode(hass: HomeAssistant, entry: Any, freezer: Any) -> None:
    hass.states.async_set(LIMIT, "45.0", CELSIUS)
    await _setup(hass, entry, **{CONF_CONTROL_MODE: CONTROL_RETURN, CONF_RETURN_LIMIT: LIMIT})
    hass.states.async_set(LIMIT, "45.0", {"unit_of_measurement": "%"})
    await _start(hass, freezer)
    await _later(hass, freezer, hours=2, minutes=1)
    issue = _named(hass, entry, "house_sensor_limit")
    assert issue is not None and issue.translation_placeholders == {"entity": LIMIT}
    assert _named(hass, entry, "house_sensor_reference") is None


def test_room_reference_and_limit_units_are_read_like_the_other_temperatures() -> None:
    for kind in ("room", "reference", "limit"):
        assert fault(kind, State("sensor.x", "21", {"unit_of_measurement": "W"})) == GONE
        assert fault(kind, State("sensor.x", "21", {"unit_of_measurement": "°C"})) is None
        assert fault(kind, State("sensor.x", "69.8", {"unit_of_measurement": "°F"})) is None


async def test_removing_the_entry_removes_the_room_repair(hass: HomeAssistant, entry: Any, freezer: Any) -> None:
    await _setup(hass, entry)
    hass.states.async_remove(LIVING)
    await _start(hass, freezer)
    await _later(hass, freezer, hours=2, minutes=1)
    assert _room(hass, entry) is not None
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert _room(hass, entry) is None


async def test_the_return_limit_is_not_judged_in_supply_mode(hass: HomeAssistant, entry: Any, freezer: Any) -> None:
    hass.states.async_set(LIMIT, "45.0", CELSIUS)
    await _setup(hass, entry, **{CONF_CONTROL_MODE: CONTROL_SUPPLY, CONF_RETURN_LIMIT: LIMIT})
    hass.states.async_remove(LIMIT)
    await _start(hass, freezer)
    await _later(hass, freezer, hours=3)
    assert _named(hass, entry, "house_sensor_limit") is None  # not in use in supply mode


async def test_a_recovered_sensor_leaves_the_repair_and_a_waiting_one_is_not_listed(
    hass: HomeAssistant, entry: Any, freezer: Any
) -> None:
    other = "sensor.living_temperature_2"
    hass.states.async_set(other, "18.5", CELSIUS)
    await _setup(hass, entry, **{CONF_ROOMS: _rooms(entry, living=[LIVING, other], bath=[])})
    hass.states.async_remove(LIVING)
    await _start(hass, freezer)
    await _later(hass, freezer, hours=2, minutes=1)
    assert LIVING in _room(hass, entry).translation_placeholders["sensors"]
    hass.states.async_set(LIVING, "18.0", CELSIUS)  # the listed sensor works again
    hass.states.async_remove(other)  # the other one has just started to wait
    await _later(hass, freezer, minutes=1)
    assert _room(hass, entry) is None  # nothing listed is gone: the repair goes; the waiting sensor is not announced yet
    await _later(hass, freezer, hours=2)
    sensors = _room(hass, entry).translation_placeholders["sensors"]
    assert f"({other})" in sensors and f"({LIVING})" not in sensors


async def test_a_removed_sensor_takes_its_repair_away(hass: HomeAssistant, entry: Any, freezer: Any) -> None:
    await _setup(hass, entry)
    hass.states.async_remove(LIVING)
    await _start(hass, freezer)
    await _later(hass, freezer, hours=2, minutes=1)
    assert _room(hass, entry) is not None
    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_ROOMS: _rooms(entry, living=[], bath=[])})
    await hass.async_block_till_done(wait_background_tasks=True)
    await _later(hass, freezer, minutes=1)
    assert _room(hass, entry) is None  # the sensor is no longer chosen


async def test_a_changed_sensor_gets_its_own_wait(hass: HomeAssistant, entry: Any, freezer: Any) -> None:
    other = "sensor.living_temperature_2"
    hass.states.async_set(other, "18.5", CELSIUS)
    await _setup(hass, entry)
    hass.states.async_remove(LIVING)
    await _start(hass, freezer)
    await _later(hass, freezer, hours=2, minutes=1)
    assert LIVING in _room(hass, entry).translation_placeholders["sensors"]
    hass.states.async_remove(other)  # the new sensor is gone too, but has only just started to wait
    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_ROOMS: _rooms(entry, living=[other], bath=[])})
    await hass.async_block_till_done(wait_background_tasks=True)
    await _later(hass, freezer, minutes=1)
    assert _room(hass, entry) is None  # the old sensor is no longer chosen; the new one waits
    await _later(hass, freezer, hours=2)
    sensors = _room(hass, entry).translation_placeholders["sensors"]
    assert f"({other})" in sensors and f"({LIVING})" not in sensors


async def test_the_same_sensor_in_two_rooms_gives_two_entries(hass: HomeAssistant, entry: Any, freezer: Any) -> None:
    await _setup(hass, entry, **{CONF_ROOMS: _rooms(entry, living=[LIVING], bath=[LIVING], bath_excluded=False)})
    hass.states.async_remove(LIVING)
    await _start(hass, freezer)
    await _later(hass, freezer, hours=2, minutes=1)
    sensors = _room(hass, entry).translation_placeholders["sensors"]
    assert sensors.count(f"({LIVING})") == 2


async def test_an_inactive_ignored_repair_returns_once_its_sensor_is_due_after_a_restart(
    hass: HomeAssistant, entry: Any, freezer: Any
) -> None:
    issue_id = f"house_sensor_room_{entry.entry_id}"
    await _setup(hass, entry)
    hass.states.async_remove(LIVING)
    await _start(hass, freezer)
    await _later(hass, freezer, hours=2, minutes=1)
    ir.async_ignore_issue(hass, DOMAIN, issue_id, True)
    registry = ir.async_get(hass)
    # after a restart Home Assistant loads a non-persistent issue as inactive, without its placeholders
    loaded = registry.async_get_issue(DOMAIN, issue_id)
    registry.issues[(DOMAIN, issue_id)] = dataclasses.replace(
        loaded, active=False, translation_key=None, translation_placeholders=None, severity=None, is_fixable=None
    )
    await _restart(hass, entry)
    await _later(hass, freezer, minutes=1)  # the wait starts again: the inactive repair is kept with its ignore
    issue = _room(hass, entry)
    assert issue is not None and issue.dismissed_version is not None
    await _later(hass, freezer, hours=2)
    issue = _room(hass, entry)
    assert issue is not None and issue.active
    assert LIVING in issue.translation_placeholders["sensors"]
    assert issue.dismissed_version is not None  # the ignore is still there when it returns
