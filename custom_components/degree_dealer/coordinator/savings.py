"""What the heat costs: the return tariff, the year's costs and projection, and what the lower temperatures save."""
from __future__ import annotations

from dataclasses import asdict, replace
from datetime import date, datetime, timedelta
from statistics import median
from typing import Any

from ..const import (
    CONF_ACONTO_PER_MONTH,
    CONF_FIXED_CHARGES_PER_YEAR,
    CONF_HEAT_SOURCE,
    CONF_METER_LAG,
    CONF_RETURN_PENALTY,
    CONF_ROOMS,
    CONF_RETURN_TARIFF,
    RECOVERY_LOSS,
    SOURCE_DISTRICT,
    heat_price,
    ROOM_AREA,
    ROOM_CLIMATES,
    ROOM_HEATER,
    ROOM_TEMPERATURES,
)
from ..earlier import assumed_day
from ..learning import HEATER_SHARE_MAX, HEATING_LIMIT, whole_day
from ..savings import SLOW_TIME_CONSTANT, metered, rough_day, saved_days, summary
from ..meters import TARIFF_MAX_DATA_AGE, return_tariff
from ..model import HeatLossFit, ReturnTariff, SetbackInputs, project_year_kwh, return_by_month, tariff_charge
from .models import DegreeDealerData
from .data import _plain, _sun_source

WARM_DAYS_MIN = 5  # days without heating that show what the hot water uses


def _same_day_last_year(day: date) -> date:
    """The same calendar day last year (28 February for a 29 February)."""
    try:
        return day.replace(year=day.year - 1)
    except ValueError:
        return day.replace(year=day.year - 1, day=28)


class CoordinatorSavings:
    """The costs and the savings."""

    def _return_excess(self, data: DegreeDealerData, now: datetime) -> None:
        """Return above target and the tariff the setback economics are charged with.

        The tariff is settled on the year's return, so the measured return of this moment is
        only used for the sensor when the tariff is missing.
        """
        options = self.options
        learner = self.learner
        meter_days = learner.meter_days
        today = now.date().isoformat()
        if entity_id := options.get(CONF_RETURN_TARIFF):
            data.tariff = return_tariff(self.hass.states.get(entity_id))
            # its rates are remembered also when the data behind it is old: the fallback charges
            # the whole rise at the higher of them and the configured rate
            if data.tariff is not None:
                learner.last_tariff = asdict(data.tariff)
            # Dansk Fjernvarme rewrites the sensor from its cache also when its sync fails: the
            # newest day of heat (not a future one) tells whether the year's return is still current
            newest = max((day for day in meter_days if day <= today), default=None)
            if newest is None or newest < (now.date() - TARIFF_MAX_DATA_AGE).isoformat():
                data.tariff = None
        else:
            learner.last_tariff = None
        year = str(now.year)
        year_kwh = sum(value for day, value in meter_days.items() if day.startswith(year) and day <= today)
        data.year_kwh = year_kwh if year_kwh > 0 else None
        # the last day year_kwh holds: the projection predicts the days after it (meter lag, today)
        data.year_kwh_until = max((day for day in meter_days if day.startswith(year) and day <= today), default=None)
        if data.tariff is not None:
            data.return_excess = round(data.tariff.annual_return - data.tariff.penalty_temperature, 1)
            data.return_excess_basis = "annual"
        elif data.return_temperature is not None and data.return_target is not None:
            data.return_excess = round(data.return_temperature - data.return_target, 1)
            data.return_excess_basis = "measured"
        # the plant's return by month: the learnt days' mean return, weighted by the meter's kWh of the day
        data.return_months = return_by_month(
            [
                (date.fromisoformat(day["date"]), day["return"], meter_days[day["date"]])
                for day in learner.days
                if isinstance(day.get("return"), int | float) and day["date"] in meter_days
            ]
        )

    def _savings(self, data: DegreeDealerData, now: datetime, tariff: ReturnTariff | None, year_kwh: float | None) -> None:
        """The metered days, and what they would have cost with the house at its day temperature all the time
        (savings.py), with the heat loss coefficient, the prices and the tariff in use now."""
        options, learner = self.options, self.learner
        price, lag = heat_price(options), int(options[CONF_METER_LAG])
        self.saving_days = (price, [])
        inputs = SetbackInputs(
            comfort=0.0,
            outdoor=0.0,
            hours=0.0,
            ua=data.ua or 0.0,
            time_constant=data.time_constant or 0.0,
            heat_up_rate=0.0,
            heat_price=price,
            recovery_loss=RECOVERY_LOSS.get(options[CONF_HEAT_SOURCE], 0.0),
            return_penalty=float(options[CONF_RETURN_PENALTY]),
            recovery_return_rise=data.return_rise or 0.0,
            min_room_temperature=0.0,
            tariff=tariff,
            year_kwh=year_kwh,
        )
        missing = "return_tariff" in data.setback_missing
        saved = [] if data.ua is None else saved_days(learner.lowering_days(lag), data.ua, data.time_constant, price, inputs, missing)
        records = {date.fromisoformat(day["date"]): day for day in learner.days}
        outdoor = {day: value for day, record in records.items() if (value := _plain(record.get("outdoor"))) is not None}
        if not (days := metered(learner.metered_days(lag), saved, outdoor)):
            return
        warm = [day.kwh for day in days if day.outdoor is not None and day.outdoor >= HEATING_LIMIT]
        base = max(data.heat_loss.base_kwh_per_day, 0.0) if data.heat_loss else median(warm) if len(warm) >= WARM_DAYS_MIN else None
        # what the thermostats do by themselves says nothing of a day under Degree Dealer's control that was not recorded
        measured = min((day for day, record in records.items() if "lowered" in record and not record.get("estimated")), default=None)
        usual_rooms, shown = self._usual_rooms(data.time_constant), []
        for item in days:
            record, usual = records.get(item.day, {}), None
            # a day of part samples, or one watched by a version that did not know the lowering, stays unknown
            unwatched = not record.get("samples") or record.get("source") == "statistics"
            if usual_rooms is not None and item.outdoor is not None and item.outdoor < HEATING_LIMIT and (measured is None or item.day < measured) and unwatched:
                usual = self._usual_day(item.day, item.outdoor, usual_rooms)
            setpoint, drop = _plain(record.get("setpoint_mean")), _plain(record.get("setpoint_drop"))
            guessed = setpoint is None
            if setpoint is not None:
                drop = drop or 0.0
            elif usual is not None:
                # the hourly temperatures may show that the rooms were not lowered that night
                kept = record.get("lowered") == 0
                setpoint, drop = (usual["setpoint_day"], 0.0) if kept else (usual["setpoint_mean"], usual["setpoint_drop"])
            lowering = record if "lowered" in record else usual
            if (
                item.saved_kwh is None
                and lowering is not None
                and item.outdoor is not None
                and item.outdoor < HEATING_LIMIT
                and (record.get("heater") or 0.0) <= HEATER_SHARE_MAX
                and ("lowered" not in record or whole_day(record))
            ):
                indoor = _plain(record.get("indoor"))
                if indoor is None and usual is not None:
                    indoor = usual["setpoint_mean"]
                if indoor is not None:
                    item = rough_day(item.day, item.kwh, item.outdoor, indoor, lowering, data.ua, base, data.time_constant, price, inputs, missing) or item
            shown.append(replace(item, setpoint_mean=setpoint, setpoint_drop=drop, setpoint_assumed=guessed and setpoint is not None))
        self.saving_days = (price, shown)
        data.savings = summary(shown, price, now.date())

    def _usual_rooms(self, time_constant: float | None) -> tuple[dict[str, float], dict[str, Any], dict[str, float]] | None:
        """How the rooms cool, and the setbacks and evening setpoints their thermostats had by themselves."""
        learner = self.learner
        # without the levels (learnt by an earlier version): the day temperature of the rooms that are lowered
        levels = {area: median(night[2] for night in usual.values()) for area, usual in learner.own_setbacks.items() if usual} | learner.own_levels
        if not levels:
            return None
        rooms = [room for room in self.options[CONF_ROOMS] if room.get(ROOM_CLIMATES) or room.get(ROOM_TEMPERATURES)]
        house = time_constant or SLOW_TIME_CONSTANT
        constants = {room[ROOM_AREA]: float(round(learner.room(room[ROOM_AREA]).time_constant or house)) for room in rooms}
        # when an extra heat source ran is not known
        setbacks = {room[ROOM_AREA]: learner.own_setbacks.get(room[ROOM_AREA]) or {} for room in rooms if not room.get(ROOM_HEATER)}
        known = (constants, setbacks, levels)
        if self._usual_known != known:
            self._usual_known, self._usual_days = known, {}
        return known

    def _usual_day(self, day: date, outdoor: float, usual: tuple[dict[str, float], dict[str, Any], dict[str, float]]) -> dict[str, float] | None:
        """The day with the setback the thermostats had by themselves (earlier.assumed_day), worked out once."""
        constants, setbacks, levels = usual
        key = (day, round(outdoor, 1))
        if key not in self._usual_days:
            self._usual_days[key] = assumed_day(day, outdoor, list(constants), setbacks, levels, constants)
        return self._usual_days[key]

    def _year_costs(self, data: DegreeDealerData, now: datetime) -> None:
        """The year's cost so far, its projection to the year's end and the aconto settlement.

        Money is rounded to 2 decimals, the projected kWh to whole kWh. The tariff's charge is
        taken only from the tariff in use (data.tariff: a stale one gives None), so a missing
        tariff never makes the year look cheaper. The projection needs the year's heat so far,
        the heat loss fit in use and last year's weather for the days left (see _rest_of_year).
        """
        options = self.options
        price = heat_price(options)
        # only district heating has a return tariff that can be missing
        tariff_known = data.tariff is not None or options[CONF_HEAT_SOURCE] != SOURCE_DISTRICT
        tariff, year_kwh = data.tariff, data.year_kwh
        if year_kwh is not None:
            data.year_heat_cost = round(year_kwh * price, 2)
        if tariff is not None and year_kwh is not None:
            data.year_tariff_cost = round(tariff_charge(tariff, year_kwh), 2)
        fit, sun_source = self._projection_fit(data)
        projected = None
        if fit is not None and year_kwh is not None:
            start = date.fromisoformat(data.year_kwh_until) + timedelta(days=1) if data.year_kwh_until else date(now.year, 1, 1)
            projected = project_year_kwh(year_kwh, self._rest_of_year(now, sun_source, start), fit)
        if projected is not None:
            data.year_projected_kwh = round(projected)
        projected_cost = None
        if projected is not None and tariff_known:
            fixed = float(options[CONF_FIXED_CHARGES_PER_YEAR])
            projected_cost = projected * price + (tariff_charge(tariff, projected) if tariff is not None else 0.0) + fixed
            data.year_projected_cost = round(projected_cost, 2)
        aconto = float(options[CONF_ACONTO_PER_MONTH])
        if aconto > 0:
            # the months of the calendar year begun so far, in local time (now)
            data.aconto_paid = round(aconto * now.month, 2)
            data.aconto_year = round(12 * aconto, 2)
            # the aconto covers the fixed charges too: without them the settlement would look too good
            if projected_cost is not None and float(options[CONF_FIXED_CHARGES_PER_YEAR]) > 0:
                data.settlement = round(data.aconto_year - projected_cost, 2)

    def _projection_fit(self, data: DegreeDealerData) -> tuple[HeatLossFit | None, str | None]:
        """The heat loss fit the year is projected with, and the sun's source for a fit with the sun.

        The coefficient in use: the learnt one, the learnt one with the sun, or the manual one with
        the learnt base load. None without a fit (the base load is needed too).
        """
        if data.ua_source == "manual":
            if data.heat_loss is None or data.ua is None:
                return None, None
            manual = HeatLossFit(
                ua=data.ua, base_kwh_per_day=data.heat_loss.base_kwh_per_day, days=data.heat_loss.days, r2=data.heat_loss.r2
            )
            return manual, None
        if data.ua_source == "learnt_sun" and data.heat_loss_sun is not None:
            return data.heat_loss_sun, _sun_source(self.options)
        if data.ua_source == "learnt" and data.heat_loss is not None:
            return data.heat_loss, None
        return None, None

    def _rest_of_year(
        self, now: datetime, sun_source: str | None, start: date | None = None
    ) -> list[tuple[float | None, float | None, float | None]]:
        """The days of the calendar year from start (default: after today; the day after the newest
        meter day, so the meter's lag and today are predicted too) to its end, each as last year's (outdoor mean, indoor mean,
        sun in kWh/m²) of the same date (a 29 February is 28 February last year). A value the learnt
        days do not have is None; the sun only from the same source as the fit's (sun_source)."""
        by_date = {day["date"]: day for day in self.learner.days}
        day = start or now.date() + timedelta(days=1)
        rows: list[tuple[float | None, float | None, float | None]] = []
        while day.year == now.year:
            last = _same_day_last_year(day)
            record = by_date.get(last.isoformat(), {})
            # the day's sun as heat_loss_sun_days reads it: kWh/m², of the source the fit uses only
            sun = _plain(record.get("sun"))
            same_source = sun_source is not None and record.get("sun_source") == sun_source
            sun_kwh = sun * 24 / 1000 if same_source and sun is not None and sun >= 0 else None
            rows.append((_plain(record.get("outdoor")), _plain(record.get("indoor")), sun_kwh))
            day += timedelta(days=1)
        return rows
