"""Pure logic: does a chosen house sensor (supply, return or outdoor temperature, or the heat meter) give no value?

The coordinator raises an information-only repair for it after a wait (coordinator._update_house_sensor_issues).
Nothing is controlled by it.

"Gone" means the house gets no value from the sensor:
- no state (removed, renamed or disabled), unavailable or unknown, or a state that is no finite number (nan and inf
  are no value, as in coordinator._number; for an outdoor sensor a working weather entity takes over);
- for a temperature (supply, return, outdoor, a room's sensor, the supply reference, the return limit) a unit that is no
  temperature (W, %, …; see temperature_units);
- for the heat meter also a unit that cannot be read (energy_factor is None: a fuel meter without heat per unit).

Not judged here: a steady value (a constant reading can be real; a sensor that keeps its last value and stops
reporting is not detected).
"""

from __future__ import annotations

import math
from datetime import timedelta

from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import State

from .meters import energy_factor
from .temperature_units import temperature_unit

TEMPERATURE_KINDS = ("supply", "return", "outdoor", "room", "reference", "limit")
GONE = "gone"
GONE_AFTER = timedelta(hours=2)  # a temperature: restarts and short outages of other integrations pass within this
METER_GONE_AFTER = timedelta(hours=36)  # a per-day meter gives one value a day, not always at the same time


def gone_after(kind: str) -> timedelta:
    """How long a sensor of this kind may give no value before it is a repair."""
    return METER_GONE_AFTER if kind == "meter" else GONE_AFTER


def _number(value: str) -> float | None:
    """The state as a finite number (coordinator._number reads it the same way), else None."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def fault(kind: str, state: State | None, *, per_unit: float | None = None, weather: bool = False) -> str | None:
    """GONE, or None when the sensor gives values.

    per_unit: the meter's kWh per unit (None for a meter that counts heat itself).
    weather: the weather entity gives an outdoor temperature now. It replaces an outdoor sensor that gives no
    value (the house falls back to it).
    """
    value = None if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN) else _number(state.state)
    if value is not None and kind in TEMPERATURE_KINDS and temperature_unit(state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)) is None:
        value = None  # a number in a unit that is no temperature (W, %, …) is no temperature
    if value is None:
        return None if kind == "outdoor" and weather else GONE
    if kind == "meter":
        unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
        if energy_factor(unit if isinstance(unit, str) else None, per_unit) is None:
            return GONE
    return None
