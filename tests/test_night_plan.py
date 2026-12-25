"""The night's setback plan: fixed before the night, kept through it, and the switch that tries depths."""
from __future__ import annotations

from datetime import datetime

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.degree_dealer.const import CONF_NIGHT_END, CONF_NIGHT_START, DEFAULT_HEAT_UP_RATE
from custom_components.degree_dealer.learning import HouseLearner
from custom_components.degree_dealer.nights import HeatUp, new_night

from .conftest import set_climate, set_plant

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
    # nothing learnt: 1 K at the default 1 K/h, plus 30 minutes
    assert entry.runtime_data.data.heat_up_rate == DEFAULT_HEAT_UP_RATE == 1.0
    assert datetime.fromisoformat(state.attributes["recovery_start"]) == _at(11, 5, 30)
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
        "custom_components.degree_dealer.coordinator.learnt_heat_up", lambda nights, now: HeatUp(0.3, None, None, 3)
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
