"""Mould risk at the coldest surface of a room (pure maths, no Home Assistant).

Mould grows where the air at a surface stays humid, and the coldest surface of a room (an outer
corner, a window reveal, behind a wardrobe on an outer wall) is far more humid than the room:
the air carries the room's water vapour, but the surface is colder. Its temperature follows from
the temperature factor f_Rsi = (T_surface - T_out) / (T_in - T_out); 0.7 is the minimum building
codes ask of a corner (DIN 4108-2), so an older house with thermal bridges can be colder still.
The relative humidity there is the room's vapour pressure over the saturation pressure at the
surface temperature. Mould is judged on a mean over time (IEA Annex 14 and ISO 13788: 80 % at
the surface), so a shower or a meal does not count, a humid day does. A night setback is judged
the same way: the day's mean with the night in it stays below MOULD_LIMIT, and the night itself
below NIGHT_LIMIT (no near-condensation for hours).
"""
from __future__ import annotations

from dataclasses import dataclass
from math import exp, log

# temperature factor of the coldest surface: T_surface = T_out + factor * (T_in - T_out)
SURFACE_FACTOR = 0.7
# relative humidity at the surface: above MOULD_LIMIT (as a mean) mould can grow; above
# MOULD_WATCH it is close
MOULD_LIMIT = 80.0  # %
MOULD_WATCH = 70.0  # %
# the most the coldest surface may reach during a night setback
NIGHT_LIMIT = 90.0  # %
# K the night is taken colder than the evening's outdoor temperature without a forecast
EVENING_MARGIN = 3.0
# the mean is over about a day (an exponential mean with this time constant) and is used once it
# holds this many hours
MEAN_HOURS = 24.0
MIN_HOURS = 6.0
# a mean whose last sample is older than this is not the room's now (the sensor is gone); one
# older than MEAN_HOURS starts again
MAX_AGE_HOURS = 2.0

# Magnus formula over water (Alduchov and Eskridge 1996), within 0.4 % from -40 to 50 °C
_A, _B, _C = 610.94, 17.625, 243.04


def saturation_pressure(temperature: float) -> float:
    """Saturation vapour pressure of water in Pa at temperature (°C)."""
    return _A * exp(_B * temperature / (temperature + _C))


def dew_point(vapour_pressure: float) -> float:
    """The temperature (°C) at which vapour_pressure (Pa) is saturated."""
    a = log(vapour_pressure / _A)
    return _C * a / (_B - a)


def vapour_pressure(temperature: float, humidity: float) -> float:
    """Vapour pressure in Pa of air at temperature (°C) and relative humidity (%)."""
    return humidity / 100 * saturation_pressure(temperature)


def plausible_humidity(humidity: float | None) -> bool:
    """A relative humidity a sensor can read (0 and over 100 are faults)."""
    return humidity is not None and 0 < humidity <= 100


def surface_temperature(indoor: float, outdoor: float, factor: float = SURFACE_FACTOR) -> float:
    return outdoor + factor * (indoor - outdoor)


def surface_humidity(indoor: float, vapour: float, outdoor: float, factor: float = SURFACE_FACTOR) -> float:
    """Relative humidity (%) at the coldest surface of a room at indoor with vapour pressure vapour (Pa).

    At most 100: above it the water condenses on the surface.
    """
    return min(100 * vapour / saturation_pressure(surface_temperature(indoor, outdoor, factor)), 100.0)


def min_room_temperature(vapour: float, outdoor: float, limit: float = MOULD_LIMIT, factor: float = SURFACE_FACTOR) -> float:
    """The lowest room temperature (°C) that keeps its coldest surface at or below limit (%).

    With the room's vapour pressure unchanged: a room that cools at night keeps the water in its
    air, so its relative humidity rises (walls and furniture take up some of it as it does, which
    this leaves out: conservative).
    """
    surface = dew_point(vapour * 100 / limit)
    return outdoor + (surface - outdoor) / factor


def night_min_temperature(
    vapour: float,
    day_temperature: float,
    outdoor: float,
    night_hours: float,
    factor: float = SURFACE_FACTOR,
    limit: float = MOULD_LIMIT,
    night_limit: float = NIGHT_LIMIT,
) -> float:
    """The lowest night temperature of a room that keeps its coldest surface below the limits.

    The day's mean with the night in it at most limit (the rest of the day at day_temperature),
    the night itself at most night_limit; both at the night's outdoor temperature (colder than
    the day's; the caller makes the evening's reading colder by EVENING_MARGIN when there is no
    forecast) and with the night at its lowest all night (it cools down gradually): both
    conservative. A room already above the limit over the day gets a night above its day
    temperature, so no setback.
    """
    hours = min(max(night_hours, 0.5), MEAN_HOURS)
    day = surface_humidity(day_temperature, vapour, outdoor, factor)
    allowed = min((limit * MEAN_HOURS - day * (MEAN_HOURS - hours)) / hours, night_limit)
    # far over the limit already: a night at 1 % is far above any room temperature
    return min_room_temperature(vapour, outdoor, max(allowed, 1.0), factor)


@dataclass(frozen=True, slots=True)
class RoomMould:
    """The mould risk of one room."""

    surface_now: float | None  # % at the coldest surface now
    surface_mean: float | None  # % at the coldest surface over about a day
    level: str | None  # risk_level of the mean
    vapour: float | None  # Pa for the coming night: the day's mean, else now, else an older mean
    day_temperature: float | None  # °C of the room by day, with that vapour pressure
    day_outdoor: float | None = None  # °C outdoors over the day, with a mean


def room_mould(
    temperature: float | None,
    humidity: float | None,
    outdoor: float | None,
    window_open: bool,
    mean: tuple[float, float, float] | None,
    factor: float = SURFACE_FACTOR,
    older_mean: tuple[float, float, float] | None = None,
) -> RoomMould:
    """The room's risk now and over the day, and the air the coming night is judged with.

    mean: the day's (vapour pressure, room temperature, outdoor temperature), once it holds
    MIN_HOURS and is current. With a window open the air now is the outdoor air's. older_mean:
    the same up to a day old (a sensor away, a window open for hours): not the risk now, but the
    night is still judged with it rather than not at all.
    """
    vapour_now = surface_now = None
    # the room's water needs no outdoor temperature, only the humidity at its corners does
    if not window_open and temperature is not None and plausible_humidity(humidity):
        vapour_now = vapour_pressure(temperature, humidity)  # type: ignore[arg-type]
        if outdoor is not None:
            surface_now = round(surface_humidity(temperature, vapour_now, outdoor, factor), 1)
    surface_mean = None
    vapour = day_temperature = day_outdoor = None
    if mean is not None:
        vapour_mean, temperature_mean, outdoor_mean = mean
        surface_mean = round(surface_humidity(temperature_mean, vapour_mean, outdoor_mean, factor), 1)
        vapour, day_temperature, day_outdoor = vapour_mean, temperature_mean, outdoor_mean
    elif vapour_now is not None:
        vapour, day_temperature = vapour_now, temperature
    elif older_mean is not None:
        vapour, day_temperature, day_outdoor = older_mean
    return RoomMould(surface_now, surface_mean, risk_level(surface_mean), vapour, day_temperature, day_outdoor)


def risk_level(surface: float | None) -> str | None:
    """high: mould can grow, elevated: close to it, ok; None without a value."""
    if surface is None:
        return None
    if surface >= MOULD_LIMIT:
        return "high"
    if surface >= MOULD_WATCH:
        return "elevated"
    return "ok"
