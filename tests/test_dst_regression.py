"""Daylight saving in Degree Dealer: the replay of recorded states, the day and night records and the cooling curve.

The autumn change (2026-10-25) has 25 real hours, the spring change (2027-03-28) 23. Samples are 5 real minutes apart
(the replay steps in UTC), so the autumn day has 300 samples and the spring day 276.

Fail-first: these fail with the wall-clock stepping that replay_moments replaced (checked by reverting it):
  - test_the_replay_takes_one_sample_per_real_five_minutes
  - test_the_replay_over_several_chunks_steps_in_real_time
  - test_the_samples_of_a_clock_change_day_are_distinct_and_the_offset_changes_once
  - test_the_day_record_counts_its_real_samples
  - test_a_full_night_has_one_sample_per_real_five_minutes
Guard of the fix (fails without its input check): test_replay_moments_needs_aware_times
Guards (pass with or without the fix; they pin behaviour that must keep holding):
  - test_the_night_window_is_the_real_length_of_the_night
  - test_the_recovery_start_is_the_real_hours_after_the_night_starts
  - test_the_cooling_curve_runs_forward_over_the_spring_change
"""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from homeassistant.core import State
from homeassistant.util import dt as dt_util

from custom_components.degree_dealer import history as replay
from custom_components.degree_dealer.const import CONF_SUPPLY
from custom_components.degree_dealer.history import replay_moments
from custom_components.degree_dealer.learning import HouseLearner, RoomLearner
from custom_components.degree_dealer.model import next_window, recent_window
from custom_components.degree_dealer.nights import new_night, observe_night, recovery_start

COPENHAGEN = ZoneInfo("Europe/Copenhagen")
SUPPLY = "sensor.supply"
# (start, end, samples): the local day of each clock change
AUTUMN_DAY = (datetime(2026, 10, 25, tzinfo=COPENHAGEN), datetime(2026, 10, 26, tzinfo=COPENHAGEN), 300)
SPRING_DAY = (datetime(2027, 3, 28, tzinfo=COPENHAGEN), datetime(2027, 3, 29, tzinfo=COPENHAGEN), 276)


@pytest.fixture
def copenhagen():
    """The house's time zone for the test; the default is put back afterwards."""
    previous = dt_util.DEFAULT_TIME_ZONE
    dt_util.set_default_time_zone(COPENHAGEN)
    yield COPENHAGEN
    dt_util.set_default_time_zone(previous)


def _is_copenhagen_local(moment: datetime) -> bool:
    return dt_util.as_local(moment).tzinfo.key == "Europe/Copenhagen"


def _real_hours(start: datetime, end: datetime) -> float:
    return (end.astimezone(UTC) - start.astimezone(UTC)).total_seconds() / 3600


def _utc(steps: list[datetime]) -> list[datetime]:
    return [step.astimezone(UTC) for step in steps]


class _Recorder:
    """The recorder for the replay: the executor runs at once."""

    def __init__(self, keep_days: int = 1) -> None:
        self.keep_days = keep_days

    @property
    def async_db_ready(self):
        async def ready() -> bool:
            return True

        return ready()

    async def async_add_executor_job(self, func, *args):
        return func(*args)


class _Coordinator:
    def __init__(self) -> None:
        self.learner = HouseLearner()
        self.options = {CONF_SUPPLY: SUPPLY}
        self.learned: list[datetime] = []

    def meter_is_per_day(self) -> bool:
        return False

    def room_climates(self) -> dict[str, str]:
        return {}

    def snapshot(self, get, moment: datetime, openings=None):
        return SimpleNamespace(rooms=[])

    def learn(self, learner, moment: datetime, snapshot) -> None:
        self.learned.append(moment)


def _states(hass, start, end, entity_ids, **_kwargs):
    """One state of the supply sensor from the start of each chunk."""
    return {entity_id: [State(entity_id, "60", last_changed=start, last_updated=start)] for entity_id in entity_ids}


def _hass():
    return SimpleNamespace(config=SimpleNamespace(components={"recorder"}))


async def _replay(freezer, monkeypatch: pytest.MonkeyPatch, started: datetime, keep_days: int = 1) -> list[datetime]:
    """The samples async_learn_from_history takes from the recorded states, in order."""
    monkeypatch.setattr(replay, "get_instance", lambda hass: _Recorder(keep_days))
    monkeypatch.setattr(replay.history, "get_significant_states", _states)
    freezer.move_to(started)
    coordinator = _Coordinator()
    await replay.async_learn_from_history(_hass(), coordinator)
    return coordinator.learned


@pytest.mark.parametrize(
    ("started", "expected"),
    [
        pytest.param(datetime(2026, 10, 26, 0, 0, tzinfo=COPENHAGEN), 300, id="clocks back"),
        pytest.param(datetime(2027, 3, 29, 0, 0, tzinfo=COPENHAGEN), 276, id="clocks forward"),
        pytest.param(datetime(2026, 6, 3, 0, 0, tzinfo=COPENHAGEN), 288, id="ordinary"),
    ],
)
async def test_the_replay_takes_one_sample_per_real_five_minutes(
    copenhagen, freezer, monkeypatch: pytest.MonkeyPatch, started: datetime, expected: int
) -> None:
    utc = _utc(await _replay(freezer, monkeypatch, started))

    assert len(utc) == expected
    assert len(set(utc)) == len(utc), "no real time is sampled twice"
    assert utc == sorted(utc), "the samples are in real time order"
    assert all(later - earlier == timedelta(minutes=5) for earlier, later in zip(utc, utc[1:]))


async def test_the_replay_over_several_chunks_steps_in_real_time(copenhagen, freezer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Started mid-day with two days kept: the replay starts at local midnight two days back and runs through the
    autumn change in real time, 61 real hours and 732 samples. The chunk ends are local midnights, so no sample repeats."""
    started = datetime(2026, 10, 26, 12, 0, tzinfo=COPENHAGEN)
    utc = _utc(await _replay(freezer, monkeypatch, started, keep_days=2))

    assert len(utc) == 732
    assert utc[0] == datetime(2026, 10, 23, 22, 0, tzinfo=UTC)  # local midnight 2026-10-24 (CEST)
    assert utc[-1] == datetime(2026, 10, 26, 10, 55, tzinfo=UTC)  # the last sample before 12:00 CET
    assert len(set(utc)) == len(utc)
    assert all(later - earlier == timedelta(minutes=5) for earlier, later in zip(utc, utc[1:]))


@pytest.mark.parametrize(("start", "end", "expected"), [pytest.param(*AUTUMN_DAY, id="clocks back"), pytest.param(*SPRING_DAY, id="clocks forward")])
def test_the_samples_of_a_clock_change_day_are_distinct_and_the_offset_changes_once(
    copenhagen, start: datetime, end: datetime, expected: int
) -> None:
    moments = list(replay_moments(start, end))

    assert len(moments) == expected
    assert len({moment.isoformat() for moment in moments}) == expected, "every sample has its own time stamp"
    offsets = [moment.utcoffset() for moment in moments]
    changes = [(earlier, later) for earlier, later in zip(offsets, offsets[1:]) if earlier != later]
    assert len(changes) == 1, "the UTC offset changes exactly once on the change day"


@pytest.mark.parametrize(("start", "end", "expected"), [pytest.param(*AUTUMN_DAY, id="clocks back"), pytest.param(*SPRING_DAY, id="clocks forward")])
def test_the_day_record_counts_its_real_samples(copenhagen, start: datetime, end: datetime, expected: int) -> None:
    """A real HouseLearner: the samples of the day close into a record, and the day is used by the heat loss fit."""
    learner = HouseLearner()
    for moment in replay_moments(start, end):
        learner.add_sample(moment, {"indoor": 20.0, "outdoor": 5.0}, None)
    learner.add_sample(end, {"indoor": 20.0, "outdoor": 5.0}, 42.0)  # the next day closes this one

    record = learner.days[-1]
    assert record["date"] == start.date().isoformat()
    assert record["samples"] == expected

    learner.add_meter_days({start.date().isoformat(): 42.0})
    assert learner.heat_loss_samples() == [(15.0, 42.0)]


# --- the nights: 21:00 to 07:00 by the clock ------------------------------------------------------------------------------
# start and end are local; hours are the real length; samples are the 5 minute samples of the night (real time);
# recovery_hours is the real time from the start to the recovery for a 2 K depth at 1 K/h: hours - 2 - 0.5 margin.
NIGHT_START, NIGHT_END = time(21), time(7)
NIGHTS = [
    pytest.param(
        datetime(2026, 10, 25, 21, 0, tzinfo=COPENHAGEN), datetime(2026, 10, 26, 7, 0, tzinfo=COPENHAGEN), 10, 120, 7.5,
        id="autumn night of 10-25",
    ),
    pytest.param(
        datetime(2026, 10, 24, 21, 0, tzinfo=COPENHAGEN), datetime(2026, 10, 25, 7, 0, tzinfo=COPENHAGEN), 11, 132, 8.5,
        id="night across the autumn change",
    ),
    pytest.param(
        datetime(2027, 3, 27, 21, 0, tzinfo=COPENHAGEN), datetime(2027, 3, 28, 7, 0, tzinfo=COPENHAGEN), 9, 108, 6.5,
        id="night across the spring change",
    ),
    pytest.param(
        datetime(2027, 3, 28, 21, 0, tzinfo=COPENHAGEN), datetime(2027, 3, 29, 7, 0, tzinfo=COPENHAGEN), 10, 120, 7.5,
        id="spring night of 03-28",
    ),
]


@pytest.mark.parametrize(("start", "end", "hours", "samples", "recovery_hours"), NIGHTS)
def test_the_night_window_is_the_real_length_of_the_night(
    copenhagen, start: datetime, end: datetime, hours: int, samples: int, recovery_hours: float
) -> None:
    assert _is_copenhagen_local(start)
    now = start - timedelta(hours=9)  # the afternoon before
    window_start, window_end = next_window(now, NIGHT_START, NIGHT_END)
    assert (window_start, window_end) == (start, end)
    assert _real_hours(window_start, window_end) == hours
    # the window that is running after it started, and the one that has just ended (within the tail)
    assert next_window(start + timedelta(hours=1), NIGHT_START, NIGHT_END) == (start, end)
    assert recent_window(end + timedelta(hours=1), NIGHT_START, NIGHT_END, timedelta(hours=3)) == (start, end)
    assert recent_window(end + timedelta(hours=4), NIGHT_START, NIGHT_END, timedelta(hours=3)) is None


@pytest.mark.parametrize(("start", "end", "hours", "samples", "recovery_hours"), NIGHTS)
def test_the_recovery_start_is_the_real_hours_after_the_night_starts(
    copenhagen, start: datetime, end: datetime, hours: int, samples: int, recovery_hours: float
) -> None:
    recovery = recovery_start(start, end, 2.0, 1.0)
    assert recovery is not None
    assert recovery.astimezone(UTC) - start.astimezone(UTC) == timedelta(hours=recovery_hours)
    assert recovery < end


@pytest.mark.parametrize(("start", "end", "hours", "samples", "recovery_hours"), NIGHTS)
def test_a_full_night_has_one_sample_per_real_five_minutes(
    copenhagen, start: datetime, end: datetime, hours: int, samples: int, recovery_hours: float
) -> None:
    """The live night record (observe_night) takes one sample per real 5 minutes: 120, 132, 108 and 120 of the nights above."""
    night = new_night(start, end, 22.0, 22.0, None)
    moments = list(replay_moments(start, end))
    assert len(moments) == samples
    for moment in moments:
        observe_night(night, moment, 22.0, 22.0, 30.0, 2.0, False, 0.3)
    assert night["samples"] == samples
    assert night["missing"] == 0


def test_replay_moments_needs_aware_times() -> None:
    with pytest.raises(ValueError, match="aware"):
        list(replay_moments(datetime(2026, 10, 25, 0, 0), datetime(2026, 10, 26, 0, 0)))


def test_the_cooling_curve_runs_forward_over_the_spring_change() -> None:
    """The room cools from 21:00 UTC on 2027-03-27 to 03:55 UTC on 2027-03-28, across the spring change at 01:00 UTC.

    The curve's hours are the real hours since the episode started (they never run backwards) and the episode is learnt
    (a negative duration would have dropped it).
    """
    room = RoomLearner()
    valve_closed = datetime(2027, 3, 27, 21, 0, tzinfo=UTC)
    room.update(valve_closed.astimezone(COPENHAGEN), 22.0, 19.0, 50.0, 2.0, True)  # the valve is open
    for step in range(1, 84):
        moment = valve_closed + timedelta(minutes=5 * step)
        temperature = 22.0 - 0.3 * step * 5 / 60  # 0.3 K an hour, 19.9 K at the end
        room.update(moment.astimezone(COPENHAGEN), round(temperature, 3), 19.0, 0.0, 2.0, True)

    assert room.cooling is not None
    hours = [point[0] for point in room.cooling["curve"]]
    assert hours == [round((step - 1) * 5 / 60, 4) for step in range(1, 84)]
    assert all(later > earlier for earlier, later in zip(hours, hours[1:]))

    room.update(datetime(2027, 3, 28, 4, 0, tzinfo=UTC).astimezone(COPENHAGEN), 19.9, 19.0, 50.0, 2.0, True)
    assert room.time_constant_samples == 1
    assert room.time_constant is not None and 5.0 <= room.time_constant <= 1000.0