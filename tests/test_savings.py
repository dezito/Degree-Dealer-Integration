"""What the lower temperatures saved (savings.py): from a room's samples to the year's cost without them."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.template import Template
from pytest_homeassistant.common import MockConfigEntry

from custom_components.degree_dealer import dashboard as dd
from custom_components.degree_dealer.const import CONF_HEAT_PRICE
from custom_components.degree_dealer.control import RoomControl
from custom_components.degree_dealer.learning import HouseLearner, RoomLearner
from custom_components.degree_dealer.model import ReturnTariff, SetbackInputs
from custom_components.degree_dealer.savings import Day, house_lowering, metered, rough_day, saved_days, summary, track_lowering

from .conftest import set_plant

T0 = datetime(2026, 1, 10, 22, 0, tzinfo=UTC)
STEP = timedelta(minutes=5)


def _run(samples: list[tuple[float | None, float | None, float | None]], state: dict | None = None, paused: bool = False) -> tuple[dict, list]:
    """(temperature, setpoint, day temperature) every 5 minutes."""
    state, out = state or {}, []
    for index, (temperature, setpoint, day) in enumerate(samples):
        state, item = track_lowering(state, T0 + index * STEP, temperature, setpoint, day, paused)
        out.append(item)
    return state, out


def test_a_night_counts_until_the_room_is_warm_again() -> None:
    state, out = _run([(21, 21, 21), (21, 18, 21), (20, 18, 21), (19, 18, 21), (19, 21, 21), (20, 21, 21), (20.8, 21, 21), (20.6, 21, 21)])
    assert [item.gap for item in out] == [0, 0, 1, 2, 2, 1, 0, 0]
    assert sum(item.regained for item in out) == pytest.approx(1.8)
    assert [item.recovering for item in out] == [False, False, False, False, True, True, False, False]
    assert state == {}


def test_a_room_that_was_too_cold_already_is_not_credited() -> None:
    _, out = _run([(20, 21, 21), (20, 18, 21), (19, 18, 21)])
    assert [item.gap for item in out] == [0, 0, 1]


def test_heating_up_in_steps_is_heating_up() -> None:
    _, out = _run([(21, 18, 21), (18, 18, 21), (18, 18.5, 21), (18.5, 18.5, 21), (19, 19, 21)])
    assert sum(item.regained for item in out) == pytest.approx(1.0)
    # a room held low, whose temperature moves a little, is not heating up
    _, held = _run([(21, 18, 21), (18, 18, 21), (18.2, 18, 21), (18, 18, 21), (18.4, 18, 21)])
    assert not any(item.regained or item.recovering for item in held)


def test_in_doubt_nothing_is_counted() -> None:
    state, _ = _run([(21, 18, 21), (19, 18, 21)])
    now = T0 + timedelta(minutes=10)
    # a window, the thermostat's window mode or frost, no reading: the lowering is kept, not counted
    for args in ((15, 18, 21, True), (15, 5, 21, False), (None, 18, 21, False), (15, None, 21, False)):
        kept, item = track_lowering(state, now, *args)
        assert item.gap == 0 and {**kept, "aired": None} == {**state, "aired": None}
    # no day temperature to count from, and one already running that nobody has seen for days
    assert track_lowering({}, now, 18, 18, None)[1].gap == 0
    assert track_lowering(state, now + timedelta(days=2), 18, 18, None) == ({}, track_lowering({}, now, 18, 18, None)[1])
    # stored by another version
    assert track_lowering({"seen": "x", "day": "y"}, now, 18, 18, 21)[1].gap == 0


def test_what_a_window_cooled_is_no_saving() -> None:
    state, _ = _run([(21, 18, 21), (19, 18, 21), (19, 21, 21)])
    for minutes, args in ((15, (17, 21, 21, True)), (20, (16, 5, 21, False))):  # a contact, the thermostat's own window mode
        state, item = track_lowering(state, T0 + timedelta(minutes=minutes), *args)
        assert item.gap == 0
    state, item = track_lowering(state, T0 + timedelta(minutes=25), 16, 21, 21)
    assert item.gap == 2  # as before the window
    state, item = track_lowering(state, T0 + timedelta(minutes=30), 17, 21, 21)
    assert item.gap == 1 and item.regained == 1


def test_a_window_nothing_reports_counts_as_a_closed_room() -> None:
    state, gaps = {}, []
    for index, temperature in enumerate([21, 19, 17.5, 17.5, 17.5]):
        state, item = track_lowering(state, T0 + index * timedelta(hours=1), temperature, 17, 21, cooling=0.4)
        gaps.append(item.gap)
    assert gaps == pytest.approx([0, 0.4, 0.8, 1.2, 1.6])
    # found at last: what is counted goes on from there, and warming up lowers it
    state, item = track_lowering(state, T0 + timedelta(hours=5), 16, 17, 21, True, 0.4)
    assert item.gap == 0
    state, item = track_lowering(state, T0 + timedelta(hours=6), 16, 21, 21, cooling=0.4)
    assert item.gap == pytest.approx(1.6)
    state, item = track_lowering(state, T0 + timedelta(hours=7), 17, 21, 21, cooling=0.4)
    assert item.gap == pytest.approx(0.6)


def test_the_heat_put_back_counts_from_the_lowest() -> None:
    _, out = _run([(21, 18, 21), (18.6, 18, 21), (18.6, 21, 21), (18.3, 21, 21), (18.6, 21, 21)])
    assert sum(item.regained for item in out) == pytest.approx(0.3)


def test_a_room_that_settles_below_its_setpoint_stops_counting() -> None:
    _, out = _run([(21.4, 18, 21), (19, 18, 21), (19.5, 21, 21)] + [(20.5, 21, 21)] * 40)
    assert out[10].gap == 0.5 and out[-1].gap == 0


def test_a_temperature_chosen_by_hand_is_the_rooms_own() -> None:
    assert RoomControl(comfort=21.0).usual == 21.0
    assert RoomControl(comfort=21.0, override=16.0).usual == 16.0
    assert RoomControl(comfort=21.0, override=23.0).usual == 21.0
    assert RoomControl(override=16.0).usual is None


def test_a_room_that_never_gets_warm_stops_counting() -> None:
    _, out = _run([(21, 18, 21), (18, 18, 21)] + [(19, 21, 21)] * 200)
    assert out[20].gap == 2 and out[-1].gap == 0


def test_a_room_somebody_turned_down_for_good_stops_counting() -> None:
    room = RoomLearner(day_setpoint=21.0, day_setpoint_at=(T0 - STEP).isoformat())
    assert room.track_lowering(T0, 21, 18, None, True, False)[1].gap == 0
    assert room.track_lowering(T0 + STEP, 18, 18, None, True, False) [1].gap == 3
    gaps = [room.track_lowering(T0 + index * STEP, 18, 18, None, False, False)[1].gap for index in range(2, 60)]
    assert gaps[0] == 3 and gaps[-1] == 0
    # by day the user's own lower setpoint is no lowering
    assert room.track_lowering(T0 + timedelta(hours=8), 17, 16, None, False, False)[1].gap == 0


def test_the_house_is_the_mean_of_its_rooms() -> None:
    _, out = _run([(21, 18, 21), (19, 18, 21)])
    _, nothing = _run([(21, 21, 21)])
    assert house_lowering([(True, out[1]), (False, nothing[0])]) == (1.0, 0.0, 0.0)
    assert house_lowering([(False, nothing[0])]) is None and house_lowering([]) is None


def _record(day: date, **values: float) -> dict[str, Any]:
    return {"date": day.isoformat(), "samples": 288, "indoor": 20.0, "outdoor": 0.0, "lowered": 1.0, "recovering": 0.0, "regained": 0.0, **values}


def _inputs(**overrides: Any) -> SetbackInputs:
    values = dict(comfort=0, outdoor=0, hours=0, ua=200, time_constant=50, heat_up_rate=0, heat_price=1, return_penalty=0, recovery_return_rise=5, min_room_temperature=0)
    return SetbackInputs(**{**values, **overrides})


def test_the_heat_and_the_money_of_a_day() -> None:
    day = date(2026, 1, 10)
    # 200 W/K x 1 K x 24 h = 4.8 kWh
    [plain] = saved_days([(day, _record(day), 90.0)], 200, 50, 0.8, _inputs())
    assert plain == Day(day, 90.0, pytest.approx(4.8), pytest.approx(3.84), 0.0)
    # the heating back up costs return tariff: the stored heat, and the heat loss meanwhile
    inputs = _inputs(return_penalty=10.0)
    [charged] = saved_days([(day, _record(day, regained=2.0, recovering=0.1), 90.0)], 200, 50, 0.8, inputs)
    assert charged.saved_cost == pytest.approx(3.84 - 1.48)  # 29.6 kWh x 5 K x 0.01
    # not known what it costs: no money rather than too much
    record = [(day, _record(day, regained=2.0), 90.0)]
    assert saved_days(record, 200, None, 0.8, inputs)[0].saved_cost is None
    assert saved_days(record, 200, 50, 0.8, _inputs(), tariff_missing=True)[0].saved_cost is None
    assert saved_days(record, 200, None, 0.8, _inputs())[0].saved_cost == pytest.approx(3.84)
    tariff = ReturnTariff(45.0, 40.0, 0.01, forward_temperature=70.0)
    assert saved_days(record, 200, 50, 0.8, _inputs(tariff=tariff, year_kwh=10000.0))[0].saved_cost < 3.84


def test_the_year_the_months_and_the_history() -> None:
    saved = [Day(date(2025, 12, 31), 100, 10, 8.0, 1.0), Day(date(2026, 1, 1), 100, 20, 16.0, 2.0, estimated=True), Day(date(2026, 1, 2), 100, 20, 10.0, 3.0)]
    kwh = {date(2026, 1, 3): 50.0, date(2026, 1, 9): 1.0} | {day.day: day.kwh for day in saved}
    days = metered(kwh, saved, {date(2026, 1, 3): 14.04})
    result = summary(days, 0.8, date(2026, 1, 4))
    # the 3rd has no known saving: its cost counts, and nothing saved; a day in the future does not count
    assert result["year"] == {
        "since": "2026-01-01", "days": 3, "counted": 2, "estimated": 1, "assumed": 0, "kwh": 250, "saved_kwh": 40,
        "cost": 200.0, "cost_without": 226.0, "saved_cost": 26.0, "percent": 17,
    }
    assert result["total"]["days"] == 4 and result["total"]["saved_cost"] == 34.0
    assert [(item["month"], item["days"], item["counted"]) for item in result["months"]] == [("2026-01", 3, 2), ("2025-12", 1, 1)]
    assert result["history"][:2] == [
        {"date": "2026-01-03", "outdoor": 14.0, "setpoint_mean": None, "setpoint_drop": None, "setpoint_assumed": False, "assumed": False, "kwh": 50, "saved_kwh": None, "cost": 40.0, "cost_without": None, "saved_cost": None},
        {"date": "2026-01-02", "outdoor": 3.0, "setpoint_mean": None, "setpoint_drop": None, "setpoint_assumed": False, "assumed": False, "kwh": 100, "saved_kwh": 20, "cost": 80.0, "cost_without": 90.0, "saved_cost": 10.0},
    ]
    assert summary(saved[:1], 0.8, date(2026, 1, 1))["year"] is None
    unknown = summary([Day(date(2026, 1, 1), 100, 20, None)], 0.8, date(2026, 1, 3))["year"]
    assert unknown["saved_cost"] is None and unknown["cost_without"] is None and unknown["saved_kwh"] == 20


def test_a_day_that_was_not_measured_is_a_rough_estimate() -> None:
    day, lowering = date(2026, 1, 10), {"lowered": 1.0, "regained": 0.0, "recovering": 0.0}

    def rough(kwh: float = 100.0, outdoor: float = 0.0, ua: float | None = None, base: float | None = 20.0, inputs: Any = None, missing: bool = False, **more: float) -> Day | None:
        return rough_day(day, kwh, outdoor, 20.0, {**lowering, **more}, ua, base, 50, 0.8, inputs or _inputs(), missing)

    # 80 kWh of heating at 20 K: 4 kWh per K
    assert rough() == Day(day, 100.0, pytest.approx(4.0), pytest.approx(3.2), 0.0, False, True)
    assert rough(base=None).saved_kwh == pytest.approx(4.0)  # a fifth is hot water while that is not known
    # the lower of the two, never more than the day's own heat allows
    assert rough(ua=100).saved_kwh == pytest.approx(2.4) and rough(ua=300).saved_kwh == pytest.approx(4.0)
    assert rough(kwh=10).saved_kwh == 0
    assert rough(outdoor=16.0) is None  # too mild to say anything
    assert rough(regained=2.0, inputs=_inputs(return_penalty=10.0)).saved_cost < 3.2
    assert rough(regained=2.0, missing=True).saved_cost is None


async def test_the_history_without_a_heat_loss_coefficient_or_a_measured_day(hass: HomeAssistant, entry: MockConfigEntry, freezer) -> None:
    freezer.move_to("2026-01-20 12:00:00+00:00")
    set_plant(hass)
    hass.config.currency = "DKK"
    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_HEAT_PRICE: 0.8, "return_penalty": 0.0})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    learner, areas = coordinator.learner, [room["area_id"] for room in entry.options["rooms"]]
    learner.days = [
        {"date": f"2026-01-{day}", "outdoor": outdoor, "samples": 0, "indoor": None, "meter_kwh": None, "source": "statistics"}
        for day, outdoor in ((10, 5.0), (11, 14.0))
    ]
    learner.add_meter_days({"2026-01-09": 90.0, "2026-01-10": 90.0, "2026-01-11": 30.0})
    await coordinator.async_refresh()
    assert coordinator.data.ua is None
    assert all(item["saved_kwh"] is None and item["setpoint_mean"] is None for item in coordinator.data.savings["history"])

    # the thermostats' own setback: 21 to 18 °C from 22:00 to 06:00
    learner.own_setbacks = {area: {str(day): [600.0, 1080.0, 21.0, 18.0] for day in range(7)} for area in areas}
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    warm, day, unknown = coordinator.data.savings["history"]
    assert day["assumed"] and day["setpoint_mean"] == 20.0 and day["setpoint_drop"] == 3.0
    assert 0 < day["saved_kwh"] < 90 * 0.8 / 15 and day["cost_without"] > day["cost"]
    # no heating at 14 °C, and no outdoor temperature on the 9th
    assert "**Saved this year: ≈ " in Template(dd._fill(dd.HISTORY, await hass.async_add_executor_job(dd.load_texts, "en"), saved=er.async_get(hass).async_get_entity_id("sensor", "degree_dealer", f"{entry.entry_id}_lowering_saved"), indoor="", currency="DKK"), hass).async_render(parse_result=False)
    assert warm["saved_kwh"] is None and unknown["saved_kwh"] is None
    assert coordinator.data.savings["total"]["assumed"] == 1
    registry = er.async_get(hass)
    ids = {key: registry.async_get_entity_id("sensor", "degree_dealer", f"{entry.entry_id}_{key}") for key in ("lowering_saved", "indoor_temperature")}
    texts = await hass.async_add_executor_job(dd.load_texts, "en")
    shown = Template(dd._fill(dd.HISTORY, texts, saved=ids["lowering_saved"], indoor=ids["indoor_temperature"], currency="DKK"), hass).async_render(parse_result=False)
    assert "| **10/01** | 5.0° | ≈ 20.0°<br>(-3.0°) | 90.0 | 72.00<br>(≈ " in shown

    # the hourly temperatures showed that the rooms were not lowered that night; part of a day says nothing
    learner.days[0].update(lowered=0.0, recovering=0.0, regained=0.0, samples=288, indoor=21.0, estimated=True)
    await coordinator.async_refresh()
    day = coordinator.data.savings["history"][1]
    assert day["setpoint_mean"] == 21.0 and day["setpoint_drop"] == 0 and day["saved_kwh"] == 0
    learner.days[0].update(lowered=1.0, outdoor_samples=100)
    await coordinator.async_refresh()
    assert coordinator.data.savings["history"][1]["saved_kwh"] is None
    learner.days[0] = {"date": "2026-01-10", "outdoor": 5.0, "samples": 0, "indoor": None, "meter_kwh": None, "source": "statistics"}

    # a day measured before: what the thermostats did by themselves says nothing of it from then on
    learner.days = [{**_record(date(2026, 1, 8)), "setpoint_mean": 20.5}, *learner.days]
    learner.add_meter_days({"2026-01-08": 80.0})
    await coordinator.async_refresh()
    history = {item["date"]: item for item in coordinator.data.savings["history"]}
    assert history["2026-01-10"]["saved_kwh"] is None
    # measured, but no coefficient: from the day's own heat
    assert history["2026-01-08"]["assumed"] and history["2026-01-08"]["saved_kwh"] > 0 and history["2026-01-08"]["setpoint_mean"] == 20.5


def test_every_metered_day_is_in_the_history() -> None:
    learner = HouseLearner(
        days=[{"date": "2026-01-09", "meter_kwh": 100.0}, {"date": "2026-01-10", "meter_kwh": 130.0}, {"date": "2026-01-11", "meter_kwh": 90.0}],
        meter_days={"2025-12-01": 70.0},
    )
    # a dated day, a difference of readings; not a meter that went back
    assert learner.metered_days() == {date(2025, 12, 1): 70.0, date(2026, 1, 10): 30.0}


def _day_of_samples(learner: HouseLearner, day: datetime, known_from: int = 0, known_to: int = 288) -> None:
    for index in range(288):
        low = {"lowered": 1.5, "recovering": 0.0, "_regained": 0.01} if known_from <= index < known_to else {}
        learner.add_sample(day + index * STEP, {"indoor": 20.0, "outdoor": 2.0, **low}, None)


def test_the_learner_keeps_whole_days_and_a_replay_keeps_them_too() -> None:
    start = datetime(2026, 1, 10, tzinfo=UTC)
    learner = HouseLearner(meter_days={"2026-01-10": 80.0, "2026-01-11": 80.0})
    _day_of_samples(learner, start)
    _day_of_samples(learner, start + timedelta(days=1), known_from=200)
    learner.add_sample(start + timedelta(days=2), {"indoor": 20.0}, None)
    first, second = learner.days
    assert (first["lowered"], first["recovering"], first["regained"]) == (1.5, 0.0, 2.88)
    assert not {"lowered", "recovering", "regained", "_regained"} & second.keys()
    assert [day for day, _, _ in learner.lowering_days()] == [date(2026, 1, 10)]
    live = HouseLearner.from_dict(learner.to_dict())
    whole = {"date": "2026-01-10", "samples": 288, "indoor": 20.5, "outdoor": 1.0, "lowered": 0.2, "recovering": 0.0, "regained": 0.1}
    replayed = HouseLearner(days=[whole, {"date": "2026-01-11"}])
    replayed.keep_lowering(live)
    assert replayed.days[0]["lowered"] == 1.5 and replayed.days[0]["indoor"] == 20.5 and "lowered" not in replayed.days[1]
    # a day the statistics have only in part, or not at all, is the one measured
    for days in ([{"date": "2026-01-10", "samples": 0, "indoor": None, "outdoor": 1.0, "meter_kwh": 7.0}], [{"date": "2026-01-09"}]):
        replayed = HouseLearner(days=days, meter_days=learner.meter_days)
        replayed.keep_lowering(live)
        assert replayed.days == sorted(replayed.days, key=lambda day: day["date"])
        assert [day for day, _, _ in replayed.lowering_days()] == [date(2026, 1, 10)]


def test_a_replay_adds_the_setpoints_to_a_day_measured_before() -> None:
    live = HouseLearner(days=[_record(date(2026, 1, 10)), _record(date(2026, 1, 11))])
    replayed = HouseLearner(days=[
        {"date": "2026-01-10", "samples": 100, "indoor": 20.0, "outdoor": 2.0, "setpoint_mean": 20.4, "setpoint_drop": 2.0},
        {"date": "2026-01-11", "samples": 288, "indoor": 20.0, "outdoor": 2.0, "setpoint_mean": 20.6},
    ])
    replayed.keep_lowering(live)
    assert [(day["lowered"], day["setpoint_mean"]) for day in replayed.days] == [(1.0, 20.4), (1.0, 20.6)]


def test_hours_without_samples_are_not_lowered() -> None:
    learner = HouseLearner()
    _day_of_samples(learner, datetime(2026, 1, 10, tzinfo=UTC), known_to=216)
    learner.add_sample(datetime(2026, 1, 11, tzinfo=UTC), {"indoor": 20.0}, None)
    assert learner.days[0]["lowered"] == pytest.approx(1.5 * 0.75)


@pytest.mark.freeze_time("2026-01-20 12:00:00+00:00")
async def test_the_sensors_show_the_year(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    set_plant(hass)
    hass.config.currency = "DKK"
    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_HEAT_PRICE: 0.8, "manual_heat_loss_coefficient": 200.0, "return_penalty": 0.0})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    registry = er.async_get(hass)

    def state(key: str) -> Any:
        return hass.states.get(registry.async_get_entity_id("sensor", "degree_dealer", f"{entry.entry_id}_{key}"))

    assert state("lowering_saved").state == "unknown" and state("lowering_saved").attributes["year"] is None
    coordinator = entry.runtime_data
    coordinator.learner.days = [_record(date(2026, 1, 10)), _record(date(2026, 1, 11))]
    coordinator.learner.add_meter_days({"2026-01-10": 90.0, "2026-01-11": 90.0})
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert float(state("lowering_saved").state) == pytest.approx(7.68)
    assert float(state("cost_without_lowering").state) == pytest.approx(151.68)
    assert state("lowering_saved").attributes["unit_of_measurement"] == "DKK"
    texts = await hass.async_add_executor_job(dd.load_texts, "en")
    shown = Template(dd._fill(dd.HISTORY, texts, saved=state("lowering_saved").entity_id, indoor=state("indoor_temperature").entity_id, currency="DKK"), hass).async_render(parse_result=False)
    assert "**Saved this year: 7.68 DKK** (9.6 kWh, 5 %)" in shown
    assert "| **11/01** | 0.0° | - | 90.0 | 72.00<br>(75.84) | 3.84<br>(4.8 kWh) |\n| **10/01** |" in shown
    # the older days are folded away, and the table before it ends with an empty line
    assert "See more history" not in shown
    before, _, after = shown.partition("<details><summary><b>Total 180.0 kWh 144.00 DKK (Saving 7.68)</b></summary>")
    assert before.rstrip(" ").endswith("\n\n") and after.startswith("\n\n| Month")
    assert "| **2026-01** | 2/2 | 180.0 | 144.00<br>(151.68) | 7.68<br>(9.6 kWh) |\n| **Total** | 2/2 |" in shown


async def test_the_snapshot_has_the_day_temperature_live_and_from_the_history(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    from custom_components.degree_dealer.const import ROOM_AREA

    set_plant(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    area = next(iter(coordinator.room_climates()))
    room = coordinator.control.room(area)
    coordinator.control.enabled = True
    room.comfort, room.target = 21.5, 18.0
    now = datetime.now(UTC)

    def day(snapshot: Any) -> float | None:
        return next(reading.day_temperature for config, reading in snapshot.rooms if config[ROOM_AREA] == area)

    assert day(coordinator.snapshot(hass.states.get, now, live=True)) == 21.5
    climate = coordinator.room_climates()[area]
    for controlling, expected in ((True, 20.5), (False, None)):
        hass.states.async_set(climate, "heat", {"controlling": controlling, "temperature": 18.0, "day_temperature": 20.5})
        assert day(coordinator.snapshot(hass.states.get, now)) == expected
