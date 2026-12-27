"""An open window: when it has done its work."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from homeassistant.util import dt as dt_util

from custom_components.degree_dealer.open_window import OpenWindow, follow

T0 = datetime(2026, 1, 10, 8, 0, tzinfo=dt_util.UTC)


def _aired_after(outdoor: float | None, temperature=lambda m: 21.0, water=lambda m: None) -> int | None:  # type: ignore[no-untyped-def]
    state = None
    for minute in range(0, 61, 5):
        state = follow(state, T0 + timedelta(minutes=minute), T0, temperature(minute), water(minute), outdoor)
        if state is not None and state.aired:
            return minute
    return None


@pytest.mark.parametrize(("outdoor", "minutes"), [(-10.0, 10), (0.0, 10), (7.5, 20), (14.0, 30), (None, 30), (15.0, None), (25.0, None)])
def test_without_humidity_the_outdoor_temperature_decides(outdoor: float | None, minutes: int | None) -> None:
    assert _aired_after(outdoor) == minutes


def test_a_room_that_gets_cold_is_enough() -> None:
    assert _aired_after(12.0, temperature=lambda m: 21.0 - 0.3 * m) == 10


def test_air_that_still_dries_goes_on_at_most_half_an_hour() -> None:
    assert _aired_after(0.0, water=lambda m: 12.0 - 0.1 * m) == 30
    # dry after 10 minutes, seen once 10 minutes have passed without more
    assert _aired_after(0.0, water=lambda m: max(12.0 - 0.4 * m, 8.0)) == 20
    # a humidity that hardly moves tells nothing
    assert _aired_after(0.0, water=lambda m: 8.0) == 10


def test_it_stays_so_until_the_window_is_closed() -> None:
    state = OpenWindow(T0, aired=True)
    assert follow(state, T0 + timedelta(minutes=5), T0, 21.0, None, 20.0).aired  # type: ignore[union-attr]
    assert follow(state, T0 + timedelta(minutes=5), None, 21.0, None, 0.0) is None


def test_a_sensor_that_drops_out_is_no_fall() -> None:
    state = follow(None, T0, T0, 21.0, 10.0, 10.0, ("sensor.a", "sensor.b"))
    state = follow(state, T0 + timedelta(minutes=5), T0, 17.0, 7.0, 10.0, ("sensor.a",))
    assert state is not None and not state.aired and state.warmest == 17.0
