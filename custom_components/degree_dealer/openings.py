"""Pure logic: a window or door contact that stops answering keeps its last known state for a while.

A contact that is unavailable or unknown has no state to read, so the heating would come on with a window
that is still open. Each contact's last known state is kept here: while it is unavailable (also just after a
Home Assistant restart, when contacts answer only after a few minutes) an open one stays open, a closed one
stays closed, for OPENING_KEEP after it was last known. Then it counts as closed again, so a dead contact never
leaves a room cold for good.

The memory is fed by coordinator.snapshot() in time order, live and by the history replay alike, and is
stored with the learning (HouseLearner.openings). A contact that is gone from Home Assistant (no state at all,
e.g. removed from the registry) is not unavailable: it counts as closed and is forgotten at once.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, NamedTuple

from homeassistant.const import STATE_OFF, STATE_ON

from .const import OPENING_KEEP, OPENING_MIN_OPEN


class Opening(NamedTuple):
    """What a contact says at a moment."""

    # on now, answering or remembered (opening_on: learning keeps the room's last reading, nights leave it out)
    on: bool
    # open for the window rule (window_open): open for OPENING_MIN_OPEN, or on when it stopped answering
    counted: bool
    # counted from the memory only: the contact does not answer
    remembered: bool


CLOSED = Opening(False, False, False)


@dataclass(frozen=True, slots=True)
class Known:
    """A contact's last known state. counted: it was counted open at that sample. unanswered: it has not
    answered since (the state is the memory's). seen: when it was last known to answer."""

    on: bool
    counted: bool
    seen: datetime
    unanswered: bool = False


@dataclass
class OpeningMemory:
    """The last known state of each contact, by entity id."""

    known: dict[str, Known] = field(default_factory=dict)

    def read(self, entity_id: str, state_value: str | None, last_changed: datetime | None, now: datetime) -> Opening:
        """What the contact says now. state_value None: no state at all (removed), not unavailable."""
        if state_value is None:
            self.known.pop(entity_id, None)
            return CLOSED
        before = self.known.get(entity_id)
        kept = before is not None and now - before.seen < OPENING_KEEP
        if state_value in (STATE_ON, STATE_OFF):
            on = state_value == STATE_ON
            if not on:
                self.known[entity_id] = Known(False, False, now)
                return CLOSED
            # open stays open: counted at the last sample, or on when it stopped answering (a contact that
            # comes back on after that is open at once, not after another OPENING_MIN_OPEN)
            # not one that was closed and opened again between two samples (a change since the last one)
            open_before = kept and before is not None and before.on and (
                before.unanswered or (before.counted and (last_changed is None or last_changed <= before.seen))
            )
            counted = open_before or (last_changed is not None and now - last_changed >= OPENING_MIN_OPEN)
            self.known[entity_id] = Known(True, counted, now)
            return Opening(True, counted, False)
        # unavailable or unknown: the last known state, for OPENING_KEEP after it was known
        if before is None or not kept:
            self.known.pop(entity_id, None)
            return CLOSED
        self.known[entity_id] = Known(before.on, before.counted, before.seen, True)
        # an open contact that drops out counts as open, even if it had not been open for OPENING_MIN_OPEN yet
        return Opening(before.on, before.on, before.on)

    def to_dict(self) -> dict[str, list[Any]]:
        return {
            entity_id: [item.on, item.counted, item.seen.isoformat(), item.unanswered] for entity_id, item in self.known.items()
        }

    @classmethod
    def from_dict(cls, data: Any) -> OpeningMemory:
        """Read back what to_dict stored; an entry that is damaged is dropped. After a restart every state is new, so a
        contact counts as one that has not answered since: open then and open now is open all the time."""
        memory = cls()
        if not isinstance(data, dict):
            return memory
        for entity_id, item in data.items():
            if not isinstance(item, list) or len(item) != 4 or not all(isinstance(value, bool) for value in (item[0], item[1], item[3])):
                continue
            if not isinstance(item[2], str):
                continue
            try:
                seen = datetime.fromisoformat(item[2])
            except ValueError:
                continue
            if seen.tzinfo is not None:
                memory.known[str(entity_id)] = Known(item[0], item[1], seen, True)
        return memory
