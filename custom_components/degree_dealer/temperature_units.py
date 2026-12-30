"""Which unit of a sensor or weather entity is a temperature, and in which unit it is.

A sensor that is not a temperature (its unit is W, %, …) gives no temperature: its number must not be read as °C.
A value without a unit is taken as the given default (°C for a sensor, as before units were read; none for a
weather entity's forecast).

The spellings accepted are compared without case, spaces and the Unicode compatibility forms (℃ is °C). "C" means
Celsius, not the coulomb (a sensor in coulomb is no temperature). "F" and "K" are accepted as Fahrenheit and
kelvin, for a sensor that says so.
"""

from __future__ import annotations

import unicodedata
from typing import Any

from homeassistant.const import UnitOfTemperature

CELSIUS = UnitOfTemperature.CELSIUS
FAHRENHEIT = UnitOfTemperature.FAHRENHEIT
KELVIN = UnitOfTemperature.KELVIN

_SPELLINGS = {
    "°c": CELSIUS,
    "c": CELSIUS,
    "degc": CELSIUS,
    "celsius": CELSIUS,
    "°f": FAHRENHEIT,
    "f": FAHRENHEIT,
    "degf": FAHRENHEIT,
    "fahrenheit": FAHRENHEIT,
    "k": KELVIN,
    "kelvin": KELVIN,
}


def temperature_unit(unit: Any, *, missing: str | None = CELSIUS) -> str | None:
    """The temperature unit (°C, °F or K) a unit string means, else None.

    missing: the result for no unit (None or an empty string). None there means: no temperature.
    """
    if unit is None:
        return missing
    if not isinstance(unit, str):
        return None
    # the degree signs of other keyboards (º U+00BA, ˚ U+02DA) first: NFKC would turn º into a plain o
    unit = unit.replace("º", "°").replace("˚", "°")
    key = "".join(unicodedata.normalize("NFKC", unit).split()).casefold()
    if not key:
        return missing
    return _SPELLINGS.get(key)
