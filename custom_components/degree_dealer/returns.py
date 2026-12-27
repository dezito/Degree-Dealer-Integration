"""Pure logic: when somebody is usually back, learnt from the house's own past absences.

Only while the owner has chosen it (const.CONF_LEARN_RETURN); switched off, what was learnt is deleted. It tells when
people are away, so it is in no log, no recorded attribute and no diagnostics.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from statistics import median
from typing import Any

from homeassistant.util import dt as dt_util

SHORTEST, LONGEST = timedelta(hours=1), timedelta(hours=24)
KEEP, KEEP_MOST = timedelta(weeks=8), 200
SEEN_GAP = timedelta(minutes=20)  # not followed for longer: the time of the return is not known
SAME_START = 120  # minutes between the times two alike absences began
WEEKDAY_MIN, KIND_MIN = 3, 5  # alike absences of the same weekday, or of the same kind of day (weekend or not)
NEAR, NEAR_SHARE = 45, 0.7  # minutes from the median, and how many of the returns must be: else there is no habit


@dataclass
class Absences:
    since: datetime | None = None
    seen: datetime | None = None
    # it was not followed all the time: the time of the return would be a guess
    lost: bool = False
    # the beginning of the absence the house is heated up for; stored, so a restart does not lower it again
    heated_for: datetime | None = None
    # [when the last one left (ISO), the minutes until the first was back]
    past: list[list[Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "since": self.since.isoformat() if self.since else None,
            "seen": self.seen.isoformat() if self.seen else None,
            "lost": self.lost,
            "heated_for": self.heated_for.isoformat() if self.heated_for else None,
            "past": self.past,
        }

    @classmethod
    def from_dict(cls, data: Any) -> Absences:
        if not isinstance(data, dict):
            return cls()
        times = {}
        for key in ("since", "seen", "heated_for"):
            at = dt_util.parse_datetime(str(data.get(key) or ""))
            times[key] = at if at is not None and at.tzinfo is not None else None
        past = [
            item
            for item in data.get("past") or []
            if isinstance(item, list)
            and len(item) == 2
            and isinstance(item[1], int | float)
            and (at := dt_util.parse_datetime(str(item[0]))) is not None
            and at.tzinfo is not None
        ]
        return cls(times["since"], times["seen"], data.get("lost") is True, times["heated_for"], past)

    def update(self, now: datetime, away: bool, left: datetime | None, home: bool, answered: bool = True) -> None:
        """left: when the last one left. home: somebody answers home (presence that only went silent is no return).
        answered: False while the presence entities do not say whether somebody is home."""
        if away:
            if self.since is None:
                self.since = left if left is not None and left <= now else now
            if self.seen is not None and now - self.seen > SEEN_GAP:
                self.lost = True
            if answered or self.seen is None:
                self.seen = now
            return
        if self.since is not None and home and not self.lost and self.seen is not None and now - self.seen <= SEEN_GAP:
            if SHORTEST <= now - self.since <= LONGEST:
                self.past.append([self.since.isoformat(), round((now - self.since).total_seconds() / 60)])
        self.since = self.seen = self.heated_for = None
        self.lost = False
        self.past = [item for item in self.past if now - datetime.fromisoformat(item[0]) <= KEEP][-KEEP_MOST:]

    def expected(self, now: datetime) -> datetime | None:
        """When somebody is back from the absence now running; None without a clear habit."""
        if self.since is None or now - self.since > LONGEST:
            return None
        began = self.since.astimezone(now.tzinfo)
        start = began.hour * 60 + began.minute
        weekday: list[float] = []
        kind: list[float] = []
        for stamp, length in self.past:
            left = datetime.fromisoformat(stamp).astimezone(now.tzinfo)
            minute = left.hour * 60 + left.minute
            if now - left > KEEP or abs(minute - start) > SAME_START:
                continue
            back = (left.astimezone(dt_util.UTC) + timedelta(minutes=length)).astimezone(now.tzinfo)
            # on the clock, from the midnight before leaving: a clock change moves nobody's habit
            minutes = (back.date() - left.date()).days * 1440 + back.hour * 60 + back.minute
            if left.weekday() == began.weekday():
                weekday.append(minutes)
            if (left.weekday() >= 5) == (began.weekday() >= 5):
                kind.append(minutes)
        usual = weekday if len(weekday) >= WEEKDAY_MIN else kind if len(kind) >= KIND_MIN else None
        if usual is None:
            return None
        middle = median(usual)
        if sum(abs(item - middle) <= NEAR for item in usual) < NEAR_SHARE * len(usual):
            return None
        day, minute = divmod(round(middle), 1440)
        expected = datetime.combine(began.date() + timedelta(days=day), time(minute // 60, minute % 60), tzinfo=now.tzinfo)
        return expected if expected > began else None
