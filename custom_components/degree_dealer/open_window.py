"""Pure logic: when an open window has done its work and only costs heat from then on.

It only informs (a message and the dashboard): the thermostats, the learning and the night do not read it.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

LONGEST = timedelta(minutes=30)  # whatever the room shows
SHORTEST = timedelta(minutes=10)  # at COLD outdoors, rising to LONGEST at MILD
COLD, MILD = 0.0, 15.0  # °C outdoors; from MILD up an open window costs no heat
ROOM_FALL = 3.0  # K the room has cooled
WATER_FALL = 1.0  # g/m³: the air has become drier for certain
SETTLE = timedelta(minutes=10)
SETTLED = 0.25  # of the whole fall is from the last SETTLE: hardly any more moisture leaves


@dataclass(frozen=True, slots=True)
class OpenWindow:
    opened: datetime
    warmest: float | None = None
    # (time, water in the air in g/m³), oldest first
    water: tuple[tuple[datetime, float], ...] = field(default=())
    # it has been aired enough; stays so until the window is closed
    aired: bool = False
    # the temperature sensors the values are from
    sources: tuple[str, ...] = ()


def _limit(outdoor: float | None) -> timedelta:
    """How long an airing is of use when the humidity tells nothing. An unknown outdoor temperature: the longest."""
    if outdoor is None:
        return LONGEST
    share = min(max((outdoor - COLD) / (MILD - COLD), 0.0), 1.0)
    return SHORTEST + share * (LONGEST - SHORTEST)


def _done(state: OpenWindow, now: datetime, temperature: float | None, outdoor: float | None) -> bool:
    if outdoor is not None and outdoor >= MILD:
        return False
    if now - state.opened >= LONGEST:
        return True
    if temperature is not None and state.warmest is not None and state.warmest - temperature >= ROOM_FALL:
        return True
    if state.water:
        at, most = max(state.water, key=lambda item: item[1])
        last = state.water[-1][1]
        if most - last >= WATER_FALL:
            earlier = [value for seen, value in state.water if now - seen >= SETTLE]
            return at <= now - SETTLE and bool(earlier) and earlier[-1] - last <= SETTLED * (most - last)
    return now - state.opened >= _limit(outdoor)


def follow(
    state: OpenWindow | None, now: datetime, opened: datetime | None, temperature: float | None, water: float | None, outdoor: float | None,
    sources: tuple[str, ...] = (),
) -> OpenWindow | None:
    """The room's open window after this update; None: closed.

    opened: since when a contact of the room is open. water: only from sensors that have reported since then
    (a room that cools lowers the water worked out from a humidity that stands still)."""
    if opened is None:
        return None
    if state is None:
        state = OpenWindow(opened, sources=sources)
    if state.sources != sources:  # another mean: its step is not the room's
        state = replace(state, sources=sources, warmest=None, water=())
    if temperature is not None:
        state = replace(state, warmest=temperature if state.warmest is None else max(state.warmest, temperature))
    if water is not None:
        state = replace(state, water=(*state.water, (now, water))[-60:])
    return state if state.aired else replace(state, aired=_done(state, now, temperature, outdoor))
