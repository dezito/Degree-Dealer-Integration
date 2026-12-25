"""Pure maths: the sun on the house, from where the sun is and how cloudy the weather says it is.

There is no sun sensor in most homes, so the sunshine is worked out: the global horizontal
irradiance of a clear sky at the sun's elevation (Haurwitz), less what the cloud cover of the
weather entity takes away (Kasten and Czeplak). It is only a measure of how sunny a day was: the
heat loss fit learns how much of it reaches the rooms through the windows.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime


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
    """W/m² of sun now, from the cloud cover in % (the weather entity's cloud_coverage).

    None without a cloud cover, also at night: a day must have it all day to say how sunny it was.
    """
    if cloud_coverage is None or not math.isfinite(cloud_coverage):
        return None
    cloud = min(max(cloud_coverage, 0.0), 100.0) / 100
    return clear_sky_irradiance(sun_elevation(moment, latitude, longitude)) * (1 - 0.75 * cloud**3.4)
