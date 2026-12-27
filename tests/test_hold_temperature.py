"""The action hold_temperature: a temperature with an end of its own."""
from __future__ import annotations

from datetime import timedelta

import pytest

from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

from .test_control_options import noon  # noqa: F401
from .test_controller import LIVING, ROOM, _setup, _switch, _tick

pytestmark = pytest.mark.usefixtures("noon")


async def _hold(hass: HomeAssistant, context: Context | None = None, **data) -> None:  # type: ignore[no-untyped-def]
    await hass.services.async_call("degree_dealer", "hold_temperature", {"entity_id": ROOM, **data}, blocking=True, context=context)


async def test_for_a_duration_whatever_is_chosen_for_changes_by_hand(hass: HomeAssistant, entry, freezer) -> None:
    # past the plan's next change too
    hass.config_entries.async_update_entry(entry, options={**entry.options, "away_periods": {"saturday": [["13:00", "16:00"]]}})
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    await _hold(hass, temperature=22.5, duration="02:00:00")
    assert thermostats.take() == [(LIVING, 22.5)]
    assert dt_util.parse_datetime(hass.states.get(ROOM).attributes["held_until"]) == dt_util.utcnow() + timedelta(hours=2)
    await _tick(entry, freezer, 90)
    assert hass.states.get(ROOM).attributes["temperature"] == 22.5
    await _tick(entry, freezer, 31)
    assert hass.states.get(ROOM).attributes["temperature"] < 21 and hass.states.get(ROOM).attributes["held_until"] is None
    assert entry.runtime_data.control.room(entry.options["rooms"][0]["area_id"]).manual == []  # no hint for the plan


async def test_until_a_time_and_a_change_by_hand_after_it(hass: HomeAssistant, entry, freezer) -> None:
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    await _hold(hass, temperature=22, until="12:30")
    await _tick(entry, freezer, 29)
    assert hass.states.get(ROOM).attributes["temperature"] == 22
    await _tick(entry, freezer, 2)
    assert hass.states.get(ROOM).attributes["temperature"] == 21
    await _hold(hass, temperature=22, until="11:00")  # tomorrow
    held = dt_util.parse_datetime(hass.states.get(ROOM).attributes["held_until"])
    assert held is not None and held - dt_util.utcnow() > timedelta(hours=22)
    thermostats.turn(LIVING, 20.0)
    await _tick(entry, freezer)
    assert hass.states.get(ROOM).attributes["held_until"] is None and hass.states.get(ROOM).attributes["temperature"] == 20


async def test_what_is_refused(hass: HomeAssistant, entry) -> None:
    await _setup(hass, entry)
    with pytest.raises(HomeAssistantError):
        await _hold(hass, temperature=22, duration="01:00:00")  # nothing is controlled
    await _switch(hass)
    for data in ({}, {"until": "12:30", "duration": "01:00:00"}, {"duration": "00:00:00"}, {"duration": {"days": 8}}):
        with pytest.raises(ServiceValidationError):
            await _hold(hass, temperature=22, **data)
    for temperature in (2, 50):
        with pytest.raises(ServiceValidationError):
            await _hold(hass, temperature=temperature, duration="01:00:00")


async def test_a_temperature_in_fahrenheit(hass: HomeAssistant, entry) -> None:
    hass.config.units = US_CUSTOMARY_SYSTEM
    await _setup(hass, entry)
    room = entry.runtime_data.control.room(entry.options["rooms"][0]["area_id"])
    room.offset = 0.0  # the thermostats of _setup show 21 °F
    await _switch(hass)
    await _hold(hass, temperature=71.6, duration="01:00:00")
    assert room.target == pytest.approx(22.0, abs=0.01)
