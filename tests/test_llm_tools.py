"""The read-only AI lookup tools: registration, what the tools answer on the real controller and coordinator, what they
never show, and that they change nothing.

The integration is set up with the repo's `entry` fixture; the states the tests need (a manual change, a boost, a
rejecting thermostat, a holiday, a night) are set on the real controller and coordinator objects, then published.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
import logging
import re
import sys
import types
from types import SimpleNamespace
from typing import Any, Iterator
from unittest.mock import AsyncMock, PropertyMock, patch

import probatio
import pytest

from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.core import Event, HomeAssistant
from homeassistant.helpers import llm
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry

from custom_components.degree_dealer import llm_tools
from custom_components.degree_dealer.const import CONF_ROOMS, CONF_SUMMER_STOP, DOMAIN, ROOM_AREA, ROOM_CONTROL
from custom_components.degree_dealer.control import ARRIVAL_GRACE, MAX_TRIES, MODE_AWAY, MODE_HOLIDAY, ThermostatState
from custom_components.degree_dealer.heat_source import HeaterState
from custom_components.degree_dealer.coordinator import DegreeDealerCoordinator, coordinator as coordinator_module

from .conftest import set_climate, set_plant

CONTEXT = llm.LLMContext(platform="test", context=None, language="en", assistant="conversation", device_id=None)
LIVING_NAME = "Living room"
LIVING_TRV = "climate.living_trv"


@pytest.fixture(autouse=True)
def trace_shim() -> Iterator[None]:
    """The test venv has no hassil, which the conversation component imports for its trace. The trace is not under
    test: the tool call, the API and the answer are."""
    module = types.ModuleType("homeassistant.components.conversation")
    module.ConversationTraceEventType = SimpleNamespace(TOOL_CALL="tool_call")
    module.async_conversation_trace_append = lambda *args, **kwargs: None
    with patch.dict(sys.modules, {"homeassistant.components.conversation": module}):
        yield


async def _ask(hass: HomeAssistant, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    instance = await llm.async_get_api(hass, DOMAIN, CONTEXT)
    result = await instance.async_call_tool(llm.ToolInput(tool_name=f"{DOMAIN}_{name}", tool_args=args or {}))
    return result.data


def _house(data: dict[str, Any], title: str | None = None) -> dict[str, Any]:
    houses = data["houses"]
    if title is not None:
        return next(house for house in houses if house["house"] == title)
    return houses[0]


def _room(house: dict[str, Any], name: str = LIVING_NAME) -> dict[str, Any]:
    return next(room for room in house["rooms"] if room["name"] == name)


async def _set_up(hass: HomeAssistant, entry: MockConfigEntry) -> DegreeDealerCoordinator:
    set_plant(hass, supply=45, ret=33, outdoor=5)
    set_climate(hass, LIVING_TRV, 20.4, 21.0, "heating")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    return entry.runtime_data


def _publish(coordinator: DegreeDealerCoordinator) -> None:
    """What the coordinator does after each change: publish the snapshot to the listeners."""
    coordinator.async_update_listeners()


def _control_on(coordinator: DegreeDealerCoordinator) -> None:
    coordinator.control.enabled = True


async def test_registered_at_setup_kept_over_unload_and_reload_removed_when_removed(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    assert DOMAIN not in [api.id for api in llm.async_get_apis(hass)]
    await _set_up(hass, entry)
    assert DOMAIN in [api.id for api in llm.async_get_apis(hass)]
    assert _house(await _ask(hass, "status"))["available"] is True

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert DOMAIN in [api.id for api in llm.async_get_apis(hass)]  # the agent may still tick it
    unloaded = await _ask(hass, "status")
    assert unloaded["houses"][0] == {"house": entry.title, "available": False, "reason": "not_loaded"}

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert DOMAIN in [api.id for api in llm.async_get_apis(hass)]
    assert _house(await _ask(hass, "status"))["available"] is True

    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert DOMAIN not in [api.id for api in llm.async_get_apis(hass)]


async def test_failed_setup_keeps_the_api_and_answers_not_loaded(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    set_plant(hass, supply=45, ret=33, outdoor=5)
    failing = AsyncMock(side_effect=RuntimeError("no first refresh"))
    with patch.object(DegreeDealerCoordinator, "async_config_entry_first_refresh", new=failing):
        assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert DOMAIN in [api.id for api in llm.async_get_apis(hass)]
    assert _house(await _ask(hass, "status"))["reason"] == "not_loaded"


async def test_two_entries_share_the_api_and_each_answers_for_itself(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await _set_up(hass, entry)
    other = MockConfigEntry(domain=DOMAIN, title="Summer house")
    other.add_to_hass(hass)  # set up nowhere: it answers not loaded
    data = await _ask(hass, "status")
    assert _house(data, entry.title)["available"] is True
    assert _house(data, "Summer house") == {"house": "Summer house", "available": False, "reason": "not_loaded"}

    # the registry counts the entries: the API goes only with the last one removed
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert DOMAIN in [api.id for api in llm.async_get_apis(hass)]
    assert await hass.config_entries.async_remove(other.entry_id)
    await hass.async_block_till_done()
    assert DOMAIN not in [api.id for api in llm.async_get_apis(hass)]


async def test_manual_change_boost_rejecting_thermostat_and_room_off(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    # a room gets its target only once it has a comfort temperature; the control off still computes it
    coordinator.control.room(_area_of(coordinator, LIVING_NAME)).comfort = 21.0
    await coordinator.async_refresh()
    # the default: the control is off, so nothing is controlled and the target is what it would be
    living = _room(_house(await _ask(hass, "status")))
    assert living["controlled"] is False and living["target"] is None
    assert living["would_be_target"] is not None

    _control_on(coordinator)
    await coordinator.async_refresh()
    living = _room(_house(await _ask(hass, "status")))
    assert living["controlled"] is True and living["target_source"] == "plan"
    assert living["plan_reason"] is not None and living["target"] is not None

    room = coordinator.control.room(_area_of(coordinator, LIVING_NAME))
    room.override, room.override_until, room.target = 19.5, None, 19.5
    await coordinator.async_refresh()
    living = _room(_house(await _ask(hass, "status")))
    assert (living["target"], living["target_source"], living["target_until"]) == (19.5, "manual", None)

    room.boost, room.boost_until, room.target = 23.0, (dt_util.now() + timedelta(hours=1)).isoformat(), 23.0
    await coordinator.async_refresh()
    living = _room(_house(await _ask(hass, "status")))
    assert living["target_source"] == "boost" and living["target"] == 23.0 and living["target_until"] is not None

    room.thermostats.setdefault(LIVING_TRV, ThermostatState()).tries = MAX_TRIES
    room.thermostats[LIVING_TRV].confirmed = False
    await coordinator.async_refresh()
    living = _room(_house(await _ask(hass, "status")))
    assert living["thermostat_not_responding"] is True and living["controlled"] is True

    room.enabled = False  # taken out: no target, no plan reason, and no stored target shown
    await coordinator.async_refresh()
    living = _room(_house(await _ask(hass, "status")))
    assert living["controlled"] is False and living["target"] is None and living["target_source"] is None
    assert living["plan_reason"] is None


def _area_of(coordinator: DegreeDealerCoordinator, name: str) -> str:
    return next(room.area_id for room in coordinator.data.rooms if room.name == name)


async def test_night_states_on_the_real_coordinator(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    data = coordinator.data
    start = dt_util.now().replace(hour=23, minute=0, second=0, microsecond=0)
    window = (start, start + timedelta(hours=7))
    _control_on(coordinator)

    data.night_plan, data.night_preview, data.window = None, None, None
    _publish(coordinator)
    night = _house(await _ask(hass, "plan"))["night"]
    assert night["status"] == "none" and night["depth_k"] is None and night["applies"] is True

    data.night_preview = {"depth": 1.5, "recovery_start": (start + timedelta(hours=5)).isoformat(), "outdoor": 3.0}
    data.window = window
    _publish(coordinator)
    night = _house(await _ask(hass, "plan"))["night"]
    assert night["status"] == "preview" and night["depth_k"] == 1.5 and night["recovery_start"] is not None

    # a fixed night keeps its own comfort, limit and heat-up: not the latest calculation's
    data.comfort, data.min_room_temperature, data.heat_up_rate, data.heat_up_rate_learnt = 19.5, 14.0, 0.9, True
    data.night_outdoor_source = "current"
    data.night_plan = {
        "depth": 2.0,
        "recovery_start": (start + timedelta(hours=5)).isoformat(),
        "warm_at": (start + timedelta(hours=6)).isoformat(),
        "outdoor": 2.0,
        "outdoor_source": "forecast",
        "comfort": 21.0,
        "lowest_room_temperature": 16.0,  # the configured minimum: not the limit the night was fixed with
        "mould": {"min_room_temperature": 15.5},
        "heat_up_rate": 1.2,
        "rate_learnt": True,
        "dead_time": 0.5,
        "heat_after": False,
    }
    data.night_running = True
    _publish(coordinator)
    night = _house(await _ask(hass, "plan"))["night"]
    assert night["status"] == "fixed" and night["running"] is True and night["applies"] is True
    assert (night["comfort_c"], night["lowest_room_c"], night["heat_up_rate_k_per_h"]) == (21.0, 15.5, 1.2)
    assert night["outdoor_source"] == "forecast" and night["heat_up_learnt"] is True

    # after a night that has ended with preheat off: its heat-up is told, the next night's times are not mixed in
    data.heat_after = {"start": window[0].isoformat(), "end": window[1].isoformat(), "warm_at": (window[1] + timedelta(hours=1)).isoformat()}
    _publish(coordinator)
    night = _house(await _ask(hass, "plan"))["night"]
    assert night["heating_up_now"]["night_end"] is not None and night["heating_up_now"]["warm_at"] is not None
    assert night["heat_after_night"] is False

    # a holiday: the night does not happen, so no depth or times are given
    coordinator.control.mode = MODE_HOLIDAY
    coordinator.control.holiday_end = dt_util.now() + timedelta(days=2)
    _publish(coordinator)
    plan = _house(await _ask(hass, "plan"))
    assert plan["night"]["applies"] is False and plan["night"]["applies_reason"] == "holiday"
    assert plan["night"]["depth_k"] is None and plan["night"]["recovery_start"] is None and plan["night"]["warm_at"] is None
    assert plan["holiday"]["end"] is not None

    # the control off is not a reason: the fixed night's figures are given, and the user's own automation may apply them
    coordinator.control.enabled = False
    coordinator.control.mode = "auto"
    _publish(coordinator)
    night = _house(await _ask(hass, "plan"))["night"]
    assert night["applies"] is True and night["applies_reason"] is None
    assert night["applied_by"] == "own_automation_if_any" and night["depth_k"] == 2.0


async def test_holiday_ending_early_is_reported_and_a_cancelled_holiday_is_not(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    control = coordinator.control
    control.mode, control.holiday_end = MODE_HOLIDAY, dt_util.now() + timedelta(hours=20)
    _publish(coordinator)
    # the controller ends the holiday early for the heat-up: auto, the end cleared, home_until set
    control.mode, control.holiday_end, control.home_until = "auto", None, dt_util.now() + timedelta(hours=21)
    _publish(coordinator)
    assert _house(await _ask(hass, "plan"))["holiday"]["ending"] is not None
    # a holiday cancelled by hand clears home_until: nothing is said about an ending
    control.home_until = None
    _publish(coordinator)
    assert _house(await _ask(hass, "plan"))["holiday"]["ending"] is None


async def test_plan_outlook_is_bounded_local_and_keeps_offsets_across_dst(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    before = datetime(2026, 3, 29, 0, 59, tzinfo=UTC)
    after = datetime(2026, 3, 29, 1, 1, tzinfo=UTC)
    rows = [{"start": before, "end": after, "temperature": 19.0, "reason": "night", "fixed": True}]
    rows.append({"start": after, "end": after + timedelta(hours=1), "temperature": 20.0, "reason": "night_unplanned", "fixed": True})
    rows += [{"start": after + timedelta(hours=i), "end": after + timedelta(hours=i + 1), "temperature": 21.0, "reason": "day", "fixed": False}
             for i in range(50)]
    coordinator.control.ahead = {"rows": rows, "nobody_home": False}
    _publish(coordinator)
    outlook = _house(await _ask(hass, "plan"))["outlook"]
    assert len(outlook["rows"]) == llm_tools.OUTLOOK_MAX and outlook["truncated"] is True
    assert outlook["basis"] == llm_tools.OUTLOOK_BASIS
    first, second = outlook["rows"][0], outlook["rows"][1]
    assert first["start"].endswith("+01:00") and second["start"].endswith("+02:00")
    assert datetime.fromisoformat(second["start"]) == after
    assert second["reason"] == "night_unplanned" and second["fixed"] is False


async def test_stale_figures_and_a_failing_control_update_are_said(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    coordinator.llm_calculated_at = dt_util.now() - timedelta(minutes=16)
    _publish(coordinator)
    assert _house(await _ask(hass, "status")) == {
        "house": entry.title, "available": False, "reason": "stale", "calculated_at": coordinator.llm_snapshot["calculated_at"],
    }

    # a control update that raises: the new data is worked out, but the rooms and the outlook are not judged fresh
    coordinator.llm_calculated_at = None
    with patch.object(coordinator.control, "async_update", new=AsyncMock(side_effect=RuntimeError("boom"))), patch.object(
        coordinator.control, "async_fail_safe", new=AsyncMock()
    ):
        await coordinator.async_refresh()
    await hass.async_block_till_done()
    status = _house(await _ask(hass, "status"))
    assert status["available"] is True
    assert status["rooms"] is None and status["rooms_reason"] == "control_not_updated"
    plan = _house(await _ask(hass, "plan"))
    assert plan["outlook"] is None and plan["outlook_reason"] == "control_not_updated"
    assert plan["night"] is not None


async def test_a_failing_snapshot_leaves_the_coordinator_working_and_warns_once(
    hass: HomeAssistant, entry: MockConfigEntry, caplog: pytest.LogCaptureFixture
) -> None:
    coordinator = await _set_up(hass, entry)
    caplog.set_level(logging.DEBUG)
    with patch.object(coordinator_module, "_build_llm_snapshot", side_effect=RuntimeError("broken")):
        coordinator.async_update_listeners()
        coordinator.async_update_listeners()
    assert coordinator.data is not None
    assert coordinator.llm_snapshot is None
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "AI tools" in r.getMessage()]
    assert len(warnings) == 1
    assert _house(await _ask(hass, "status"))["reason"] == "unavailable"
    # the next good publish brings the answers back
    _publish(coordinator)
    assert _house(await _ask(hass, "status"))["available"] is True


async def test_unknown_name_lists_the_valid_names(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await _set_up(hass, entry)
    unknown = await _ask(hass, "status", {"name": "Castle"})
    assert unknown == {"available": False, "reason": "unknown_house", "valid_names": [entry.title], "temperature_unit": "°C"}
    assert _house(await _ask(hass, "status", {"name": entry.title.upper()}))["available"] is True


async def test_answers_never_show_presence_entities_or_ids(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    coordinator.data.rooms[0].occupied = True  # presence: set on the real room, must not reach the answers
    coordinator.data.rooms[0].last_motion = dt_util.now()
    coordinator.control.plans[_area_of(coordinator, LIVING_NAME)] = SimpleNamespace(reason="room_away")
    _control_on(coordinator)
    _publish(coordinator)
    text = json.dumps([await _ask(hass, name) for name in ("status", "plan", "savings")])
    for hidden in ("occupied", "last_motion", "nobody_home", "entity_id", "area_id"):
        assert hidden not in text, hidden
    assert not re.search(r"\b(climate|sensor|binary_sensor|switch)\.", text)
    assert _room(_house(await _ask(hass, "status")))["plan_reason"] == "lowered"


async def test_the_tools_are_read_only(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await _set_up(hass, entry)
    instance = await llm.async_get_api(hass, DOMAIN, CONTEXT)
    assert [tool.name for tool in instance.tools] == [f"{DOMAIN}_status", f"{DOMAIN}_plan", f"{DOMAIN}_savings"]
    service_calls: list[Event] = []
    hass.bus.async_listen(EVENT_CALL_SERVICE, service_calls.append)
    for name in ("status", "plan", "savings"):
        assert _house(await _ask(hass, name)) is not None
    await hass.async_block_till_done()
    assert service_calls == []


async def test_a_broken_snapshot_is_contained(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    coordinator.llm_snapshot = "not a snapshot"
    instance = await llm.async_get_api(hass, DOMAIN, CONTEXT)
    result = await instance.async_call_tool(llm.ToolInput(tool_name=f"{DOMAIN}_status", tool_args={}))
    assert result.error is True
    assert result.data == {"available": False, "reason": "error", "temperature_unit": "°C"}


def test_missing_toolresult_and_annotations_fall_back() -> None:
    with patch.object(llm, "ToolResult", None):
        assert llm_tools._result({"available": False}) == {"available": False}
        assert llm_tools._result({"available": False}, error=True) == {"available": False}
    with patch.object(llm, "ToolAnnotations", None):
        assert llm_tools._annotations() is None
    assert llm_tools._result({"x": 1}, error=True).error is True


def test_parameters_convert_to_the_schema_the_assistants_take() -> None:
    for tool in (llm_tools.DegreeDealerStatusTool(), llm_tools.DegreeDealerPlanTool(), llm_tools.DegreeDealerSavingsTool()):
        schema = probatio.to_openapi(tool.parameters)
        assert schema["properties"] == {"name": {"type": "string"}}
        assert "name" not in schema.get("required", [])


async def test_registration_is_idempotent_and_survives_a_registration_failure(hass: HomeAssistant, caplog: pytest.LogCaptureFixture) -> None:
    llm_tools.async_register_llm_api(hass)
    llm_tools.async_register_llm_api(hass)
    assert [api.id for api in llm.async_get_apis(hass)].count(DOMAIN) == 1
    llm_tools.async_unregister_llm_api(hass, "nobody")  # no entry is left, so the API goes
    assert DOMAIN not in [api.id for api in llm.async_get_apis(hass)]
    with patch.object(llm, "async_register_api", side_effect=RuntimeError("boom")):
        llm_tools.async_register_llm_api(hass)  # must not raise
    assert "Could not register the Degree Dealer AI tools" in caplog.text


def _night_window() -> tuple[datetime, datetime]:
    start = dt_util.now().replace(hour=23, minute=0, second=0, microsecond=0)
    return start, start + timedelta(hours=7)


async def test_the_extra_heat_source_reason_is_told_from_an_allow_list(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    area = _area_of(coordinator, LIVING_NAME)
    heater = coordinator.control.heaters.rooms.setdefault(area, HeaterState())
    # a learnt absence: nobody_home is never told, as the reason of a source held back
    heater.on, heater.reason = True, "nobody_home"
    _publish(coordinator)
    text = json.dumps(await _ask(hass, "status"))
    assert _room(_house(await _ask(hass, "status")))["heater"] == {"configured": False, "run_by_degree_dealer": True, "reason": "not_allowed_now"}
    assert "nobody_home" not in text and "\"on\"" not in text
    # an allowed reason is told as it is
    heater.on, heater.reason = False, "cheaper"
    _publish(coordinator)
    assert _room(_house(await _ask(hass, "status")))["heater"]["reason"] == "cheaper"
    # a reason not on the list is not told
    heater.reason = "some_new_reason"
    _publish(coordinator)
    assert _room(_house(await _ask(hass, "status")))["heater"]["reason"] is None


async def test_a_change_by_hand_that_waits_is_not_the_source(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    control = coordinator.control
    area = _area_of(coordinator, LIVING_NAME)
    control.room(area).comfort = 21.0  # a room gets its comfort, and so its plan, once its temperature is known
    _control_on(coordinator)
    await coordinator.async_refresh()
    # a holiday: the house is not heated by hand, so the change by hand waits
    await control.async_set_mode(MODE_HOLIDAY)
    control.holiday_end = dt_util.now() + timedelta(days=2)
    room = control.room(area)
    room.override, room.override_key, room.override_until = 19.5, "day:earlier", (dt_util.now() + timedelta(hours=6)).isoformat()
    await coordinator.async_refresh()
    living = _room(_house(await _ask(hass, "status")))
    assert living["target_source"] == "plan" and living["manual_waiting"] is True
    assert living["target"] != 19.5


async def test_the_holiday_ends_early_with_the_real_update_and_a_moved_end_or_a_restart_is_right(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    control = coordinator.control
    now = dt_util.now()
    control.mode, control.holiday_end = MODE_HOLIDAY, now + timedelta(days=3)
    # the end is moved before the controller ends the holiday early
    end = now + timedelta(days=2)
    control.holiday_end = end
    with patch.object(control, "_heat_up_lead", return_value=2.0):
        control._update_holiday(end - timedelta(hours=1), coordinator.data)  # inside the heat-up lead: heat now
    assert control.mode == "auto" and control.home_until == end + ARRIVAL_GRACE
    _publish(coordinator)
    ending = _house(await _ask(hass, "plan"))["holiday"]["ending"]
    assert datetime.fromisoformat(ending["holiday_end"]) == end  # the real end, not the heat-up's start

    # the user starts the holiday again: no end is reported while it is a holiday, and none stays behind
    await control.async_set_mode(MODE_HOLIDAY)
    control.holiday_end = now + timedelta(days=5)
    _publish(coordinator)
    assert _house(await _ask(hass, "plan"))["holiday"]["ending"] is None


async def test_an_old_night_plan_without_some_keys_is_told_and_nothing_breaks(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    start, end = _night_window()
    coordinator.data.window = (start, end)
    coordinator.data.night_plan = {"depth": 1.0, "recovery_start": (start + timedelta(hours=5)).isoformat()}
    _publish(coordinator)
    night = _house(await _ask(hass, "plan"))["night"]
    assert night["status"] == "fixed" and night["depth_k"] == 1.0
    assert night["comfort_c"] is None and night["lowest_room_c"] is None and night["heat_up_learnt"] is not None
    assert _house(await _ask(hass, "status"))["available"] is True


async def test_away_mode_summer_stop_and_a_holiday_ended_before_the_night(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    control = coordinator.control
    start, end = _night_window()
    coordinator.data.window = (start, end)
    coordinator.data.night_plan = {"depth": 2.0, "recovery_start": (start + timedelta(hours=5)).isoformat(), "heat_after": True}
    coordinator.data.heat_after = {"end": end.isoformat(), "warm_at": (end + timedelta(hours=1)).isoformat()}

    control.mode = MODE_AWAY
    _publish(coordinator)
    night = _house(await _ask(hass, "plan"))["night"]
    assert (night["applies"], night["applies_reason"], night["depth_k"], night["heating_up_now"]) == (False, "away_mode", None, None)

    control.mode = "auto"
    with patch.object(DegreeDealerCoordinator, "options", new_callable=PropertyMock,
                      return_value={**coordinator.options, CONF_SUMMER_STOP: True}):
        control.summer.active = True
        _publish(coordinator)
        night = _house(await _ask(hass, "plan"))["night"]
        assert (night["applies"], night["applies_reason"], night["heating_up_now"]) == (False, "summer_stop", None)
        control.summer.active = False

    # a holiday that ends before the night starts does not cancel the night
    await control.async_set_mode(MODE_HOLIDAY)
    control.holiday_end = start - timedelta(hours=1)
    _publish(coordinator)
    night = _house(await _ask(hass, "plan"))["night"]
    assert night["applies"] is True and night["applies_reason"] is None


async def test_a_failing_plan_outlook_gives_a_reason(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    _control_on(coordinator)
    with patch.object(coordinator.control, "outlook", side_effect=RuntimeError("boom")):
        await coordinator.async_refresh()
    await hass.async_block_till_done()
    plan = _house(await _ask(hass, "plan"))
    assert plan["outlook"]["rows"] == [] and plan["outlook_reason"] == "not_worked_out"


async def test_savings_say_what_is_estimated(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    block = {"days": 30, "counted": 20, "estimated": 10, "assumed": 0, "kwh": 300.0, "saved_kwh": 40.0, "cost": 600.0,
             "cost_without": 700.0, "saved_cost": 100.0, "percent": 12.5}
    coordinator.data.savings = {"year": {"since": "2026-01-01", **block}, "total": dict(block), "months": [{"month": "2026-12", **block}]}
    _publish(coordinator)
    answer = _house(await _ask(hass, "savings"))
    savings = answer["savings"]
    assert answer["available"] is True and answer["currency"]
    assert {"saved_kwh", "cost_without", "saved_cost", "percent"} <= set(savings["estimated_fields"])
    assert "cost_basis" in savings and "estimates" in savings["cost_basis"]
    assert savings["year"]["since"] == "2026-01-01" and savings["year"]["estimated_days"] == 10 and savings["year"]["counted_days"] == 20
    assert savings["total"]["saved_cost"] == 100.0 and savings["months"][0]["cost_without"] == 700.0 and savings["months"][0]["percent"] == 12.5


async def test_a_room_taken_out_of_the_control_is_not_controlled(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    area = _area_of(coordinator, LIVING_NAME)
    _control_on(coordinator)
    await coordinator.async_refresh()
    assert _room(_house(await _ask(hass, "status")))["controlled"] is True
    options = {**entry.options, CONF_ROOMS: [room for room in entry.options[CONF_ROOMS] if room[ROOM_AREA] != area]}
    hass.config_entries.async_update_entry(entry, options=options)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    # a room removed from the house is absent from the rooms' answer
    assert LIVING_NAME not in [room["name"] for room in _house(await _ask(hass, "status"))["rooms"]]


async def test_two_houses_one_removed_and_a_disabled_one_keeps_the_api(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await _set_up(hass, entry)
    other = MockConfigEntry(domain=DOMAIN, title="Summer house", data=dict(entry.data), options=dict(entry.options))
    other.add_to_hass(hass)
    assert await hass.config_entries.async_setup(other.entry_id)
    await hass.async_block_till_done()
    assert other.state is ConfigEntryState.LOADED
    assert _house(await _ask(hass, "status", {"name": "Summer house"}))["available"] is True

    # one house removed: the other still answers, and the API stays
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert DOMAIN in [api.id for api in llm.async_get_apis(hass)]
    assert [house["house"] for house in (await _ask(hass, "status"))["houses"]] == ["Summer house"]

    # a disabled house still counts: the API stays; removing it is the last removal
    await hass.config_entries.async_set_disabled_by(other.entry_id, ConfigEntryDisabler.USER)
    await hass.async_block_till_done()
    assert DOMAIN in [api.id for api in llm.async_get_apis(hass)]
    assert await hass.config_entries.async_remove(other.entry_id)
    await hass.async_block_till_done()
    assert DOMAIN not in [api.id for api in llm.async_get_apis(hass)]


async def test_settings_applied_while_the_thermostats_are_written(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    seen: list[Any] = []
    original = coordinator.control.async_update

    async def writing(*args: Any, **kwargs: Any) -> None:
        # asked while the control is still writing: the new figures are not judged with the old control
        seen.append(_house(await _ask(hass, "status"))["rooms_reason"])
        await original(*args, **kwargs)

    with patch.object(coordinator.control, "async_update", new=writing):
        await coordinator.async_apply_settings()
    await hass.async_block_till_done()
    assert seen == ["control_not_updated"]
    status = _house(await _ask(hass, "status"))
    assert status["rooms_reason"] is None and status["rooms"] is not None


async def test_a_setpoint_changed_at_the_thermostat_is_told_as_manual(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    control = coordinator.control
    area = _area_of(coordinator, LIVING_NAME)
    control.room(area).comfort = 21.0
    _control_on(coordinator)
    await coordinator.async_refresh()
    # a boost is running, and then somebody turns the thermostat up by hand: the change by hand ends the boost
    room = control.room(area)
    now = dt_util.now()
    room.boost, room.boost_until = 23.0, (now + timedelta(hours=1)).isoformat()
    await coordinator.async_refresh()
    assert _room(_house(await _ask(hass, "status")))["target_source"] == "boost"
    thermostat = room.thermostats.setdefault(LIVING_TRV, ThermostatState())
    thermostat.sent, thermostat.sent_at = 21.0, (now - timedelta(hours=1)).isoformat()
    thermostat.confirmed, thermostat.confirmed_at, thermostat.pending = True, (now - timedelta(hours=1)).isoformat(), []
    set_climate(hass, LIVING_TRV, 20.4, 22.5, "heating")
    await coordinator.async_refresh()
    assert room.override is not None and room.boost is None
    living = _room(_house(await _ask(hass, "status")))
    assert living["target_source"] == "manual" and living["manual_waiting"] is False


async def test_a_room_with_its_thermostat_control_off_is_listed_as_not_controlled(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    area = _area_of(coordinator, LIVING_NAME)
    _control_on(coordinator)
    options = {**entry.options, CONF_ROOMS: [{**room, ROOM_CONTROL: False} if room[ROOM_AREA] == area else room for room in entry.options[CONF_ROOMS]]}
    hass.config_entries.async_update_entry(entry, options=options)
    await hass.async_block_till_done()
    living = _room(_house(await _ask(hass, "status")))
    assert living["controlled"] is False and living["target"] is None
