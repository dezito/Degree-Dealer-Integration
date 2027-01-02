"""The night's setback plan: fixed before the night, kept through it, and the switch that tries depths."""
from __future__ import annotations

import dataclasses
from datetime import datetime, timedelta

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.degree_dealer.const import CONF_NIGHT_END, CONF_NIGHT_START, DEFAULT_HEAT_UP_RATE
from custom_components.degree_dealer.coordinator import night_plan as night_plan_module
from custom_components.degree_dealer.learning import HouseLearner, RoomLearner, day_setpoint
from custom_components.degree_dealer.model import SetbackOption
from custom_components.degree_dealer.nights import HeatUp, new_night

from .conftest import OUTDOOR, set_climate, set_plant

SETBACK = "sensor.degree_dealer_night_setback"
SWITCH = "switch.degree_dealer_try_setbacks"


def _at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 1, day, hour, minute, tzinfo=dt_util.get_default_time_zone())


async def _setup(hass: HomeAssistant, entry, freezer, when: datetime) -> None:
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_NIGHT_START: "21:00:00", CONF_NIGHT_END: "07:00:00"}
    )
    freezer.move_to(when)
    set_plant(hass, outdoor=0)
    set_climate(hass, "climate.living_trv", 22.0, 22.0, "idle")
    set_climate(hass, "climate.bath_trv", 22.0, 22.0, "idle")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def _refresh(hass: HomeAssistant, entry, freezer, when: datetime) -> None:
    freezer.move_to(when)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()


async def _switch(hass: HomeAssistant, on: bool) -> None:
    await hass.services.async_call("switch", "turn_on" if on else "turn_off", {"entity_id": SWITCH}, blocking=True)
    await hass.async_block_till_done()


async def test_test_depth_is_fixed_before_the_night_and_kept(hass: HomeAssistant, entry, freezer) -> None:
    await _setup(hass, entry, freezer, _at(10, 18))
    await _switch(hass, True)
    assert hass.states.get(SWITCH).state == "on"
    # before the deciding time: the depth the plan would get, not fixed yet
    state = hass.states.get(SETBACK)
    assert float(state.state) == 1.0
    assert (state.attributes["mode"], state.attributes["preview_mode"]) == ("preview", "test")
    assert state.attributes["decided_at"] is None
    assert entry.runtime_data.learner.night_plan is None

    # an hour before the night: fixed
    await _refresh(hass, entry, freezer, _at(10, 20, 5))
    state = hass.states.get(SETBACK)
    assert float(state.state) == 1.0
    assert state.attributes["mode"] == "test"
    assert state.attributes["preview_mode"] is None
    # nothing learnt: 1 K at the default 1 K/h, plus 30 minutes; for the owner's own automation warm when the night ends
    assert entry.runtime_data.data.heat_up_rate == DEFAULT_HEAT_UP_RATE == 1.0
    assert datetime.fromisoformat(state.attributes["recovery_start"]) == _at(11, 5, 30)
    assert (state.attributes["heat_after"], datetime.fromisoformat(state.attributes["warm_at"])) == (False, _at(11, 7))
    plan = dict(entry.runtime_data.learner.night_plan)

    # switching off in the night does not move tonight's depth
    freezer.move_to(_at(10, 23))
    await _switch(hass, False)
    await _refresh(hass, entry, freezer, _at(10, 23))
    assert float(hass.states.get(SETBACK).state) == 1.0
    assert hass.states.get(SETBACK).attributes["mode"] == "test"

    # a restart in the night keeps it
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.learner.night_plan == plan
    assert float(hass.states.get(SETBACK).state) == 1.0

    # after the night the plan is gone; exploring is off and the house model is not learnt, so
    # there is nothing for the next night yet
    await _refresh(hass, entry, freezer, _at(11, 8))
    assert entry.runtime_data.learner.night_plan is None
    state = hass.states.get(SETBACK)
    assert state.state == "unknown"
    assert (state.attributes["mode"], state.attributes["preview_mode"]) == (None, None)


async def test_no_test_night_without_the_nights_outdoor_temperature(hass: HomeAssistant, entry, freezer) -> None:
    # AGENTS.md: without the night's outdoor temperature there is no setback below comfort. No usable humidity
    # means the mould limit does not raise the minimum either, so the test depth must not be chosen on its own.
    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_NIGHT_START: "21:00:00", CONF_NIGHT_END: "07:00:00"})
    freezer.move_to(_at(10, 18))
    set_plant(hass, outdoor=0)
    hass.states.async_remove(OUTDOOR)  # no outdoor temperature, no weather entity either
    hass.states.async_set("sensor.living_humidity", "unavailable", {"unit_of_measurement": "%"})  # no usable humidity
    set_climate(hass, "climate.living_trv", 22.0, 22.0, "idle")
    set_climate(hass, "climate.bath_trv", 22.0, 22.0, "idle")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await _switch(hass, True)
    await _refresh(hass, entry, freezer, _at(10, 20, 5))  # the depth would be fixed now
    state = hass.states.get(SETBACK)
    assert state.attributes["mode"] != "test"
    assert entry.runtime_data.learner.night_plan is None
    assert "outdoor_temperature" in entry.runtime_data.data.setback_missing  # the existing reason


async def test_no_plan_when_started_in_the_middle_of_the_night(hass: HomeAssistant, entry, freezer) -> None:
    # also a few minutes in: the automation has applied its own setback at the start
    await _setup(hass, entry, freezer, _at(10, 21, 5))
    await _switch(hass, True)
    state = hass.states.get(SETBACK)
    # the automation keeps its own value rather than a depth decided in the middle of the night
    assert state.state == "unknown"
    assert state.attributes["recovery_start"] is None
    assert entry.runtime_data.learner.night_plan is None


async def test_advice_is_the_best_depth_within_the_cap(hass: HomeAssistant, entry, freezer) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, "manual_heat_loss_coefficient": 200.0})
    await _setup(hass, entry, freezer, _at(10, 18))
    coordinator = entry.runtime_data
    for room in coordinator.learner.rooms.values():
        room.time_constant = 30.0
    # 1.5 K left the house cold on two mornings: 1 K is the deepest allowed
    # three recent nights measured the heat-up rate (1 K/h): learnt, the 1 K cap is lifted
    coordinator.learner.nights = [
        {"start": _at(day, 21).isoformat(), "end": _at(day + 1, 7).isoformat(), "depth": 1.0, "valid": True,
         "comfort_reached": True, "heat_up_rate": 1.0}
        for day in (5, 6, 7)
    ] + [
        {"start": _at(day, 21).isoformat(), "depth": 1.5, "valid": True, "comfort_reached": False} for day in (8, 9)
    ]
    await _refresh(hass, entry, freezer, _at(10, 20, 30))
    data = coordinator.data
    assert (data.heat_up_rate, data.heat_up_rate_learnt) == (1.0, True)
    assert data.depth_cap == 1.0
    plan = coordinator.learner.night_plan
    assert plan is not None and plan["mode"] == "advice"
    assert plan["rate_learnt"] is True
    # the model alone would go deeper; the night gets the best depth within the cap
    assert data.model_best > 1.0
    assert plan["depth"] == 1.0


async def test_a_test_depth_that_cannot_be_recovered_is_skipped(hass: HomeAssistant, entry, freezer, monkeypatch) -> None:
    # 10 h night at 0.3 K/h: only 2 K leaves two hours to cool (3 K needs 10 h of heating)
    monkeypatch.setattr(
        "custom_components.degree_dealer.coordinator.coordinator.learnt_heat_up", lambda nights, now: HeatUp(0.3, None, None, 3)
    )
    hass.config_entries.async_update_entry(entry, options={**entry.options, "manual_heat_loss_coefficient": 200.0})
    await _setup(hass, entry, freezer, _at(10, 18))
    await _switch(hass, True)
    coordinator = entry.runtime_data
    for room in coordinator.learner.rooms.values():
        room.time_constant = 30.0
    coordinator.learner.nights = [
        {"start": _at(day, 21).isoformat(), "depth": depth, "valid": True} for day in (1, 2, 3, 4, 5, 6) for depth in (1.0, 2.0)
    ][:6]
    await _refresh(hass, entry, freezer, _at(10, 20, 30))
    assert (coordinator.data.heat_up_rate, coordinator.data.heat_up_rate_learnt) == (0.3, True)
    plan = coordinator.learner.night_plan
    # 1 K and 2 K have their three nights; 3 K is skipped, so the model picks
    assert plan is not None and plan["mode"] == "advice"


async def test_the_switch_is_stored(hass: HomeAssistant, entry, freezer, hass_storage) -> None:
    await _setup(hass, entry, freezer, _at(10, 12))
    assert hass.states.get(SWITCH).state == "off"
    await _switch(hass, True)
    assert hass_storage[f"degree_dealer.{entry.entry_id}"]["data"]["exploring"] is True
    await _switch(hass, False)
    assert hass_storage[f"degree_dealer.{entry.entry_id}"]["data"]["exploring"] is False


async def test_learn_from_history_keeps_the_nights_and_the_plan(hass: HomeAssistant, entry, freezer) -> None:
    await _setup(hass, entry, freezer, _at(10, 20, 30))
    await _switch(hass, True)
    coordinator = entry.runtime_data
    await _refresh(hass, entry, freezer, _at(10, 20, 30))
    plan = dict(coordinator.learner.night_plan)
    nights = [{"date": "2026-01-09", "start": _at(9, 21).isoformat(), "depth": 1.0, "valid": True}]
    coordinator.learner.nights = list(nights)
    await hass.services.async_call("button", "press", {"entity_id": "button.degree_dealer_learn_from_history"}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    learner = coordinator.learner
    assert learner.history["status"] == "no_recorder"
    assert (learner.exploring, learner.night_plan, learner.nights) == (True, plan, nights)


async def test_learning_again_after_the_night_keeps_its_plan(hass: HomeAssistant, entry, freezer, monkeypatch) -> None:
    # in the watch after the night the plan is gone; the record being finished still has it
    await _setup(hass, entry, freezer, _at(11, 8))
    coordinator = entry.runtime_data
    planned = _at(11, 5, 30).isoformat()
    coordinator.learner.night = new_night(_at(10, 21), _at(11, 7), 22.0, 22.0, "test", planned, True)

    async def replay(hass: HomeAssistant, coordinator) -> HouseLearner:  # type: ignore[no-untyped-def]
        return HouseLearner(comfort=22.0, night=new_night(_at(10, 21), _at(11, 7), 22.0, 22.0, None))

    monkeypatch.setattr("custom_components.degree_dealer.history.async_learn_from_history", replay)
    await coordinator.async_learn_from_history()
    assert coordinator.learner.night["plan"] == "test"
    assert coordinator.learner.night["planned_recovery"] == planned
    assert coordinator.learner.night["rate_learnt"] is True


async def test_tests_stop_at_the_first_depth_that_loses_once_the_return_rise_is_learnt(
    hass: HomeAssistant, entry, freezer, monkeypatch
) -> None:
    await _setup(hass, entry, freezer, _at(10, 18))
    await _switch(hass, True)
    coordinator = entry.runtime_data
    seen: list[float | None] = []
    real = night_plan_module.choose_test_depth

    def spy(nights, cap, losing=None):  # type: ignore[no-untyped-def]
        seen.append(losing)
        return real(nights, cap, losing)

    monkeypatch.setattr(night_plan_module, "choose_test_depth", spy)

    def option(depth: float, net: float) -> SetbackOption:
        return SetbackOption(depth, 20.0, 1.0, max(net, 0.0), max(-net, 0.0), 2.0)

    # saving less than the minimum is no limit, only a loss is; 3 K loses more but 2 K is the first
    options = [option(1.0, 0.5), option(1.5, 0.01), option(2.0, -0.1), option(2.5, 0.2), option(3.0, -0.4)]
    now = _at(10, 18)
    for learnt, setback_options, expected in ((True, options, 2.0), (False, options, None), (True, [], None)):
        data = dataclasses.replace(coordinator.data, return_rise_learnt=learnt, setback_options=setback_options)
        calls = len(seen)
        coordinator._plan_night(data, now)
        assert len(seen) == calls + 1 and seen[-1] == expected, (learnt, expected)


async def test_only_the_shallowest_test_while_the_heat_up_rate_is_guessed(hass: HomeAssistant, entry, freezer) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, "manual_heat_loss_coefficient": 200.0})
    await _setup(hass, entry, freezer, _at(10, 18))
    await _switch(hass, True)
    coordinator = entry.runtime_data
    for room in coordinator.learner.rooms.values():
        room.time_constant = 30.0
    coordinator.learner.nights = [{"start": _at(day, 21).isoformat(), "depth": 1.0, "valid": True} for day in (7, 8, 9)]
    await _refresh(hass, entry, freezer, _at(10, 20, 30))
    assert coordinator.data.heat_up_rate_learnt is False
    # 1 K has its three nights; 2 and 3 K wait for a learnt heat-up rate, so the model picks,
    # and no deeper than 1 K either: its start time rests on the same guess
    assert coordinator.data.depth_cap == 1.0
    assert coordinator.data.model_best > 1.0
    plan = coordinator.learner.night_plan
    assert (plan["mode"], plan["depth"]) == ("advice", 1.0)
    # its start rests on the guess: the night does not judge comfort
    assert plan["rate_learnt"] is False
    await _refresh(hass, entry, freezer, _at(10, 21, 5))
    assert coordinator.learner.night["rate_learnt"] is False


async def test_a_finished_replay_without_a_record_of_the_night_keeps_the_live_one(hass: HomeAssistant, entry, freezer, monkeypatch) -> None:
    await _setup(hass, entry, freezer, _at(10, 22))
    coordinator = entry.runtime_data
    live = new_night(_at(10, 21), _at(11, 7), 22.0, 22.0, "test", _at(11, 5, 30).isoformat())
    coordinator.learner.night = live

    async def replay(hass: HomeAssistant, coordinator) -> HouseLearner:  # type: ignore[no-untyped-def]
        return HouseLearner(history={"status": "done"})

    monkeypatch.setattr("custom_components.degree_dealer.history.async_learn_from_history", replay)
    await coordinator.async_learn_from_history()
    assert coordinator.learner.history["status"] == "done"
    assert coordinator.learner.night == live


async def test_learning_again_keeps_the_night_being_recorded(hass: HomeAssistant, entry, freezer) -> None:
    # no recorder: the replay has no record of the night, the live one is kept
    await _setup(hass, entry, freezer, _at(10, 22))
    coordinator = entry.runtime_data
    live = new_night(_at(10, 21), _at(11, 7), 22.0, 22.0, "test", _at(11, 5, 30).isoformat())
    coordinator.learner.night = live
    await coordinator.async_learn_from_history()
    assert coordinator.learner.history["status"] == "no_recorder"
    assert coordinator.learner.night is not None
    assert coordinator.learner.night["planned_recovery"] == live["planned_recovery"]


def test_learner_records_a_night_only_from_its_start() -> None:
    learner = HouseLearner(comfort=22.0)
    window = (_at(10, 21), _at(11, 7))
    # a restart in the middle of the night: the house is no longer at its day temperature
    learner.observe_night(_at(10, 23), window, 21.0, 21.0, 30.0, 0.0, False, 0.3)
    assert learner.night is None
    learner.observe_night(_at(10, 21, 10), window, 22.0, 21.0, 30.0, 0.0, False, 0.3)
    assert learner.night is not None
    learner.observe_night(_at(10, 23), window, 21.5, 21.0, 30.0, 0.0, False, 0.3)
    # stored and read back in the middle of the night
    learner = HouseLearner.from_dict(learner.to_dict())
    assert learner.night is not None
    # the watch after the night ends: the record is finished
    learner.observe_night(_at(11, 11), None, 22.0, 22.0, 30.0, 0.0, False, 0.3)
    assert learner.night is None
    assert [night["date"] for night in learner.nights] == ["2026-01-10"]
    assert learner.nights[0]["depth"] == 1.0


def test_a_plan_stored_by_another_version_is_dropped() -> None:
    assert HouseLearner.from_dict({"night_plan": {"start": _at(10, 21).isoformat(), "depth": 1.0}}).night_plan is None
    plan = {
        "start": _at(10, 21).isoformat(),
        "end": _at(11, 7).isoformat(),
        "depth": 1.0,
        "mode": "test",
        "recovery_start": _at(11, 5, 30).isoformat(),
        "decided_at": _at(10, 20, 5).isoformat(),
    }
    assert HouseLearner.from_dict({"night_plan": plan}).night_plan == plan


def test_a_night_stored_by_another_version_is_dropped() -> None:
    learner = HouseLearner(comfort=22.0, night={"start": _at(10, 21).isoformat()})
    learner.observe_night(_at(10, 22), (_at(10, 21), _at(11, 7)), 21.0, 21.0, 30.0, 0.0, False, 0.3)
    assert learner.night is None
    learner.night = {"start": _at(9, 21).isoformat()}
    learner.observe_night(_at(10, 22), (_at(10, 21), _at(11, 7)), 21.0, 21.0, 30.0, 0.0, False, 0.3)
    assert (learner.night, learner.nights) == (None, [])


async def test_a_gradual_heat_up_does_not_move_the_comfort(hass: HomeAssistant, entry, freezer) -> None:
    """The comfort is learnt only from setpoints that have been unchanged for three hours."""
    await _setup(hass, entry, freezer, _at(10, 12))
    learner = entry.runtime_data.learner
    learner.comfort = 22.0
    # the morning steps: 20.5 -> 21 -> 21.5 -> 22, half an hour apart
    for hour, minute, setpoint in ((13, 0, 20.5), (13, 30, 21.0), (14, 0, 21.5), (14, 30, 22.0)):
        set_climate(hass, "climate.living_trv", 21.0, setpoint, "heating")
        set_climate(hass, "climate.bath_trv", 21.0, setpoint, "heating")
        await _refresh(hass, entry, freezer, _at(10, hour, minute))
    assert learner.comfort == 22.0
    # then at 23 from 15:00: learnt again only after three steady hours
    set_climate(hass, "climate.living_trv", 21.0, 23.0, "heating")
    set_climate(hass, "climate.bath_trv", 21.0, 23.0, "heating")
    await _refresh(hass, entry, freezer, _at(10, 15))
    await _refresh(hass, entry, freezer, _at(10, 17, 55))
    assert learner.comfort == 22.0
    await _refresh(hass, entry, freezer, _at(10, 18, 5))
    assert learner.comfort > 22.0


async def test_the_night_sets_back_from_the_day_setpoint_of_its_plan(hass: HomeAssistant, entry, freezer) -> None:
    """The comfort is the mean day setpoint now, not the learnt one that lags it by hours; once the
    plan is fixed the one it was fixed with, and the night is recorded from the one before it."""
    await _setup(hass, entry, freezer, _at(10, 18))
    coordinator = entry.runtime_data
    learner = coordinator.learner
    learner.comfort = 21.0  # learnt from the afternoon
    await _switch(hass, True)  # a test night: a plan without a learnt model
    await _refresh(hass, entry, freezer, _at(10, 18, 5))
    assert coordinator.data.comfort == 22.0
    # the evening raised to 23 °C
    set_climate(hass, "climate.living_trv", 22.0, 23.0, "heating")
    await _refresh(hass, entry, freezer, _at(10, 20))
    assert coordinator.data.comfort == 22.5
    # the living room aired as the plan is fixed (its window open, its thermostat in window mode
    # at 7 °C): it counts with its day setpoint
    hass.states.async_set("binary_sensor.living_window", "on")
    set_climate(hass, "climate.living_trv", 22.0, 7.0, "idle")
    await _refresh(hass, entry, freezer, _at(10, 20, 5))
    assert coordinator.data.comfort == 22.5
    assert learner.night_plan["comfort"] == 22.5
    # fixed: a setpoint changed before the night does not move it
    hass.states.async_set("binary_sensor.living_window", "off")
    set_climate(hass, "climate.living_trv", 22.0, 24.0, "heating")
    await _refresh(hass, entry, freezer, _at(10, 20, 30))
    assert coordinator.data.comfort == 22.5
    set_climate(hass, "climate.living_trv", 22.0, 23.0, "heating")
    await _refresh(hass, entry, freezer, _at(10, 20, 55))
    assert learner.day_setpoint == 22.5
    # the night: the setpoints down to 21 °C, the comfort stays the plan's
    set_climate(hass, "climate.living_trv", 22.5, 21.0, "idle")
    set_climate(hass, "climate.bath_trv", 22.5, 21.0, "idle")
    await _refresh(hass, entry, freezer, _at(10, 21, 5))
    assert coordinator.data.comfort == 22.5
    assert learner.night["comfort"] == 22.5
    await _refresh(hass, entry, freezer, _at(10, 23))
    assert coordinator.data.comfort == 22.5
    # a plan stored by an earlier version has no comfort: the day setpoint before the night
    learner.night_plan = {key: value for key, value in learner.night_plan.items() if key != "comfort"}
    learner.day_setpoint = 22.0
    await _refresh(hass, entry, freezer, _at(10, 23, 5))
    assert coordinator.data.comfort == 22.0


async def test_a_room_kept_at_frost_counts_at_frost(hass: HomeAssistant, entry, freezer) -> None:
    """A room kept at frost counts in the comfort as in the night's own setpoint: a night without a
    setback is recorded as one (the comfort is the night's start)."""
    await _setup(hass, entry, freezer, _at(10, 18))
    coordinator = entry.runtime_data
    learner = coordinator.learner
    learner.comfort = 21.0
    # put to frost without an open window: at once (also less than an hour before the night)
    set_climate(hass, "climate.bath_trv", 15.0, 7.0, "idle")
    await _refresh(hass, entry, freezer, _at(10, 18, 30))
    assert coordinator.data.comfort == 14.5
    await _refresh(hass, entry, freezer, _at(10, 20, 55))
    await _refresh(hass, entry, freezer, _at(10, 21, 5))
    assert learner.night["comfort"] == learner.night["setpoint_start"] == 14.5
    # every thermostat at frost: the house is kept at frost, no setback (not the learnt comfort)
    set_climate(hass, "climate.living_trv", 15.0, 7.0, "idle")
    await _refresh(hass, entry, freezer, _at(11, 9))
    await _refresh(hass, entry, freezer, _at(11, 10, 5))
    assert coordinator.data.comfort == 7.0
    assert coordinator.data.depth_cap in (None, 0.0)


def test_a_room_counts_with_its_day_setpoint_for_an_hour() -> None:
    room = RoomLearner()
    room.track_day_setpoint(_at(10, 20), 22.0, False)
    # one in the night, or below DROP_SETPOINT_MIN, is no day setpoint
    room.track_day_setpoint(_at(10, 20, 1), 21.0, True)
    room.track_day_setpoint(_at(10, 20, 2), 7.0, False)
    room = RoomLearner.from_dict(room.to_dict())
    assert room.day_value(_at(10, 20, 5), 23.0) == 23.0
    assert room.day_value(_at(10, 20, 5), 7.0, window_open=True) == 22.0  # window mode
    assert room.day_value(_at(10, 20, 5), 7.0) == 7.0  # put to frost
    assert room.day_value(_at(10, 20, 5), None) == 22.0  # the thermostat does not answer
    assert room.day_value(_at(10, 21, 1), 7.0, window_open=True) == 7.0  # open for over an hour
    assert room.day_value(_at(10, 21, 1), None) is None
    assert room.day_value(_at(10, 19, 55), 7.0, window_open=True) == 7.0  # stored after now
    assert RoomLearner(day_setpoint="x", day_setpoint_at=_at(10, 20).isoformat()).day_value(_at(10, 20, 5), 7.0, True) == 7.0
    assert RoomLearner(day_setpoint=22.0, day_setpoint_at="x").day_value(_at(10, 20, 5), None) is None
    assert day_setpoint([23.0, 22.0, None]) == 22.5
    assert day_setpoint([None]) is None


def test_the_night_is_recorded_from_the_day_setpoint_before_it() -> None:
    learner = HouseLearner(comfort=22.0)
    window = (_at(10, 21), _at(11, 7))
    learner.track_day_setpoint(_at(10, 20, 55), 23.0, False)
    # a sample in the night, or one without a day setpoint, does not move it
    learner.track_day_setpoint(_at(10, 21), 21.0, True)
    learner.track_day_setpoint(_at(10, 21), None, False)
    learner = HouseLearner.from_dict(learner.to_dict())
    assert (learner.day_setpoint, learner.night_comfort(window[0])) == (23.0, 23.0)
    learner.observe_night(_at(10, 21, 10), window, 22.5, 21.0, 30.0, 0.0, False, 0.3)
    assert learner.night["comfort"] == 23.0
    learner.observe_night(_at(11, 11), None, 23.0, 23.0, 30.0, 0.0, False, 0.3)
    assert learner.nights[0]["depth"] == 2.0


def test_setpoints_lowered_before_the_night_do_not_lower_its_comfort() -> None:
    """An automation that lowers the setpoints before the night window: not below the plan's."""
    start = _at(10, 21)
    learner = HouseLearner(comfort=21.5, day_setpoint=21.0, day_setpoint_at=_at(10, 20, 55).isoformat())
    learner.night_plan = {"start": start.isoformat(), "comfort": 22.0}
    assert learner.night_comfort(start) == 22.0
    learner.day_setpoint = 23.0  # raised after the plan was fixed
    assert learner.night_comfort(start) == 23.0
    learner.night_plan = {"start": _at(9, 21).isoformat(), "comfort": 25.0}  # an earlier night's
    assert learner.night_comfort(start) == 23.0


def test_an_old_or_unreadable_day_setpoint_is_not_the_night_comfort() -> None:
    start = _at(10, 21)
    # more than an hour before the night (the house was off, or the update stopped): the learnt comfort
    learner = HouseLearner(comfort=22.0, day_setpoint=23.0, day_setpoint_at=_at(10, 19, 55).isoformat())
    assert learner.night_comfort(start) == 22.0
    learner.day_setpoint_at = _at(10, 21, 5).isoformat()  # after the start
    assert learner.night_comfort(start) == 22.0
    assert HouseLearner.from_dict({"comfort": 22.0, "day_setpoint": "23", "day_setpoint_at": 5}).night_comfort(start) == 22.0
    learner = HouseLearner.from_dict({"comfort": 22.0, "day_setpoint": 23.0, "day_setpoint_at": "not a time"})
    assert learner.night_comfort(start) == 22.0


async def test_a_room_whose_heating_is_off_is_left_out_at_once(hass: HomeAssistant, entry, freezer) -> None:
    await _setup(hass, entry, freezer, _at(10, 18))
    coordinator = entry.runtime_data
    set_climate(hass, "climate.living_trv", 22.0, 23.0, "heating")
    await _refresh(hass, entry, freezer, _at(10, 18, 5))
    assert coordinator.data.comfort == 22.5
    # switched off: no setpoint, left out at once (as in the night's own setpoint)
    hass.states.async_set("climate.bath_trv", "off", {"current_temperature": 22.0, "temperature": 22.0})
    await _refresh(hass, entry, freezer, _at(10, 18, 10))
    assert coordinator.data.comfort == 23.0
    # one that does not answer counts with its day setpoint for an hour
    set_climate(hass, "climate.bath_trv", 22.0, 22.0, "idle")
    await _refresh(hass, entry, freezer, _at(10, 18, 15))
    hass.states.async_set("climate.bath_trv", "unavailable", {})
    await _refresh(hass, entry, freezer, _at(10, 18, 20))
    assert coordinator.data.comfort == 22.5
    await _refresh(hass, entry, freezer, _at(10, 19, 20))
    assert coordinator.data.comfort == 23.0


def test_a_thermostat_that_does_not_answer_starts_the_night_from_its_day_setpoint() -> None:
    """The night's setpoint counts the same rooms as its comfort: one that does not answer as the
    night starts starts from its day setpoint, and its first value is a change from it."""
    learner = HouseLearner(comfort=20.0)
    window = (_at(10, 21), _at(11, 7))
    learner.room("living").track_day_setpoint(_at(10, 20, 55), 22.0, False)
    learner.room("bath").track_day_setpoint(_at(10, 20, 55), 20.0, False)
    learner.track_day_setpoint(_at(10, 20, 55), 21.0, False)
    rooms = {"living": (21.5, 21.0, False, False), "bath": (21.0, None, False, False)}
    learner.observe_night(_at(10, 21, 5), window, 21.25, 21.0, 30.0, 0.0, False, 0.3, 21.0, rooms)
    assert (learner.night["comfort"], learner.night["setpoint_start"]) == (21.0, 20.5)
    assert learner.night["room_start"]["bath"] == [21.0, 20.0]
    # back, set back by 1 K like the others
    rooms = {"living": (21.0, 21.0, False, False), "bath": (20.5, 19.0, False, False)}
    learner.observe_night(_at(10, 23), window, 20.75, 20.0, 30.0, 0.0, False, 0.3, 20.0, rooms)
    learner.observe_night(_at(11, 11), None, 22.0, 21.0, 30.0, 0.0, False, 0.3)
    assert learner.nights[0]["depth"] == 1.0


def test_a_switched_off_room_has_no_day_setpoint() -> None:
    room = RoomLearner()
    room.track_day_setpoint(_at(10, 20), 22.0, False)
    room.track_day_setpoint(_at(10, 20, 5), None, False, heating_off=True)
    assert (room.day_setpoint, room.day_value(_at(10, 20, 10), None)) == (None, None)


async def test_a_restart_in_the_night_keeps_its_comfort(hass: HomeAssistant, entry, freezer) -> None:
    """Stored and read back in the night: the plan's comfort, the night record and the rooms' day
    setpoints, and the night is finished from them."""
    await _setup(hass, entry, freezer, _at(10, 18))
    coordinator = entry.runtime_data
    await _switch(hass, True)
    set_climate(hass, "climate.living_trv", 22.0, 23.0, "heating")
    for when in (_at(10, 20), _at(10, 20, 5), _at(10, 20, 55)):
        await _refresh(hass, entry, freezer, when)
    assert coordinator.learner.night_plan["comfort"] == 22.5
    set_climate(hass, "climate.living_trv", 22.5, 21.5, "idle")
    set_climate(hass, "climate.bath_trv", 22.5, 20.5, "idle")
    await _refresh(hass, entry, freezer, _at(10, 21, 5))
    plan, night = dict(coordinator.learner.night_plan), dict(coordinator.learner.night)
    assert night["comfort"] == 22.5

    freezer.move_to(_at(10, 23))
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    assert coordinator.learner.night_plan == plan
    assert coordinator.learner.night["comfort"] == 22.5
    assert coordinator.data.comfort == 22.5
    assert {room.day_setpoint for room in coordinator.learner.rooms.values()} == {23.0, 22.0}
    # the morning back at the day setpoints, the watch ends: recorded 1.5 K deep (22.5 - 21)
    set_climate(hass, "climate.living_trv", 22.5, 23.0, "heating")
    set_climate(hass, "climate.bath_trv", 22.5, 22.0, "heating")
    await _refresh(hass, entry, freezer, _at(11, 6))
    await _refresh(hass, entry, freezer, _at(11, 11))
    assert coordinator.learner.night is None
    record = coordinator.learner.nights[-1]
    assert (record["date"], record["depth"], record["setpoint_morning"]) == ("2026-01-10", 1.5, 22.5)


def test_a_thermostat_gone_in_the_morning_does_not_lower_the_target() -> None:
    """Four rooms set back from 22 to 20 °C; in the morning three go back to 22 °C and the fourth
    does not answer. It keeps its night setpoint in the night's own setpoint (21.5 °C), but the
    house went back to 22 °C: warm again within the margin of 22, not of 21.5."""
    start, end = _at(10, 21), _at(11, 7)
    learner = HouseLearner(comfort=22.0)
    now = start
    while now < end + timedelta(hours=1):
        hours = (now - start).total_seconds() / 3600
        morning = hours >= 8
        temperature = 22.0 if hours < 1 else 21.8 if hours >= 9 else 21.3 if hours >= 8.5 else 20.0
        rooms = {area: (temperature, 22.0 if morning or hours < 0.5 else 20.0, False, False) for area in "abc"}
        rooms["d"] = (temperature, None if morning else 22.0 if hours < 0.5 else 20.0, False, False)
        learner.observe_night(now, (start, end), temperature, None, 30.0, 2.0, False, 0.3, None, rooms)
        now += timedelta(minutes=5)
    learner.observe_night(now, None, None, None, None, None, False, 0.3)
    record = learner.nights[-1]
    assert record["setpoint_morning"] == 22.0
    assert record["comfort_at"] == (start + timedelta(hours=9)).isoformat()


async def test_trying_setbacks_turns_itself_off_once_nothing_is_left(
    hass: HomeAssistant, entry, freezer, monkeypatch, hass_storage
) -> None:
    notifications: list[dict] = []
    monkeypatch.setattr(
        night_plan_module.persistent_notification, "async_create",
        lambda hass, message, title=None, notification_id=None: notifications.append(
            {"message": message, "title": title, "id": notification_id}
        ),
    )
    hass.config_entries.async_update_entry(entry, options={**entry.options, "max_setback": 3.0})
    await _setup(hass, entry, freezer, _at(10, 12))
    await _switch(hass, True)
    coordinator = entry.runtime_data
    learner = coordinator.learner

    def night(day: int, depth: float) -> dict:
        return {"start": _at(day, 21).isoformat(), "end": _at(day + 1, 7).isoformat(), "depth": depth, "valid": True,
                "comfort_reached": True}

    learner.nights = [night(day, depth) for day, depth in zip(range(1, 8), (1.0, 1.0, 1.0, 2.0, 2.0, 2.0, 3.0))]
    coming: list[dict] = []

    def observe(*args, **kwargs) -> None:  # type: ignore[no-untyped-def]
        # the night ended is recorded at the first update after it (the real recording is learnt in test_nights)
        if coming and dt_util.now() >= datetime.fromisoformat(coming[0]["end"]):
            learner.nights.append(coming.pop(0))

    monkeypatch.setattr(learner, "observe_night", observe)

    async def morning(day: int) -> None:
        await _refresh(hass, entry, freezer, _at(day, 8))
        await hass.async_block_till_done(wait_background_tasks=True)

    # 3 K has two of its three nights: still on
    coming.append(night(10, 3.0))
    await morning(11)
    assert (learner.exploring, hass.states.get(SWITCH).state, notifications) == (True, "on", [])
    # the last one: off, and the owner is told
    coming.append(night(11, 3.0))
    await morning(12)
    assert learner.exploring is False
    assert hass.states.get(SWITCH).state == "off"
    assert hass.states.get(SETBACK).attributes["exploring"] is False
    assert hass_storage[f"degree_dealer.{entry.entry_id}"]["data"]["exploring"] is False
    assert [(item["title"], item["id"]) for item in notifications] == [
        ("Degree Dealer: setbacks tried", f"degree_dealer_{entry.entry_id}_tests_done")
    ]
    assert "**Try setbacks**" in notifications[0]["message"]
    # switched on again: kept on until the next night is recorded, then off again
    await _switch(hass, True)
    await _refresh(hass, entry, freezer, _at(12, 9))
    assert hass.states.get(SWITCH).state == "on"
    coming.append(night(12, 1.0))
    await morning(13)
    assert hass.states.get(SWITCH).state == "off"
    assert len(notifications) == 2


async def test_the_weekly_plans_deepest_night_ends_the_tests(hass: HomeAssistant, entry, freezer, monkeypatch) -> None:
    # while Degree Dealer controls the thermostats every test is capped by the weekly plan's night (_night_choice)
    await _setup(hass, entry, freezer, _at(10, 12))
    coordinator = entry.runtime_data
    coordinator.learner.nights = [
        {"start": _at(day, 21).isoformat(), "depth": 1.0, "valid": True, "comfort_reached": True} for day in (7, 8, 9)
    ]
    data, now = coordinator.data, _at(10, 12)
    assert data.comfort is not None
    assert not coordinator._tests_done(data, now)  # the owner's own thermostats: 2 K comes next
    monkeypatch.setattr(coordinator, "_wished_depth", lambda start: 1.5)
    assert coordinator._tests_done(data, now)
    # one deeper night in the coming week (Wednesday): 2 K can still be tried then
    monkeypatch.setattr(coordinator, "_wished_depth", lambda start: 2.0 if start.weekday() == 2 else 1.5)
    assert not coordinator._tests_done(data, now)
    # a plan without any night lowering: nothing to try
    monkeypatch.setattr(coordinator, "_wished_depth", lambda start: 0.0)
    assert coordinator._tests_done(data, now)
    # without a comfort temperature it is not known
    assert not coordinator._tests_done(dataclasses.replace(data, comfort=None), now)


async def test_each_night_of_the_week_has_its_own_comfort_for_the_end_of_the_tests(
    hass: HomeAssistant, entry, freezer, monkeypatch
) -> None:
    # the lowest room temperature sets the cap: a warmer evening in the weekly plan leaves a deeper night to try
    hass.config_entries.async_update_entry(entry, options={**entry.options, "min_room_temperature": 20.0, "max_setback": 3.0})
    await _setup(hass, entry, freezer, _at(12, 12))  # a Monday
    coordinator = entry.runtime_data
    coordinator.learner.nights = [
        {"start": _at(day, 21).isoformat(), "depth": depth, "valid": True, "comfort_reached": True}
        for day, depth in zip(range(1, 7), (1.0, 1.0, 1.0, 2.0, 2.0, 2.0))
    ]
    data, now = dataclasses.replace(coordinator.data, comfort=22.0), _at(12, 12)
    saturday = 5
    monkeypatch.setattr(coordinator, "_evening_day", lambda start: 23.0 if start.weekday() == saturday else 22.0)
    monkeypatch.setattr(coordinator, "_wished_depth", lambda start: 3.0 if start.weekday() == saturday else 2.0)
    # Saturday: 23 °C less 20 °C leaves 3 K, though the comfort now leaves only 2 K
    assert not coordinator._tests_done(data, now)
    monkeypatch.setattr(coordinator, "_wished_depth", lambda start: 2.0)
    assert coordinator._tests_done(data, now)
