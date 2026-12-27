"""The faults of the whole house: no heat, and more heat than the weather explains."""
from __future__ import annotations

from datetime import date, timedelta
import random

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.degree_dealer.dashboard import HEALTH
from custom_components.degree_dealer.health import uses_more

from .conftest import set_climate, set_plant
from .test_problems import BATH, SENSOR, _kinds, _render, _setup

TODAY = date(2026, 2, 20)


def _days(factor: float = 1.0, noise: float = 0.0, count: int = 60, colder: float = 0.0, seed: int = 1) -> list[tuple[date, float, None, float]]:
    draw = random.Random(seed)
    days = []
    for index in range(count):
        difference = 16 + 5 * draw.uniform(-1, 1) + (colder if index >= count - 7 else 0)
        kwh = (8 + 3.0 * difference) * (factor if index >= count - 7 else 1) + draw.gauss(0, noise)
        days.append((TODAY - timedelta(days=count - index), difference, None, kwh))
    return days


def test_clearly_more_than_the_weather_says() -> None:
    assert uses_more(_days(1.3), TODAY) == pytest.approx(30, abs=2)
    assert uses_more(_days(1.1), TODAY) is None
    assert uses_more(_days(1.3, noise=4), TODAY) is not None


def test_the_usual_week_is_no_fault() -> None:
    assert not any(uses_more(_days(noise=6, seed=seed), TODAY) for seed in range(200))
    # as noisy as the difference: not told
    assert sum(uses_more(_days(noise=25, seed=seed), TODAY) is not None for seed in range(200)) <= 2


def test_what_is_not_known_is_not_judged() -> None:
    assert uses_more([], TODAY) is None
    assert uses_more(_days(1.5, count=18), TODAY) is None  # too few days before
    assert uses_more(_days(1.5), TODAY + timedelta(days=10)) is None  # an old meter
    assert uses_more(_days(1.5, colder=15), TODAY) is None  # colder than any day before
    sunny = [(day, difference, 1.0 + index % 3, kwh - 4 * (1.0 + index % 3)) for index, (day, difference, _, kwh) in enumerate(_days(1.4))]
    assert uses_more(sunny, TODAY) is not None


async def test_no_heat_is_told_once(hass: HomeAssistant, entry) -> None:  # type: ignore[no-untyped-def]
    coordinator = await _setup(hass, entry)
    set_climate(hass, BATH, 20.0, 23.0, "heating")
    now = dt_util.now()
    areas = [room["area_id"] for room in entry.options["rooms"]]
    stuck = {"start": now.isoformat(), "temp0": 18.0, "mark": 18.0, "seen": now.isoformat(), "mark_at": (now - timedelta(hours=3)).isoformat()}
    for area_id in areas:
        coordinator.learner.room(area_id).heating = dict(stuck)
    # the supply is hot: the heat reaches the house, so each room has its own fault
    assert _kinds(coordinator.calculate(now, learn=False)) == [("no_progress", None)] * 2
    set_plant(hass, supply=22.0, ret=21.0)
    data = coordinator.calculate(now, learn=False)
    assert _kinds(data) == [("no_heat", None)]
    coordinator.async_set_updated_data(data)
    await hass.async_block_till_done()
    assert hass.states.get(SENSOR).state == "1"
    text = _render(hass, HEALTH, entry)
    assert "- none of the heated rooms get warmer" in text and "None" not in text
    # one room gets warm: it is not the house
    coordinator.learner.room(areas[1]).heating = {}
    assert _kinds(coordinator.calculate(now, learn=False)) == [("no_progress", None)]


async def test_more_heat_on_the_dashboard(hass: HomeAssistant, entry, freezer) -> None:  # type: ignore[no-untyped-def]
    freezer.move_to("2026-02-20 11:00:00+00:00")
    coordinator = await _setup(hass, entry)
    for day, difference, _, kwh in _days(1.3):
        coordinator.learner.days.append({"date": day.isoformat(), "outdoor": 21.0 - difference, "indoor": 21.0, "samples": 288})
        coordinator.learner.meter_days[day.isoformat()] = kwh
    coordinator.async_set_updated_data(coordinator.calculate(dt_util.now(), learn=False))
    await hass.async_block_till_done()
    assert ("uses_more", None) in _kinds(coordinator.data)
    assert "- the house has used more heat" in _render(hass, HEALTH, entry)


def test_one_day_with_the_heat_of_an_outage_is_no_fault() -> None:
    days = [(day, difference, sun, kwh + 1 if index >= 53 else kwh) for index, (day, difference, sun, kwh) in enumerate(_days())]
    day, difference, sun, kwh = days[-3]
    days[-3] = (day, difference, sun, kwh * 3)
    assert uses_more(days, TODAY) is None
