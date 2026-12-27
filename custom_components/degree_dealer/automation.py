"""Pure logic of the thermostat control's options: the summer stop, the way home and the valve exercise."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
import math
from typing import Any

from .control import DEMAND_OPEN, RoomControl, _load, _parse

SUMMER_HOURS = 24.0  # the outdoor temperature is damped over this long, and measured as long before a stop
SUMMER_HYSTERESIS = 1.0  # K
SUMMER_GAP = timedelta(hours=6)  # without an outdoor temperature for longer: heat, and measure again

APPROACH_MIN = 1.0  # km
APPROACH_SHARE = 0.2  # of the greatest distance: the way home has begun
APPROACH_MAX = timedelta(hours=2)

EXERCISE_EVERY = timedelta(days=6, hours=20)  # once a week, at about the same time
EXERCISE_FROM, EXERCISE_TO = 10, 16  # the hours it may start in
EXERCISE_TIME = timedelta(minutes=4)  # the control runs every 5 minutes
EXERCISE_RAISE = 6.0  # K above the room: the valve opens fully


@dataclass
class SummerStop:
    """Whether it is warm enough outside to stop heating (stored)."""

    average: float | None = None
    at: str | None = None
    since: str | None = None
    active: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Any) -> SummerStop:
        item: SummerStop = _load(cls, data)
        return item

    def update(self, now: datetime, outdoor: float | None, limit: float) -> bool:
        """Follow the outdoor temperature, also while the option is off. Missing data never stops the heating."""
        last = _parse(self.at)
        if self.average is None or last is None or last > now or now - last > SUMMER_GAP:
            self.average, self.active, self.at, self.since = outdoor, False, None, None
            if outdoor is not None:
                self.at = self.since = now.isoformat()
            return False
        if outdoor is not None:
            hours = (now - last).total_seconds() / 3600
            self.average += (outdoor - self.average) * (1 - math.exp(-hours / SUMMER_HOURS))
            self.at = now.isoformat()
        since = _parse(self.since)
        if since is None or now - since < timedelta(hours=SUMMER_HOURS):
            self.active = False
        elif self.average >= limit:
            self.active = True
        elif self.average < limit - SUMMER_HYSTERESIS:
            self.active = False
        return self.active


class Approach:
    """Whether somebody is on the way home, from the distance to the house while nobody is there.

    Somebody who works within the chosen distance is not on the way home all day: the distance must have
    become clearly smaller. Driving past ends it, and so does a time without arriving.
    """

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.farthest: float | None = None
        self.nearest: float | None = None
        self.since: datetime | None = None

    def update(self, now: datetime, distance: float | None, limit: float) -> bool:
        """distance and limit in km."""
        if distance is None:
            if self.since is not None and now - self.since >= APPROACH_MAX:
                self.reset()
            return self.since is not None
        if self.since is not None:
            assert self.nearest is not None
            self.nearest = min(self.nearest, distance)
            if distance >= self.nearest + APPROACH_MIN or now - self.since >= APPROACH_MAX:
                self.since, self.farthest = None, distance
            return self.since is not None
        self.farthest = distance if self.farthest is None else max(self.farthest, distance)
        if distance <= limit and distance <= self.farthest - max(APPROACH_MIN, APPROACH_SHARE * self.farthest):
            self.since, self.nearest = now, distance
        return self.since is not None


def exercise(room: RoomControl, now: datetime, wanted: bool, busy: bool, demand: float | None) -> bool:
    """Whether the room's valves are to be opened fully now: a few minutes once a week, so they do not stick.

    now: local time. wanted: the option is on and nothing speaks against it (an open window), busy: another
    room's valves are being exercised. demand: the least open valve in %; one that has been fully open has
    moved already.
    """
    since = _parse(room.exercise_since)
    if since is not None:
        if wanted and timedelta(0) <= now - since < EXERCISE_TIME:
            return True
        room.exercise_since, room.exercised_at = None, now.isoformat()
        return False
    if demand is not None and demand >= DEMAND_OPEN:
        room.exercised_at = now.isoformat()
    last = _parse(room.exercised_at)
    if not wanted or busy or not EXERCISE_FROM <= now.hour < EXERCISE_TO or (last is not None and now - last < EXERCISE_EVERY):
        return False
    room.exercise_since = now.isoformat()
    return True
