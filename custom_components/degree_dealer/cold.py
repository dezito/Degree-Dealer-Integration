"""Cold snap: a cold spell holds the night's setback back, and the away periods are not lowered as far.

Pure logic. A cold spell is coming when the fresh hourly forecast has a temperature at or below the
limit within the next 24 hours, or when the outdoor temperature is at or below it now. It is switched
on and off with a hysteresis, so that a forecast moving around the limit does not change the targets
back and forth. Off by default: it costs some of the saving, because the house is kept warmer.
"""
from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta

# the spell ends only once the coldest reading is this much above the limit (K)
COLD_HYSTERESIS = 1.0
# the forecast is looked at this far ahead (the next 24 hours from the current hour)
COLD_HORIZON = timedelta(hours=24)


def coldest_forecast(forecast: Iterable[tuple[datetime, float]], now: datetime) -> float | None:
    """The lowest forecast temperature (°C) from the current hour for the next 24 hours; None without one.

    forecast: (start of the hour, temperature) pairs (coordinator.parse_forecast). The hours are
    compared as points in time, so a clock change does not move them.
    """
    start = now.replace(minute=0, second=0, microsecond=0)
    end = now + COLD_HORIZON
    values = [temperature for when, temperature in forecast if start <= when < end]
    return min(values) if values else None


def cold_spell(was_on: bool, limit: float, readings: Iterable[float | None]) -> bool:
    """Whether a cold spell is on now. readings: the coldest forecast and the outdoor temperature now (None: not known).

    Without any reading there is no cold spell: the setback is then as without the option. While the
    spell is on it lasts until the coldest reading is COLD_HYSTERESIS above the limit.
    """
    known = [reading for reading in readings if reading is not None]
    if not known:
        return False
    return min(known) <= limit + (COLD_HYSTERESIS if was_on else 0.0)
