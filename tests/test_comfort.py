"""Comfort per room and the prediction check (comfort.py): judged samples, time weighting, predictions, storage."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
import math
from zoneinfo import ZoneInfo

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.degree_dealer import comfort
from custom_components.degree_dealer.learning import HouseLearner, RoomLearner

from .conftest import set_plant

TZ = ZoneInfo("Europe/Copenhagen")
START = datetime(2026, 1, 10, 22, 0, tzinfo=TZ)
STEP = timedelta(minutes=5)
MARGIN = 0.3


def _feed(
    store: dict,
    samples: list[tuple[float | None, float | None]],
    *,
    start: datetime = START,
    window: bool = False,
    extra: bool = False,
    heating_off: bool = False,
    outdoor: float | None = 0.0,
    demand: float | None = 0.0,
    tau: float | None = None,
    margin: float = MARGIN,
    step: timedelta = STEP,
) -> None:
    """One sample per step: (temperature, target)."""
    for index, (temperature, target) in enumerate(samples):
        comfort.track(
            store,
            start + index * step,
            temperature,
            target,
            margin,
            window=window,
            extra=extra,
            heating_off=heating_off,
            outdoor=outdoor,
            demand=demand,
            tau=tau,
        )


def _hours(store: dict, day: str, key: str) -> float:
    return next((item[key] for item in store["days"] if item["date"] == day), 0.0)


def _total(store: dict, key: str) -> float:
    return sum(item[key] for item in store["days"])


# -- comfort: the judged classes -------------------------------------------------------------------


def test_samples_are_judged_against_the_target_and_margins() -> None:
    store = comfort.new_store()
    # 20.5 is below 21 - 0.3 (cold), 21.0 and 22.0 are ok (warm is more than 1 K above), 22.5 is warm
    _feed(store, [(20.5, 21.0), (20.5, 21.0), (21.0, 21.0), (22.0, 21.0), (22.5, 21.0), (22.5, 21.0)])
    # every interval counts the class of the sample it starts at: cold, cold, ok, ok, warm (the last sample has no interval)
    day = START.date().isoformat()
    assert _hours(store, day, "cold") == pytest.approx(2 * 5 / 60)
    assert _hours(store, day, "ok") == pytest.approx(2 * 5 / 60)
    assert _hours(store, day, "warm") == pytest.approx(5 / 60)


def test_a_margin_of_0_3_and_1_0_are_the_edges() -> None:
    store = comfort.new_store()
    _feed(store, [(20.7, 21.0), (20.69, 21.0), (22.0, 21.0), (22.01, 21.0), (22.01, 21.0)])
    day = START.date().isoformat()
    # 20.7 is ok (not below 20.7), 20.69 cold, 22.0 ok (not above 22.0), 22.01 warm
    assert _hours(store, day, "ok") == pytest.approx(2 * 5 / 60)
    assert _hours(store, day, "cold") == pytest.approx(5 / 60)
    assert _hours(store, day, "warm") == pytest.approx(5 / 60)


@pytest.mark.parametrize(
    "flags",
    [{"window": True}, {"extra": True}, {"heating_off": True}],
)
def test_open_window_extra_heat_and_heating_off_are_not_counted(flags: dict) -> None:
    store = comfort.new_store()
    _feed(store, [(18.0, 21.0)] * 12, **flags)
    assert store["days"] == [] or sum(sum(day[k] for k in comfort.COMFORT_KEYS) for day in store["days"]) == 0


def test_missing_data_is_not_counted_and_not_a_favourable_value() -> None:
    store = comfort.new_store()
    _feed(store, [(21.0, 21.0), (None, 21.0), (21.0, None), (21.0, 21.0), (21.0, 21.0)])
    # the interval before the first missing sample and the one after the data is back count; nothing in between
    assert _total(store, "ok") == pytest.approx(2 * 5 / 60)
    assert _total(store, "cold") == pytest.approx(0.0) and _total(store, "warm") == pytest.approx(0.0)


def test_a_gap_counts_only_the_cap() -> None:
    store = comfort.new_store()
    _feed(store, [(21.0, 21.0), (21.0, 21.0)], step=timedelta(hours=2))
    assert _hours(store, START.date().isoformat(), "ok") == pytest.approx(15 / 60)


def test_warm_up_after_a_raise_is_not_counted_until_reached() -> None:
    store = comfort.new_store()
    _feed(store, [(19.0, 19.0), (19.0, 19.0)])
    # the target goes up to 21: the room is not judged until it is 20.7 or more (or after WARM_UP_MAX)
    later = START + 2 * STEP
    samples = [(19.5, 21.0), (20.0, 21.0), (20.8, 21.0), (20.9, 21.0)]
    _feed(store, samples, start=later)
    day = START.date().isoformat()
    # the three samples before the raise were ok (target 19); the warming samples count nothing, nothing is cold
    assert _hours(store, day, "cold") == pytest.approx(0.0)
    assert _hours(store, day, "ok") == pytest.approx(3 * 5 / 60)


def test_warm_up_ends_after_three_hours_even_when_not_reached() -> None:
    store = comfort.new_store()
    _feed(store, [(19.0, 19.0)])
    _feed(store, [(19.5, 21.0)] * 40, start=START + STEP)  # 3 h 20 min after the raise
    # the raise at 5 minutes: the first 3 hours (warming) count nothing; the last three intervals are cold
    assert _total(store, "cold") == pytest.approx(3 * 5 / 60)
    assert store["rise_at"] is None


def test_a_gap_across_the_clock_change_is_counted_in_absolute_time() -> None:
    # Copenhagen's clock jumps from 02:00 to 03:00 on 29 March 2026: 01:55 and 03:00 are 5 minutes apart
    store = comfort.new_store()
    before = datetime(2026, 3, 29, 1, 55, tzinfo=TZ)
    after = datetime(2026, 3, 29, 3, 0, tzinfo=TZ)
    _feed(store, [(21.0, 21.0), (21.0, 21.0)], start=before, step=after - before)
    assert _total(store, "ok") == pytest.approx(5 / 60)


def test_the_store_keeps_60_days_and_damaged_data_is_dropped() -> None:
    store = comfort.new_store()
    for index in range(70):
        moment = START + timedelta(days=index)
        comfort.track(store, moment, 21.0, 21.0, MARGIN, window=False, extra=False, heating_off=False, outdoor=0.0, demand=0.0, tau=None)
        comfort.track(store, moment + STEP, 21.0, 21.0, MARGIN, window=False, extra=False, heating_off=False, outdoor=0.0, demand=0.0, tau=None)
    loaded = comfort.load(store)
    assert len(loaded["days"]) == comfort.COMFORT_DAYS
    damaged = {
        "at": "not a time",
        "cls": "favourable",
        "target": "21",
        "pending": "x",
        "days": [{"date": 5}, {"date": "2026-01-01", "ok": "many", "cold": 0, "warm": 0}, {"date": "2026-01-02", "ok": 1.0, "cold": 0.0, "warm": 0.0}],
        "checks": [{"date": "2026-01-02", "k": {"cool1": [1, 2]}, "discarded": 0}],
    }
    fresh = comfort.load(damaged)
    assert fresh["at"] is None and fresh["cls"] is None and fresh["target"] is None and fresh["pending"] == []
    assert [day["date"] for day in fresh["days"]] == ["2026-01-02"]
    assert fresh["checks"] == []
    assert comfort.load(None) == comfort.new_store()


# -- comfort: the shares shown ----------------------------------------------------------------------


def test_a_share_is_shown_only_with_enough_counted_hours() -> None:
    day = START.date().isoformat()
    few = [{"date": day, "ok": 5.0, "cold": 0.0, "warm": 0.0}]
    assert comfort.comfort_share([few], START.date(), 7)["ok"] is None
    assert comfort.comfort_share([few], START.date(), 7)["hours"] == 5.0
    enough = [{"date": day, "ok": 9.0, "cold": 2.0, "warm": 1.0}]
    shares = comfort.comfort_share([enough], START.date(), 7)
    assert shares["ok"] == pytest.approx(75.0)
    assert shares["cold"] == pytest.approx(16.7, abs=0.05)
    assert shares["warm"] == pytest.approx(8.3, abs=0.05)


def test_shares_count_only_the_span() -> None:
    today = date(2026, 1, 20)
    days = [
        {"date": "2026-01-10", "ok": 100.0, "cold": 0.0, "warm": 0.0},  # outside 7 days
        {"date": "2026-01-19", "ok": 6.0, "cold": 6.0, "warm": 0.0},
    ]
    assert comfort.comfort_share([days], today, 7)["hours"] == 12.0
    assert comfort.comfort_share([days], today, 30)["hours"] == 112.0


# -- predictions ------------------------------------------------------------------------------------


def _cooling(store: dict, hours: float, tau: float, t0: float = 20.0, outdoor: float = 0.0) -> None:
    samples = []
    for index in range(int(hours * 12) + 1):
        elapsed = index / 12
        samples.append((outdoor + (t0 - outdoor) * math.exp(-elapsed / tau), 10.0))
    _feed(store, samples, outdoor=outdoor, demand=0.0, tau=tau)


def test_cooling_by_the_learnt_time_constant_is_predicted_exactly() -> None:
    store = comfort.new_store()
    _cooling(store, 12.0, tau=10.0)
    checks = comfort.prediction_check([store["checks"]], START.date(), 7)
    for key in ("cool1", "cool3", "cool6"):
        assert checks[key]["n"] >= comfort.PREDICTION_MIN
        assert checks[key]["model_mae"] == pytest.approx(0.0, abs=0.01)
        # the naive comparison (unchanged) is clearly worse for a room that cools
        assert checks[key]["baseline_mae"] > checks[key]["model_mae"] + 0.1
        # the model predicts the room warmer than it is by the time: a bias above the measured fall
        assert checks[key]["baseline_bias"] > 0
    # no hold: the valve is closed, so the room is not being held at its target
    assert checks["hold1"]["n"] == 0 and checks["hold1"]["model_mae"] is None


def test_a_window_breaks_the_predictions_started_before_it() -> None:
    store = comfort.new_store()
    samples = [(20.0 - 0.2 * index / 12, 10.0) for index in range(14)]
    _feed(store, samples, outdoor=0.0, demand=0.0, tau=10.0)
    # a window open for one sample: the predictions made before it and due after it are discarded
    comfort.track(store, START + 14 * STEP, 19.0, 10.0, MARGIN, window=True, extra=False, heating_off=False, outdoor=0.0, demand=0.0, tau=10.0)
    _feed(store, [(18.5, 10.0)] * 14, start=START + 15 * STEP, outdoor=0.0, demand=0.0, tau=10.0)
    checks = comfort.prediction_check([store["checks"]], START.date(), 7)
    assert checks["discarded"] > 0


def test_heating_breaks_the_cooling_prediction_only() -> None:
    store = comfort.new_store()
    _cooling(store, 1.2, tau=10.0)
    # the valve opens: a cool prediction started before is discarded when it falls due
    comfort.track(store, START + timedelta(hours=1, minutes=10), 19.9, 10.0, MARGIN, window=False, extra=False, heating_off=False, outdoor=0.0, demand=40.0, tau=10.0)
    _feed(store, [(19.9, 10.0)] * 20, start=START + timedelta(hours=1, minutes=15), outdoor=0.0, demand=40.0, tau=10.0)
    checks = comfort.prediction_check([store["checks"]], START.date(), 7)
    assert checks["discarded"] > 0
    assert checks["cool1"]["n"] == 0


def test_hold_predicts_the_steady_target() -> None:
    store = comfort.new_store()
    # a steady target, the room in its band and the heating working: the hold prediction is the target. The room
    # sits 0.2 K under it, so the model is out by 0.2 K and the unchanged baseline (the room's own temperature) is exact
    samples = [(20.8, 21.0)] * 145
    _feed(store, samples, outdoor=5.0, demand=30.0, tau=None)
    checks = comfort.prediction_check([store["checks"]], START.date(), 7)
    assert checks["hold1"]["n"] >= comfort.PREDICTION_MIN
    assert checks["hold1"]["model_mae"] == pytest.approx(0.2, abs=0.01)
    assert checks["hold1"]["model_bias"] == pytest.approx(0.2, abs=0.01)
    assert checks["hold1"]["baseline_mae"] == pytest.approx(0.0, abs=0.01)
    assert checks["cool1"]["n"] == 0


def test_a_few_checks_show_no_error() -> None:
    store = comfort.new_store()
    _cooling(store, 2.5, tau=10.0)
    checks = comfort.prediction_check([store["checks"]], START.date(), 7)
    assert checks["cool1"]["n"] < comfort.PREDICTION_MIN
    assert checks["cool1"]["model_mae"] is None and checks["cool1"]["baseline_bias"] is None


def test_no_hold_at_frost_or_the_summer_stop() -> None:
    store = comfort.new_store()
    # the frost setpoint (7 °C) is held by the heating while the room sits at it: not a target to predict
    _feed(store, [(7.0, 7.0)] * 145, heating_off=True, outdoor=5.0, demand=30.0, tau=None)
    checks = comfort.prediction_check([store["checks"]], START.date(), 7)
    assert checks["hold1"]["n"] == 0
    assert not any(entry[2] == "hold" for entry in store["pending"])


def test_predictions_are_bounded() -> None:
    store = comfort.new_store()
    _cooling(store, 12.0, tau=10.0)
    assert len(store["pending"]) <= comfort.PREDICTION_PENDING
    assert len(store["checks"]) <= comfort.PREDICTION_DAYS


def test_without_a_learnt_time_constant_no_cooling_is_predicted() -> None:
    store = comfort.new_store()
    samples = [(20.0 - 0.1 * index / 12, 10.0) for index in range(14)]
    _feed(store, samples, outdoor=0.0, demand=0.0, tau=None)
    assert not any(entry[2] == "cool" for entry in store["pending"])


# -- merging with the replay and the learner --------------------------------------------------------


def test_merge_keeps_the_live_days_the_replay_does_not_have() -> None:
    replay = comfort.new_store()
    replay["days"] = [{"date": "2026-01-10", "ok": 5.0, "cold": 0.0, "warm": 0.0}]
    replay["at"] = (START + timedelta(hours=1)).isoformat()
    live = comfort.new_store()
    live["days"] = [
        {"date": "2026-01-10", "ok": 99.0, "cold": 0.0, "warm": 0.0},
        {"date": "2026-01-11", "ok": 2.0, "cold": 0.0, "warm": 0.0},
    ]
    live["at"] = (START + timedelta(hours=2)).isoformat()
    live["cls"] = "ok"
    merged = comfort.merge(replay, live)
    assert [day["date"] for day in merged["days"]] == ["2026-01-10", "2026-01-11"]
    assert merged["days"][0]["ok"] == 5.0  # the replay's own day wins
    assert merged["cls"] == "ok" and merged["at"] == live["at"]  # the later live state


def test_room_learner_round_trips_and_tolerates_old_data() -> None:
    room = RoomLearner()
    _cooling_room(room, 3.0)
    data = room.to_dict()
    back = RoomLearner.from_dict(data)
    assert back.comfort == comfort.load(data["comfort"])
    # data stored before comfort existed
    old = {key: value for key, value in data.items() if key != "comfort"}
    assert RoomLearner.from_dict(old).comfort == comfort.new_store()
    # damaged
    assert RoomLearner.from_dict({**old, "comfort": "broken"}).comfort == comfort.new_store()


def _cooling_room(room: RoomLearner, hours: float) -> None:
    for index in range(int(hours * 12) + 1):
        room.track_comfort(
            START + index * STEP,
            20.0 - 0.05 * index,
            21.0,
            MARGIN,
            window=False,
            extra=False,
            heating_off=False,
            outdoor=0.0,
            demand=0.0,
            tau=10.0,
        )


def test_house_learner_keeps_live_comfort_over_a_replay() -> None:
    live = HouseLearner()
    _cooling_room(live.room("living"), 1.0)
    replay = HouseLearner()
    replay.room("living").comfort["days"] = [{"date": "2025-12-01", "ok": 1.0, "cold": 0.0, "warm": 0.0}]
    replay.keep_comfort(live)
    days = [day["date"] for day in replay.room("living").comfort["days"]]
    assert "2025-12-01" in days and START.date().isoformat() in days


def test_summary_has_the_house_rooms_and_predictions() -> None:
    room = RoomLearner()
    _cooling_room(room, 8.0)
    result = comfort.summary([("living", "Living", room.comfort)], START + timedelta(hours=8))
    assert set(result) == {"house", "rooms", "predictions"}
    assert result["rooms"][0]["area_id"] == "living" and result["rooms"][0]["name"] == "Living"
    assert set(result["house"]) == {"7", "30"} and set(result["predictions"]) == {"7", "30"}


def test_predictions_across_the_clock_change_are_checked_in_absolute_time() -> None:
    # 5-minute steps in absolute time from 01:30 CET to 04:00 CEST: 18 intervals of 5 minutes (1.5 h), and
    # the cooling predictions made before the change fall due after it and are checked, not discarded
    utc_start = datetime(2026, 3, 29, 0, 30, tzinfo=UTC)
    store = comfort.new_store()
    samples = [(20.0 - 0.02 * index, 10.0) for index in range(19)]
    for index, (temperature, target) in enumerate(samples):
        comfort.track(
            store,
            (utc_start + index * STEP).astimezone(TZ),
            temperature,
            target,
            MARGIN,
            window=False,
            extra=False,
            heating_off=False,
            outdoor=0.0,
            demand=0.0,
            tau=10.0,
        )
    assert _total(store, "warm") == pytest.approx(1.5)
    assert store["checks"] and sum(day["discarded"] for day in store["checks"]) == 0
    assert any("cool1" in day["k"] for day in store["checks"])


def test_utc_is_the_comparison_base() -> None:
    assert comfort._time("2026-01-10T22:00:00+01:00") == datetime(2026, 1, 10, 21, 0, tzinfo=UTC)


async def test_the_coordinator_learn_path_judges_each_room(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """learn() of the real coordinator (snapshot + learn, as live and the replay use) stores each room's sample."""
    set_plant(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    learner = HouseLearner()
    for index in range(3):
        now = START + index * STEP
        coordinator.learn(learner, now, coordinator.snapshot(hass.states.get, now, live=False))
    rooms = coordinator.options["rooms"]
    assert rooms
    for room in rooms:
        store = learner.room(room["area_id"]).comfort
        assert store["at"] is not None, room["area_id"]
        assert store["at"] == (START + 2 * STEP).isoformat()


# -- the sensor -------------------------------------------------------------------------------------


async def test_comfort_sensor_publishes_house_and_rooms(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    set_plant(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id("sensor", "degree_dealer", f"{entry.entry_id}_comfort")
    assert entity_id
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.attributes.get("unit_of_measurement") == "%"
    assert set(state.attributes["house"]) == {"7", "30"}
    assert isinstance(state.attributes["rooms"], list)
    assert "predictions" in state.attributes


def test_cooling_after_a_lowered_target_is_not_too_warm() -> None:
    store = comfort.new_store()
    _feed(store, [(21.0, 21.0)] * 2 + [(20.9, 18.0)] * 12 + [(18.9, 18.0)] * 3)
    assert _total(store, "warm") == 0 and store["fall_at"] is None
    # down once: warmer than that again is too warm
    _feed(store, [(19.5, 18.0)] * 3, start=START + 17 * STEP)
    assert _total(store, "warm") == pytest.approx(2 * 5 / 60)


def test_a_room_that_never_comes_down_is_too_warm_after_a_day() -> None:
    store = comfort.new_store()
    _feed(store, [(21.0, 21.0)] + [(21.0, 18.0)] * (26 * 12))
    assert _total(store, "warm") == pytest.approx(2, abs=0.2)


def test_a_target_raised_a_little_while_the_room_cools_down() -> None:
    store = comfort.new_store()
    _feed(store, [(21.0, 21.0)] * 2 + [(20.8, 16.0)] * 3 + [(20.5, 18.0)] * 12)
    assert _total(store, "warm") == 0
