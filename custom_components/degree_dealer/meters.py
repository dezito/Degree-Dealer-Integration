"""Meter data adapters: heat meters, per-day sensors and the utility's return tariff.

Dansk Fjernvarme (domain ``kmd_easy_energy``) covers many Danish district heating utilities
(KMD EasyEnergy, E|Forsyning, Verdo, Wattson, Webtools). It imports the heat used per day as a
long-term statistic (``kmd_easy_energy:energy_<entry id>``, one value per local day, re-imported
in full on every sync), publishes the latest day with a ``date`` attribute and the motivation
tariff with the year's return temperature. Other formats can be added here.
"""
from __future__ import annotations

from datetime import date, timedelta
import math
import re
from typing import Any

from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er

from .model import ReturnTariff

TO_KWH = {"Wh": 0.001, "kWh": 1.0, "MWh": 1000.0, "GJ": 277.778, "MJ": 0.277778}
# a fuel meter counts one of these; the kWh of heat of a unit is a setting (const.heat_per_unit)
FUEL_UNITS = ("m³", "L", "ft³", "CCF", "MCF", "gal", "kg")
# a district heating temperature outside this range is a missing value (utilities publish 0.0
# for an empty field)
PLAUSIBLE_TEMPERATURE = (5.0, 100.0)  # °C

DANSK_FJERNVARME = "kmd_easy_energy"
# the tariff is trusted while the meter data is this fresh: Dansk Fjernvarme rewrites its sensors
# from its cache every day, also when the sync fails, so the sensor's own time says nothing
TARIFF_MAX_DATA_AGE = timedelta(days=3)
# K the water cools over the year (supply - return) below which the tariff's supply is not believed
MIN_YEAR_COOLING = 5.0


def plausible_temperature(value: float | None) -> float | None:
    """The value, or None when it cannot be a real supply or return temperature."""
    if value is None or not PLAUSIBLE_TEMPERATURE[0] < value <= PLAUSIBLE_TEMPERATURE[1]:
        return None
    return value


def _float(value: Any) -> float | None:
    if value in (None, STATE_UNKNOWN, STATE_UNAVAILABLE):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def energy_factor(unit: str | None, per_unit: float | None) -> float | None:
    """kWh of heat from a unit of the meter; None: it cannot be read. per_unit: the kWh of heat a unit of fuel or a kWh of
    power gives, None for a meter that counts the heat itself."""
    if (known := TO_KWH.get(unit or "kWh")) is not None:
        return known * (per_unit or 1.0)
    return per_unit if unit in FUEL_UNITS else None


def _day(value: Any) -> str | None:
    if value is None:
        return None
    try:
        return date.fromisoformat(str(value)[:10]).isoformat()
    except ValueError:
        return None


def is_per_day_sensor(state: State | None) -> bool:
    """A sensor whose state is the heat of the day in its ``date`` attribute (not a meter reading)."""
    return (
        state is not None
        and state.attributes.get("state_class") != "total_increasing"
        and _day(state.attributes.get("date")) is not None
    )


def day_energy_kwh(state: State | None, per_unit: float | None = None) -> dict[str, float]:
    """{ISO date: kWh} from a per-day sensor (e.g. Dansk Fjernvarme's *energy, latest day*).

    0 kWh is how a day without data shows; no house uses no heat on a heating day.
    """
    if state is None or not is_per_day_sensor(state):
        return {}
    factor = energy_factor(state.attributes.get(ATTR_UNIT_OF_MEASUREMENT), per_unit)
    value = _float(state.state)
    day = _day(state.attributes.get("date"))
    if factor is None or value is None or value <= 0 or day is None:
        return {}
    return {day: value * factor}


def energy_statistic_id(hass: HomeAssistant, entity_id: str | None) -> str | None:
    """The daily energy statistic of the Dansk Fjernvarme entry the entity belongs to, if any.

    The caller must check that the statistic exists (the recorder's metadata).
    """
    if not entity_id or (entity := er.async_get(hass).async_get(entity_id)) is None:
        return None
    entry_id = entity.config_entry_id
    entry = hass.config_entries.async_get_entry(entry_id) if entry_id else None
    if entry is None or entry.domain != DANSK_FJERNVARME:
        return None
    return f"{DANSK_FJERNVARME}:energy_{re.sub(r'[^a-z0-9_]', '_', entry.entry_id.lower())}"


def return_tariff(state: State | None) -> ReturnTariff | None:
    """The tariff from Dansk Fjernvarme's *motivation tariff* sensor.

    None when it is missing, not based on the year's return or implausible: then the caller
    must charge the whole rise. The caller checks that the data behind it is fresh.
    """
    if state is None:
        return None
    attributes = state.attributes
    if attributes.get("return_temp_basis") != "annual":
        return None
    annual = plausible_temperature(_float(attributes.get("annual_return_temp")))
    penalty = plausible_temperature(_float(attributes.get("penalty_temp")))
    rate = _float(attributes.get("motivation_penalty_dkk_per_kwh_per_k"))
    forward = plausible_temperature(_float(attributes.get("forward_temp")))
    # a rate of 0 would make every setback free (utilities publish 0.0 for empty fields), and a
    # supply hardly above the year's return would give the most favourable volume factor
    if annual is None or penalty is None or rate is None or rate <= 0 or forward is None:
        return None
    if forward - annual < MIN_YEAR_COOLING:
        return None
    bonus_temperature, bonus_rate = None, 0.0
    if attributes.get("motivation_bonus") is True:
        # a bonus that cannot be read would make losing it look free
        bonus_temperature = plausible_temperature(_float(attributes.get("bonus_temp")))
        bonus_rate = _float(attributes.get("motivation_bonus_dkk_per_kwh_per_k")) or 0.0
        if bonus_temperature is None or bonus_rate <= 0 or bonus_temperature > penalty:
            return None
    return ReturnTariff(annual, penalty, rate, bonus_temperature, bonus_rate, forward)
