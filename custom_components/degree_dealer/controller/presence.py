"""Who is home: presence, holiday, days off and the learnt return."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT, UnitOfLength
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import DistanceConverter

from ..const import (
    CONF_DAY_OFF_PLAN,
    CONF_DISTANCE,
    CONF_HOLIDAY_TEMPERATURE,
    CONF_HOME_DISTANCE,
    CONF_LEARN_RETURN,
    CONF_WORKDAY,
    ROOM_AREA,
    ROOM_PRESENCE,
    WEEKDAYS,
    presence_entities,
)
from ..control import (
    ARRIVAL_GRACE,
    HOLIDAY_LEAD_MAX,
    MODE_AUTO,
    MODE_AWAY,
    MODE_HOLIDAY,
    RoomControl,
    is_away,
    presence_state,
)
from ..model import in_window, recovery_lead
from ..returns import Absences
from ..weekly import PREHEAT_MAX, HousePlan, level_at, plan_date
from .rooms import controlled_rooms

if TYPE_CHECKING:
    from ..coordinator import DegreeDealerData

# nobody back this long after the usual time: the away temperature again
RETURN_GRACE = timedelta(hours=1)
DEFAULT_COMFORT = 21.0  # °C, only for the lead of a holiday's end


class ControllerPresence:
    """Whether the house and its rooms are in use, and when somebody is back."""

    def room_is_away(self, area_id: str) -> bool:
        """Under control and at the away temperature because nobody uses the room."""
        if not self.enabled or all(config[ROOM_AREA] != area_id for config in controlled_rooms(self.coordinator.options)):
            return False
        return (room := self.room(area_id)).enabled and self._room_away(room)

    def _update_days_off(self, now: datetime) -> None:
        """Today is a day off when the workday sensor says so: it follows the weekend's plan. Remembered
        for the night after it, when the sensor speaks of the next day."""
        today = now.date()
        state = self.hass.states.get(self.coordinator.options.get(CONF_WORKDAY) or "")
        if state is not None and state.state == "off" and today.weekday() < 5:
            self.days_off.add(today)
        elif state is None or state.state == "on":
            self.days_off.discard(today)
        self.days_off = {day for day in self.days_off if today - day <= timedelta(days=1)}

    def special_days(self) -> dict[date, int]:
        """The days that follow another weekday's plan."""
        index = WEEKDAYS.index(self.coordinator.options[CONF_DAY_OFF_PLAN])
        return {day: index for day in self.days_off}

    def _distance(self) -> float | None:
        """How far away the nearest person is, in km."""
        state = self.hass.states.get(self.coordinator.options.get(CONF_DISTANCE) or "")
        try:
            value = float(state.state)  # type: ignore[union-attr]
            unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)  # type: ignore[union-attr]
            distance = DistanceConverter.convert(value, unit, UnitOfLength.KILOMETERS)
        except (AttributeError, TypeError, ValueError, HomeAssistantError):
            return None
        return distance if 0 <= distance < 50000 else None

    def _presence_of(self, entity_ids: list[str]) -> tuple[list[bool | None], datetime | None]:
        """Whether each presence entity says away (None: no answer), and the newest change of those that answer."""
        states = [self.hass.states.get(entity_id) for entity_id in entity_ids]
        flags = [is_away(state.entity_id, state.state) if state is not None else None for state in states]
        changed = max((state.last_changed for state in states if state is not None), default=None)
        return flags, changed

    def _update_presence(self, now: datetime) -> None:
        # no answer for hours must not keep a house cold that somebody has come home to (presence_state)
        flags, changed = self._presence_of(presence_entities(self.coordinator.options))
        self.away, self._silent_since, home = presence_state(self.away, self._silent_since, flags, changed, now)
        if self.coordinator.options[CONF_LEARN_RETURN]:
            self.absences.update(now, self.away, changed, home, self._silent_since is None)
        else:
            self.absences = Absences()  # switched off: forgotten
        if home:
            self.home_until = None
        if self.home_until is not None and now >= self.home_until:
            self.home_until = None
        if self.away and self.mode == MODE_AUTO:
            self.approach.update(now, self._distance(), float(self.coordinator.options[CONF_HOME_DISTANCE]))
        else:
            self.approach.reset()

    def _update_room_presence(self, now: datetime, config: dict[str, Any], room: RoomControl) -> None:
        """Whether the room's own presence entities say nobody is in it (the same rule as the house's). With none
        chosen the room is as it was before this existed."""
        entity_ids = list(config.get(ROOM_PRESENCE) or [])
        flags, changed = self._presence_of(entity_ids)
        silent_since = dt_util.parse_datetime(room.room_silent_since or "")
        room.room_away, silent_since, _ = presence_state(room.room_away, silent_since, flags, changed, now)
        room.room_silent_since = silent_since.isoformat() if silent_since is not None else None

    def _room_away(self, room: RoomControl) -> bool:
        """The room is away while its presence entities say nobody is in it. Only in automatic mode, and only
        when the house is not away, not arriving after a holiday and not on its way home (approach): those
        are the house's own rules. Home mode holds the room as it is. A person coming home heats the room at once."""
        return room.room_away and self.mode == MODE_AUTO and not self.away and self.home_until is None and self.approach.since is None

    def _update_holiday(self, now: datetime, data: DegreeDealerData) -> None:
        """End the holiday early enough for the house to be warm when it ends."""
        if self.mode != MODE_HOLIDAY or self.holiday_end is None:
            return
        lead = self.holiday_lead(data)
        if now >= self.holiday_end - timedelta(hours=lead):
            self.mode, self.home_until, self.holiday_end = MODE_AUTO, self.holiday_end + ARRIVAL_GRACE, None

    def _heat_up_lead(self, data: DegreeDealerData, kept: float, longest: float) -> float:
        """The hours the coldest room needs to its day temperature. kept: °C of a room without a measurement."""
        depth = 0.0
        for config in controlled_rooms(self.coordinator.options):
            comfort = self.room(config[ROOM_AREA]).comfort or DEFAULT_COMFORT
            reading = self._readings.get(config[ROOM_AREA])
            if not self.room(config[ROOM_AREA]).enabled or (reading is not None and (reading.heating_off or reading.opening_on)):
                continue  # it is not heated: however cold it is, the others need no longer for it
            measured = reading.temperature if reading is not None else None
            depth = max(depth, comfort - (measured if measured is not None else kept))
        rate = data.heat_up_rate or 1.0
        return min(depth / rate + recovery_lead(data.dead_time), longest) if depth > 0 else 0.0

    def _update_return(self, now: datetime, data: DegreeDealerData, house: HousePlan) -> None:
        """Heat up for the time somebody is usually back (returns.py). Once begun it goes on until RETURN_GRACE after it:
        a room that gets warmer needs less time, which must not stop it again."""
        since, begun = self.absences.since, self.absences.heated_for
        self.expected_return = self.absences.heated_for = None
        if not self.away or self.mode != MODE_AUTO or since is None or (expected := self.absences.expected(now)) is None:
            return
        if now >= expected + RETURN_GRACE:
            return
        self.expected_return = expected
        if in_window(expected, house.starts, house.ends) or level_at(house, expected, self.special_days()).away:
            return  # the plan has a low temperature then: nothing to heat up for
        if begun != since:
            day = plan_date(house, now)
            away = house.away[self.special_days().get(day, day.weekday())]
            if now < expected - timedelta(hours=self._heat_up_lead(data, away, PREHEAT_MAX)):
                return
        self.absences.heated_for = since

    def _away(self) -> str | None:
        """Why the house is kept lower for nobody being home, or None."""
        if self.mode == MODE_HOLIDAY:
            return "holiday"
        if self.mode == MODE_AWAY or (
            self.mode == MODE_AUTO and self.away and self.home_until is None and self.approach.since is None and self.absences.heated_for is None
        ):
            return "away"
        return None

    @property
    def heating_for_return(self) -> bool:
        """A room is heated up now only because somebody is usually back soon: not while nothing is controlled, the
        heating rests for the summer, or the plan has a low temperature until then."""
        areas = [config[ROOM_AREA] for config in controlled_rooms(self.coordinator.options)]
        return self.enabled and self._guessed_home and any((plan := self.plans.get(area)) is not None and plan.reason in ("day", "preheat") for area in areas)

    @property
    def _guessed_home(self) -> bool:
        """The house counts as lived in, but only by the guess of the usual return: nobody is home yet."""
        return self.absences.heated_for is not None and self.mode == MODE_AUTO and self.away and self.home_until is None and self.approach.since is None

    def holiday_lead(self, data: DegreeDealerData | None) -> float:
        """The hours before a holiday's end from which the house heats up early for it (as _update_holiday)."""
        if data is None:
            return 0.0
        return self._heat_up_lead(data, float(self.coordinator.options[CONF_HOLIDAY_TEMPERATURE]), HOLIDAY_LEAD_MAX)
