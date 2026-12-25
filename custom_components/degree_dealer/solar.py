"""Pure maths: the sun on the house, from a solar power or irradiance sensor or from where the
sun is and how cloudy the weather says it is.

Without a sensor the sunshine is worked out: the global horizontal irradiance of a clear sky at
the sun's elevation (Haurwitz), less what the cloud cover of the weather entity takes away
(Kasten and Czeplak). Either is only a measure of how sunny a day was: the heat loss fit learns
how much of it reaches the rooms through the windows.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta


def sun_elevation(moment: datetime, latitude: float, longitude: float) -> float:
    """The sun's elevation above the horizon in degrees (NOAA's approximation, within about 1°)."""
    utc = moment.astimezone(UTC)
    hours = utc.hour + utc.minute / 60 + utc.second / 3600
    day = utc.timetuple().tm_yday
    year = 2 * math.pi / (366 if utc.year % 4 == 0 and (utc.year % 100 != 0 or utc.year % 400 == 0) else 365)
    gamma = year * (day - 1 + (hours - 12) / 24)
    equation_of_time = 229.18 * (
        0.000075
        + 0.001868 * math.cos(gamma)
        - 0.032077 * math.sin(gamma)
        - 0.014615 * math.cos(2 * gamma)
        - 0.040849 * math.sin(2 * gamma)
    )
    declination = (
        0.006918
        - 0.399912 * math.cos(gamma)
        + 0.070257 * math.sin(gamma)
        - 0.006758 * math.cos(2 * gamma)
        + 0.000907 * math.sin(2 * gamma)
        - 0.002697 * math.cos(3 * gamma)
        + 0.00148 * math.sin(3 * gamma)
    )
    solar_minutes = hours * 60 + equation_of_time + 4 * longitude
    hour_angle = math.radians(solar_minutes / 4 - 180)
    lat = math.radians(latitude)
    sine = math.sin(lat) * math.sin(declination) + math.cos(lat) * math.cos(declination) * math.cos(hour_angle)
    return math.degrees(math.asin(max(-1.0, min(1.0, sine))))


def clear_sky_irradiance(elevation: float) -> float:
    """W/m² on a horizontal surface under a clear sky (Haurwitz); 0 with the sun below the horizon."""
    sine = math.sin(math.radians(elevation))
    if sine <= 0:
        return 0.0
    return 1098.0 * sine * math.exp(-0.057 / sine)


def irradiance(moment: datetime, latitude: float, longitude: float, cloud_coverage: float | None) -> float | None:
    """W/m² of sun now, from the cloud cover in % (the weather entity's cloud_coverage); None without one."""
    if cloud_coverage is None or not math.isfinite(cloud_coverage):
        return None
    cloud = min(max(cloud_coverage, 0.0), 100.0) / 100
    return clear_sky_irradiance(sun_elevation(moment, latitude, longitude)) * (1 - 0.75 * cloud**3.4)


SAMPLE = timedelta(minutes=5)

# a solar power or irradiance sensor that stands still for an hour of daylight has stopped (an
# integration that hangs, an inverter that keeps its last value): a real one changes within
# minutes, with each cloud and as the sun moves
SENSOR_STUCK = timedelta(hours=1)
# the cloud cover may stay at 100 % all day, but the weather around it changes: a weather entity
# not updated for three hours has stopped (Met.no updates hourly, a quiet night skips one or two)
WEATHER_STALE = timedelta(hours=3)


def stuck(since: datetime, now: datetime, limit: timedelta, latitude: float, longitude: float) -> bool:
    """Whether a value unchanged since `since` has stood still for at least `limit` of daylight.

    The sun must have been up `limit` ago: a value kept through the night (0 W, an inverter that
    slept) only counts as stuck an hour into the day.
    """
    return now - since >= limit and sun_elevation(now - limit, latitude, longitude) > 0


def clear_sky_sum(start: datetime, end: datetime, latitude: float, longitude: float) -> float:
    """The clear-sky W/m² summed over the 5 minute samples from start to end (a local day: give
    its start and the next day's, so a day of a clock change has its 23 or 25 hours).

    A day's samples with a value must hold most of it: a gap at noon misses far more sun than one
    at sunrise, when an inverter that slept wakes up.
    """
    total = 0.0
    moment = start.astimezone(UTC)
    stop = end.astimezone(UTC)
    while moment < stop:
        total += clear_sky_irradiance(sun_elevation(moment, latitude, longitude))
        moment += SAMPLE
    return total


# what a sensor's unit is worth in W (solar power) or W/m² (irradiance)
POWER_UNITS = {"W": 1.0, "kW": 1000.0, "MW": 1_000_000.0}
IRRADIANCE_UNITS = {"W/m²": 1.0, "W/m2": 1.0, "kW/m²": 1000.0, "kW/m2": 1000.0}


def sensor_sunshine(value: float | None, unit: str | None) -> tuple[float | None, str | None]:
    """(W or W/m², "power" or "irradiance") from a solar power or irradiance sensor.

    None for a missing value or a unit that is neither; a negative value (an inverter that counts
    its own use) is no sun.
    """
    if unit in POWER_UNITS:
        kind, factor = "power", POWER_UNITS[unit]
    elif unit in IRRADIANCE_UNITS:
        kind, factor = "irradiance", IRRADIANCE_UNITS[unit]
    else:
        return None, None
    if value is None or not math.isfinite(value):
        return None, kind
    return max(value, 0.0) * factor, kind
