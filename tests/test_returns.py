"""The usual return: learnt only from a clear habit, and the house heated up in time for it."""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.degree_dealer.diagnostics import async_get_config_entry_diagnostics
from custom_components.degree_dealer.returns import Absences

from .test_controller import LIVING, _setup, _switch, _tick

ZONE = ZoneInfo("Europe/Copenhagen")
MODE = "select.degree_dealer_house_mode"


def _at(day: int, hour: float, month: int = 1) -> datetime:
    return datetime(2026, month, day, tzinfo=ZONE) + timedelta(hours=hour)


def _weeks(*returns: float, left: float = 8.0) -> Absences:
    """The Fridays before the 30th of January, left at 8 and back at these hours."""
    past = [[_at(23 - 7 * index, left).isoformat(), (back - left) * 60] for index, back in enumerate(returns)]
    return Absences(since=_at(30, left), seen=_at(30, left), past=past)


def test_three_alike_on_the_weekday_are_a_habit() -> None:
    now = _at(30, 12)
    assert _weeks(16.0, 16.5, 16.25).expected(now) == _at(30, 16.25)
    assert _weeks(16.0, 16.5).expected(now) is None
    assert _weeks(12.0, 16.0, 20.0).expected(now) is None  # no habit
    later = _weeks(16.0, 16.0, 16.0)
    later.since = _at(30, 12)
    assert later.expected(_at(30, 13)) is None  # left at another time of the day


def test_five_on_weekdays_and_not_the_weekend() -> None:
    past = [[_at(day, 8).isoformat(), 8 * 60] for day in (19, 20, 21, 22, 23)]
    assert Absences(since=_at(29, 8), past=past).expected(_at(29, 9)) == _at(29, 16)
    assert Absences(since=_at(31, 8), past=past).expected(_at(31, 9)) is None  # a Saturday
    assert Absences(since=_at(29, 8), past=past).expected(_at(31, 9)) is None  # gone for more than a day


def test_the_clock_change_moves_nobody() -> None:
    past = [[_at(day, 8, 3).isoformat(), 8 * 60] for day in (13, 20, 27)]
    since = datetime(2026, 4, 3, 8, tzinfo=ZONE)
    expected = Absences(since=since, past=past).expected(since + timedelta(hours=1))
    assert expected is not None and (expected.hour, expected.minute) == (16, 0)


def test_what_counts_as_an_absence() -> None:
    absences = Absences()
    start = _at(5, 8)

    def gone(hours: float, home: bool = True, gap: float = 5) -> None:
        for minute in range(0, int(hours * 60 - gap) + 1, 5):
            absences.update(start + timedelta(minutes=minute), True, start, False)
        absences.update(start + timedelta(hours=hours), False, None, home)

    gone(0.5)
    gone(30)
    gone(8, home=False)  # the presence only went silent
    gone(8, gap=60)  # Home Assistant was down: when they came is not known
    assert absences.past == [] and absences.since is None
    gone(8)
    assert absences.past == [[start.isoformat(), 480]]
    absences.update(start + timedelta(weeks=9), False, None, True)
    assert absences.past == []


def test_broken_stored_absences() -> None:
    for broken in (None, [], {"since": 3, "past": [["x", 1], [None, 2], 5, ["2026-01-01T08:00:00", 5]]}):
        assert Absences.from_dict(broken) == Absences()
    absences = _weeks(16.0, 16.0, 16.0)
    assert Absences.from_dict(absences.to_dict()) == absences


async def _away_house(hass: HomeAssistant, entry, freezer, **options):  # type: ignore[no-untyped-def]
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    freezer.move_to("2026-01-30 07:00:00+00:00")
    hass.config_entries.async_update_entry(entry, options={**entry.options, "presence_entity_id": ["person.a"], "learn_return": True, "recovery_mode": "at_once", **options})
    hass.states.async_set("person.a", "home")
    thermostats = await _setup(hass, entry)
    await _switch(hass)
    entry.runtime_data.control.absences.past = [[_at(day, 8).isoformat(), 480] for day in (9, 16, 23)]
    hass.states.async_set("person.a", "not_home")
    await _tick(entry, freezer)
    await _tick(entry, freezer, 31)
    thermostats.take()
    return thermostats


async def _until(entry, freezer, hour: float) -> None:  # type: ignore[no-untyped-def]
    while dt_util.now() < _at(30, hour):
        await _tick(entry, freezer, 15)


async def test_the_house_is_heated_up_and_lowered_again(hass: HomeAssistant, entry, freezer) -> None:
    thermostats = await _away_house(hass, entry, freezer)
    control = entry.runtime_data.control
    assert control._away() == "away" and control.expected_return == _at(30, 16)
    hass.states.async_set("sensor.living_temperature", "18.0", {"unit_of_measurement": "°C"})
    await _until(entry, freezer, 11)
    assert control._away() == "away" and hass.states.get(MODE).attributes["heating_for_return"] is False
    await _until(entry, freezer, 14)
    assert control._away() is None and (LIVING, 21.0) in thermostats.take()
    assert hass.states.get(MODE).attributes["heating_for_return"] is True
    # warm already: it does not stop, though a warm room needs less time
    hass.states.async_set("sensor.living_temperature", "21.0", {"unit_of_measurement": "°C"})
    await _until(entry, freezer, 16.75)
    assert control._away() is None
    await _until(entry, freezer, 17.25)
    assert control._away() == "away" and LIVING in [entity_id for entity_id, _ in thermostats.take()]
    assert hass.states.get(MODE).attributes["expected_return"] is None


async def test_switched_off_everything_is_forgotten(hass: HomeAssistant, entry, freezer) -> None:
    await _away_house(hass, entry, freezer)
    control = entry.runtime_data.control
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["control"]["absences"] == "**REDACTED**"
    hass.config_entries.async_update_entry(entry, options={**entry.options, "learn_return": False})
    await hass.async_block_till_done()
    assert control.absences == Absences() and control.expected_return is None and control._away() == "away"


@pytest.mark.parametrize("options", [{"away_periods": {"friday": [["15:00", "18:00"]]}}, {"night_start": "15:30:00"}])
async def test_not_for_a_time_the_plan_keeps_low(hass: HomeAssistant, entry, freezer, options) -> None:  # type: ignore[no-untyped-def]
    await _away_house(hass, entry, freezer, **options)
    await _until(entry, freezer, 15)
    assert entry.runtime_data.control._away() == "away"


def test_a_return_nobody_saw_is_not_learnt() -> None:
    start = _at(5, 8)
    # Home Assistant was down from 10 to 17, and the presence shows its old state at first
    absences = Absences()
    absences.update(start, True, start, False)
    absences.update(start + timedelta(hours=2), True, start, False)
    absences = Absences.from_dict(absences.to_dict())
    absences.update(start + timedelta(hours=9), True, start, False)
    absences = Absences.from_dict(absences.to_dict())
    absences.update(start + timedelta(hours=9, minutes=5), False, None, True)
    assert absences.past == []
    # the presence did not answer for an hour
    for minute in range(0, 185, 5):
        absences.update(start + timedelta(days=1, minutes=minute), True, start + timedelta(days=1), False, answered=minute < 120)
    absences.update(start + timedelta(days=1, minutes=185), False, None, True)
    assert absences.past == [] and not absences.lost


async def test_a_room_that_is_not_heated_does_not_make_it_early(hass: HomeAssistant, entry, freezer) -> None:
    await _away_house(hass, entry, freezer)
    control = entry.runtime_data.control
    hass.states.async_set("sensor.living_temperature", "14.0", {"unit_of_measurement": "°C"})
    await _tick(entry, freezer)
    data = entry.runtime_data.data
    cold = control._heat_up_lead(data, 17.0, 6.0)
    control.room(entry.options["rooms"][0]["area_id"]).enabled = False
    assert control._heat_up_lead(data, 17.0, 6.0) < cold


async def test_a_restart_does_not_lower_the_warm_house(hass: HomeAssistant, entry, freezer) -> None:
    await _away_house(hass, entry, freezer)
    hass.states.async_set("sensor.living_temperature", "18.0", {"unit_of_measurement": "°C"})
    await _until(entry, freezer, 14)
    assert entry.runtime_data.control.heating_for_return
    hass.states.async_set("sensor.living_temperature", "21.0", {"unit_of_measurement": "°C"})
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await _tick(entry, freezer)
    assert entry.runtime_data.control._away() is None and entry.runtime_data.control.heating_for_return


async def test_what_waits_while_the_return_is_only_a_guess(hass: HomeAssistant, entry, freezer) -> None:
    await _away_house(hass, entry, freezer)
    control = entry.runtime_data.control
    area = entry.options["rooms"][0]["area_id"]
    hass.states.async_set("sensor.living_temperature", "18.0", {"unit_of_measurement": "°C"})
    # called while nobody is home, as an automation does every day
    await hass.services.async_call("degree_dealer", "hold_temperature", {"entity_id": "climate.degree_dealer_living_room", "temperature": 24, "duration": "10:00:00"}, blocking=True)
    assert control.room(area).target < 20
    seen: list[str | None] = []
    update = control.heaters.update_room
    control.heaters.update_room = lambda now, config, temperature, sources, target, blocked, away: seen.append(blocked) or update(now, config, temperature, sources, target, blocked, away)
    settled: list[bool] = []
    plant = control.plant.update
    control.plant.update = lambda now, data, readings, night, unsettled: settled.append(unsettled) or plant(now, data, readings, night, unsettled)
    await _until(entry, freezer, 14)
    assert control.heating_for_return and control.room(area).target == 21
    assert seen[-1] == "nobody_home" and settled[-1] is True
    hass.states.async_set("person.a", "home")
    await _tick(entry, freezer)
    assert control.room(area).target == 24 and not control.heating_for_return and seen[-1] is None


async def test_it_does_not_say_heating_when_nothing_is(hass: HomeAssistant, entry, freezer) -> None:
    await _away_house(hass, entry, freezer, away_periods={"friday": [["10:00", "15:30"]]}, preheat=False)
    hass.states.async_set("sensor.living_temperature", "18.0", {"unit_of_measurement": "°C"})
    await _until(entry, freezer, 15)
    control = entry.runtime_data.control
    assert control.absences.heated_for is not None and not control.heating_for_return
    await _until(entry, freezer, 15.75)
    assert control.heating_for_return
    control.enabled = False
    assert not control.heating_for_return
