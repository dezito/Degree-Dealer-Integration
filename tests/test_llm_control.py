"""The AI change tools (llm_control.py): the two-call change, its codes, its limits, its refusals, its undo, its rollback,
the rate limit, the permission check, and the two APIs being registered and removed independently. Real controller and
coordinator objects; the change goes through the async_call_tool round trip."""

from __future__ import annotations

import asyncio
import pathlib
from collections import deque
from contextlib import suppress
from datetime import datetime, timedelta
import sys
import types
from types import SimpleNamespace
from typing import Any, Iterator
from unittest.mock import PropertyMock, patch

import probatio
import pytest

from homeassistant.auth.const import GROUP_ID_ADMIN, GROUP_ID_READ_ONLY, GROUP_ID_USER
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import entity_registry as er, llm
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, MockUser

from custom_components.degree_dealer import llm_state
from custom_components.degree_dealer.control import ARRIVAL_GRACE, MODE_HOME, TARGET_MAX
from custom_components.degree_dealer.const import CONF_BOOST_MINUTES, CONF_BOOST_RAISE, CONF_HOLIDAY_TEMPERATURE

from custom_components.degree_dealer import llm_control
from custom_components.degree_dealer.const import DOMAIN
from custom_components.degree_dealer.control import MODE_AUTO, MODE_HOLIDAY
from custom_components.degree_dealer.coordinator import DegreeDealerCoordinator

from .conftest import set_climate, set_plant

LIVING_NAME = "Living room"
BATHROOM_NAME = "Bathroom"
LIVING_TRV = "climate.living_trv"
CONTEXT = llm.LLMContext(platform="test", context=None, language="en", assistant="conversation", device_id=None)


@pytest.fixture(autouse=True)
def trace_shim() -> Iterator[None]:
    """The test venv has no hassil, which the conversation component imports for its trace (not under test)."""
    module = types.ModuleType("homeassistant.components.conversation")
    module.ConversationTraceEventType = SimpleNamespace(TOOL_CALL="tool_call")
    module.async_conversation_trace_append = lambda *args, **kwargs: None
    with patch.dict(sys.modules, {"homeassistant.components.conversation": module}):
        yield


async def _set_up(hass: HomeAssistant, entry: MockConfigEntry) -> DegreeDealerCoordinator:
    set_plant(hass, supply=45, ret=33, outdoor=5)
    set_climate(hass, LIVING_TRV, 20.4, 21.0, "heating")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    entry.runtime_data.control.enabled = True  # the changes are refused while the control is off: tests that need it switch it on
    return entry.runtime_data


async def _change(hass: HomeAssistant, args: dict[str, Any], context: llm.LLMContext = CONTEXT) -> dict[str, Any]:
    instance = await llm.async_get_api(hass, llm_control.API_ID, context)
    result = await instance.async_call_tool(llm.ToolInput(tool_name=f"{DOMAIN}_change", tool_args=args))
    return result.data


def _in_days(days: float) -> str:
    return (dt_util.now() + timedelta(days=days)).replace(microsecond=0).isoformat()


def _living_area(coordinator: DegreeDealerCoordinator) -> str:
    return next(room.area_id for room in coordinator.data.rooms if room.name == LIVING_NAME)


def _bathroom_area(coordinator: DegreeDealerCoordinator) -> str:
    return next(room.area_id for room in coordinator.data.rooms if room.name == BATHROOM_NAME)


async def _preview_holiday(hass: HomeAssistant, end: str) -> dict[str, Any]:
    data = await _change(hass, {"action": "holiday", "end": end})
    assert data["changed"] is False and "confirmation" in data, data
    return data


async def test_preview_changes_nothing_and_the_code_applies_once(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    end = _in_days(3)
    preview = await _preview_holiday(hass, end)
    assert coordinator.control.mode == MODE_AUTO and coordinator.control.holiday_end is None
    assert preview["preview"]["changes"]["mode"] == {"from": MODE_AUTO, "to": MODE_HOLIDAY}
    assert preview["preview"]["side_effects"] and preview["preview"]["undo"]

    done = await _change(hass, {"action": "holiday", "end": end, "confirmation": preview["confirmation"]})
    assert done["changed"] is True and done["reported_now"]["mode"] == MODE_HOLIDAY
    assert datetime.fromisoformat(done["reported_now"]["holiday_end"]) == datetime.fromisoformat(end)
    assert coordinator.control.mode == MODE_HOLIDAY

    again = await _change(hass, {"action": "holiday", "end": end, "confirmation": preview["confirmation"]})
    assert again == {"house": entry.title, "changed": False, "reason": "code_unknown"}


async def test_an_expired_code_is_refused_and_writes_nothing(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    end = _in_days(3)
    preview = await _preview_holiday(hass, end)
    coordinator.llm_control.pending[preview["confirmation"]].expires = dt_util.now() - timedelta(seconds=1)
    refused = await _change(hass, {"action": "holiday", "end": end, "confirmation": preview["confirmation"]})
    assert refused["reason"] == "code_expired" and coordinator.control.mode == MODE_AUTO


async def test_altered_values_and_a_wrong_target_are_refused_and_the_code_is_used_up(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    end = _in_days(3)
    preview = await _preview_holiday(hass, end)
    altered = await _change(hass, {"action": "holiday", "end": _in_days(4), "confirmation": preview["confirmation"]})
    assert altered["reason"] == "values_differ" and coordinator.control.mode == MODE_AUTO
    # the code was used up by that call: the right values with it are no longer accepted
    retry = await _change(hass, {"action": "holiday", "end": end, "confirmation": preview["confirmation"]})
    assert retry["reason"] == "code_unknown" and coordinator.control.mode == MODE_AUTO

    coordinator.control.room(_living_area(coordinator)).comfort = 21.0  # a room's temperature is known before a boost
    boost = await _change(hass, {"action": "boost", "room": LIVING_NAME})
    assert boost["changed"] is False and "confirmation" in boost, boost
    bathroom = _bathroom_area(coordinator)
    coordinator.control.room(bathroom).comfort = 19.0
    wrong = await _change(hass, {"action": "boost", "room": BATHROOM_NAME, "confirmation": boost["confirmation"]})
    assert wrong["reason"] == "values_differ", wrong
    assert coordinator.control.rooms[_living_area(coordinator)].boost is None


async def test_a_house_changed_in_between_gives_a_new_preview_and_writes_nothing(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    await coordinator.control.async_set_mode("away")  # the house is set to away by hand after the preview
    preview = await _change(hass, {"action": "auto"})
    coordinator.control.mode = MODE_HOLIDAY  # the state changes between the preview and the apply
    result = await _change(hass, {"action": "auto", "confirmation": preview["confirmation"]})
    assert result["changed"] is False and result["reason"] == "state_changed"
    assert "confirmation" in result and result["preview"]["changes"]["mode"]["from"] == MODE_HOLIDAY
    assert coordinator.control.mode == MODE_HOLIDAY


async def test_limits_are_in_the_code_not_only_in_the_schema(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    naive = (dt_util.now() + timedelta(days=2)).replace(tzinfo=None).isoformat()
    assert (await _change(hass, {"action": "holiday", "end": naive}))["reason"] == "naive_or_invalid_end"
    past = (dt_util.now() - timedelta(days=1)).isoformat()
    assert (await _change(hass, {"action": "holiday", "end": past}))["reason"] == "end_in_past"
    assert (await _change(hass, {"action": "holiday", "end": _in_days(61)}))["reason"] == "end_too_far"
    assert (await _change(hass, {"action": "holiday"}))["reason"] == "end_required"
    assert (await _change(hass, {"action": "holiday", "end": "not a time"}))["reason"] == "naive_or_invalid_end"
    assert (await _change(hass, {"action": "dashboard_everything"}))["reason"] == "unknown_action"
    unknown_room = await _change(hass, {"action": "boost", "room": "Castle"})
    assert unknown_room["reason"] == "unknown_room" and LIVING_NAME in unknown_room["valid_names"]
    assert (await _change(hass, {"action": "boost"}))["reason"] == "room_required"
    assert coordinator.control.mode == MODE_AUTO


async def test_two_houses_and_no_name_is_refused_with_the_valid_names(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await _set_up(hass, entry)
    other = MockConfigEntry(domain=DOMAIN, title="Summer house", data=dict(entry.data), options=dict(entry.options))
    other.add_to_hass(hass)
    ambiguous = await _change(hass, {"action": "auto"})
    assert ambiguous == {"changed": False, "reason": "ambiguous_house", "valid_names": [entry.title, "Summer house"]}
    unknown = await _change(hass, {"action": "auto", "name": "Castle"})
    assert unknown["reason"] == "unknown_house"


async def test_back_to_auto_names_the_mode_it_replaces_and_the_change_log_shows_it(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    end = _in_days(3)
    done = await _change(hass, {"action": "holiday", "end": end, "confirmation": (await _preview_holiday(hass, end))["confirmation"]})
    assert done["changed"] is True
    preview = await _change(hass, {"action": "auto"})
    assert any("holiday" in line for line in preview["preview"]["side_effects"])
    applied = await _change(hass, {"action": "auto", "confirmation": preview["confirmation"]})
    assert applied["changed"] is True and coordinator.control.mode == MODE_AUTO

    instance = await llm.async_get_api(hass, DOMAIN, CONTEXT)
    result = await instance.async_call_tool(llm.ToolInput(tool_name=f"{DOMAIN}_status", tool_args={}))
    log = result.data["houses"][0]["changes_made_by_assistant"]
    assert [item["new"]["mode"] for item in log] == [MODE_HOLIDAY, MODE_AUTO]
    assert log[1]["old"]["mode"] == MODE_HOLIDAY and "at" in log[0]


async def test_the_rate_limit_is_enforced_in_the_code(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    end = _in_days(3)
    preview = await _preview_holiday(hass, end)
    coordinator.llm_control.applied = deque([dt_util.now() - timedelta(minutes=5)] * llm_control.RATE_LIMIT, maxlen=llm_control.RATE_LIMIT)
    refused = await _change(hass, {"action": "holiday", "end": end, "confirmation": preview["confirmation"]})
    assert refused == {"house": entry.title, "changed": False, "reason": "rate_limited", "per_hour": llm_control.RATE_LIMIT}
    assert coordinator.control.mode == MODE_AUTO


async def test_the_rate_limit_window_is_one_hour(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    end = _in_days(3)
    preview = await _preview_holiday(hass, end)
    old = dt_util.now() - timedelta(minutes=61)
    coordinator.llm_control.applied = deque([old] * llm_control.RATE_LIMIT, maxlen=llm_control.RATE_LIMIT)
    done = await _change(hass, {"action": "holiday", "end": end, "confirmation": preview["confirmation"]})
    assert done["changed"] is True and coordinator.control.mode == MODE_HOLIDAY


async def test_a_known_user_without_admin_rights_is_refused(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    user = MockUser(name="Guest").add_to_hass(hass)  # no groups: not an administrator
    guest = llm.LLMContext(platform="test", context=Context(user_id=user.id), language="en", assistant="conversation", device_id=None)
    assert (await _change(hass, {"action": "auto"}, guest)) == {"house": entry.title, "changed": False, "reason": "not_allowed"}
    admin_group = await hass.auth.async_get_group(GROUP_ID_ADMIN)
    admin = MockUser(name="Owner", groups=[admin_group]).add_to_hass(hass)
    owner = llm.LLMContext(platform="test", context=Context(user_id=admin.id), language="en", assistant="conversation", device_id=None)
    assert "confirmation" in await _change(hass, {"action": "holiday", "end": _in_days(2)}, owner)
    assert coordinator.control.mode == MODE_AUTO


async def test_a_code_is_bound_to_the_user_who_asked(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    first = MockUser(name="First", groups=[await hass.auth.async_get_group(GROUP_ID_ADMIN)]).add_to_hass(hass)
    second = MockUser(name="Second", groups=[await hass.auth.async_get_group(GROUP_ID_ADMIN)]).add_to_hass(hass)

    def ctx(user: MockUser) -> llm.LLMContext:
        return llm.LLMContext(platform="test", context=Context(user_id=user.id), language="en", assistant="conversation", device_id=None)

    end = _in_days(3)
    preview = await _change(hass, {"action": "holiday", "end": end}, ctx(first))
    refused = await _change(hass, {"action": "holiday", "end": end, "confirmation": preview["confirmation"]}, ctx(second))
    assert refused["reason"] == "code_for_someone_else"
    assert coordinator.control.mode == MODE_AUTO


async def test_boost_is_previewed_applied_and_ended_with_the_configured_raise(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    area = _living_area(coordinator)
    coordinator.control.room(area).comfort = 21.0
    preview = await _change(hass, {"action": "boost", "room": LIVING_NAME})
    assert preview["changed"] is False and preview["preview"]["changes"]["boost"]["to"] == 23.0
    done = await _change(hass, {"action": "boost", "room": LIVING_NAME, "confirmation": preview["confirmation"]})
    assert done["changed"] is True and done["reported_now"]["boost"] == 23.0
    ending = await _change(hass, {"action": "end_boost", "room": LIVING_NAME})
    assert "confirmation" in ending
    done = await _change(hass, {"action": "end_boost", "room": LIVING_NAME, "confirmation": ending["confirmation"]})
    assert done["changed"] is True and done["reported_now"]["boost"] is None
    assert (await _change(hass, {"action": "end_boost", "room": LIVING_NAME}))["reason"] == "no_boost"


async def test_a_boost_is_based_on_the_room_target_as_the_controller_does(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    area = _living_area(coordinator)
    coordinator.control.room(area).comfort = 21.0
    coordinator.control.room(area).target = 22.0
    raise_by = float(coordinator.options[CONF_BOOST_RAISE])
    preview = await _change(hass, {"action": "boost", "room": LIVING_NAME})
    assert preview["preview"]["changes"]["boost"]["to"] == round(min(max(coordinator.control.boost_base(area) + raise_by, 5.0), TARGET_MAX), 2)
    assert preview["preview"]["changes"]["boost"]["to"] == round(min(max(22.0 + raise_by, 5.0), TARGET_MAX), 2)


async def test_two_applies_with_one_code_cannot_both_win(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    end = _in_days(3)
    code = (await _preview_holiday(hass, end))["confirmation"]
    args = {"action": "holiday", "end": end, "confirmation": code}
    first, second = await asyncio.gather(_change(hass, args), _change(hass, args))
    assert sorted([first["changed"], second["changed"]]) == [False, True]
    assert coordinator.control.mode == MODE_HOLIDAY


async def test_a_house_that_is_not_loaded_refuses_and_writes_nothing(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    result = await _change(hass, {"action": "holiday", "end": _in_days(2)})
    assert result == {"house": entry.title, "changed": False, "reason": "not_loaded"}
    assert coordinator.control.mode == MODE_AUTO


async def test_both_apis_are_registered_and_a_failure_in_one_does_not_touch_the_other(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    real_register = llm.async_register_api

    def failing_for_control(hass_: HomeAssistant, api: llm.API) -> Any:
        if api.id == llm_control.API_ID:
            raise RuntimeError("boom")
        return real_register(hass_, api)

    with patch.object(llm, "async_register_api", side_effect=failing_for_control):
        await _set_up(hass, entry)
    ids = [api.id for api in llm.async_get_apis(hass)]
    assert DOMAIN in ids and llm_control.API_ID not in ids
    assert _house_ok(await llm.async_get_api(hass, DOMAIN, CONTEXT))


def _house_ok(instance: llm.APIInstance) -> bool:
    return [tool.name for tool in instance.tools] == [f"{DOMAIN}_status", f"{DOMAIN}_plan", f"{DOMAIN}_savings"]


async def test_the_read_only_api_has_no_changing_tool_and_the_change_api_is_marked_so(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await _set_up(hass, entry)
    read_only = await llm.async_get_api(hass, DOMAIN, CONTEXT)
    assert f"{DOMAIN}_change" not in [tool.name for tool in read_only.tools]
    changing = await llm.async_get_api(hass, llm_control.API_ID, CONTEXT)
    tool = changing.tools[0]
    assert tool.name == f"{DOMAIN}_change"
    annotations = getattr(tool, "annotations", None)
    if annotations is not None:
        assert annotations.read_only is False and annotations.open_world is False
    assert probatio.to_openapi(tool.parameters)["properties"]["end"] == {"type": "string"}


async def test_both_apis_are_removed_with_the_last_entry(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await _set_up(hass, entry)
    assert {DOMAIN, llm_control.API_ID} <= {api.id for api in llm.async_get_apis(hass)}
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    ids = [api.id for api in llm.async_get_apis(hass)]
    assert DOMAIN not in ids and llm_control.API_ID not in ids


async def test_a_broken_coordinator_state_is_contained(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    with patch.object(llm_control, "_preview", side_effect=RuntimeError("broken")):
        result = await _change(hass, {"action": "auto"})
    assert result["reason"] == "error" and coordinator.control.mode == MODE_AUTO


async def test_with_the_control_off_a_boost_is_refused_and_the_house_previews_say_so(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    coordinator.control.enabled = False
    coordinator.control.room(_living_area(coordinator)).comfort = 21.0
    assert (await _change(hass, {"action": "boost", "room": LIVING_NAME}))["reason"] == "control_off"
    holiday = await _preview_holiday(hass, _in_days(3))
    assert "the control is off" in " ".join(holiday["preview"]["side_effects"])
    await coordinator.control.async_set_mode(MODE_HOME)
    auto = await _change(hass, {"action": "auto"})
    assert "the control is off" in " ".join(auto["preview"]["side_effects"])


async def test_every_auto_preview_says_who_keeps_the_house_low_and_never_shows_none(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    control = coordinator.control
    control.mode, control.holiday_end = MODE_HOLIDAY, None  # a holiday without an end
    text = " ".join((await _change(hass, {"action": "auto"}))["preview"]["side_effects"])
    assert "None" not in text and "when nobody is home" in text
    control.mode, control.home_until = MODE_AUTO, dt_util.now() + timedelta(hours=2) + ARRIVAL_GRACE  # heat-up still ahead
    text = " ".join((await _change(hass, {"action": "auto"}))["preview"]["side_effects"])
    assert "early heat-up" in text and "when nobody is home" in text
    control.home_until = dt_util.now() - timedelta(hours=1) + ARRIVAL_GRACE  # the holiday ended an hour ago: arrival, not a heat-up
    text = " ".join((await _change(hass, {"action": "auto"}))["preview"]["side_effects"])
    assert "arrival time" in text and "early heat-up" not in text and "when nobody is home" in text
    await control.async_set_mode(MODE_HOME)
    text = " ".join((await _change(hass, {"action": "auto"}))["preview"]["side_effects"])
    assert "when nobody is home" in text


async def test_refusals_already_auto_not_known_ambiguous_room_not_calculated_and_entity_missing(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    control = coordinator.control
    assert (await _change(hass, {"action": "auto"}))["reason"] == "already_auto"
    area = _living_area(coordinator)
    control.room(area).comfort = None
    control.room(area).target = None
    assert (await _change(hass, {"action": "boost", "room": LIVING_NAME}))["reason"] == "not_known_yet"
    control.room(area).comfort = 21.0
    with patch.object(llm_control, "_room_labels", return_value={"a1": "Same", "a2": "Same"}):
        assert (await _change(hass, {"action": "boost", "room": "Same"}))["reason"] == "ambiguous_room"
    saved = coordinator.data
    coordinator.data = None
    try:
        assert (await _change(hass, {"action": "auto"}))["reason"] == "not_calculated_yet"
    finally:
        coordinator.data = saved
    registry = er.async_get(hass)
    registry.async_remove(registry.async_get_entity_id("select", DOMAIN, f"{entry.entry_id}_house_mode"))
    assert (await _change(hass, {"action": "holiday", "end": _in_days(2)}))["reason"] == "entity_missing"
    assert control.mode == MODE_AUTO


async def test_a_change_the_house_does_not_show_afterwards_is_not_as_asked(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    end = _in_days(3)
    preview = await _preview_holiday(hass, end)

    async def writes_nothing(end_: Any) -> None:
        return None

    with patch.object(coordinator.control, "async_set_holiday", new=writes_nothing):
        result = await _change(hass, {"action": "holiday", "end": end, "confirmation": preview["confirmation"]})
    assert result["changed"] is False and result["reason"] == "not_as_asked"
    assert coordinator.control.mode == MODE_AUTO


async def test_no_house_is_refused_when_none_is_set_up(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await _set_up(hass, entry)
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()  # the API is gone with the last house: the refusal is checked where the change is made
    assert (await llm_control._change(hass, {"action": "auto"}, CONTEXT)) == {"changed": False, "reason": "no_house"}


async def test_a_boost_whose_time_has_run_out_but_is_not_cleared_is_refused_with_when_to_try(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    area = _living_area(coordinator)
    room = coordinator.control.room(area)
    room.comfort = 21.0
    room.boost, room.boost_until = 23.0, (dt_util.now() - timedelta(minutes=1)).isoformat()
    refused = await _change(hass, {"action": "boost", "room": LIVING_NAME})
    assert refused["changed"] is False and refused["reason"] == "boost_ending" and refused["ended_at"] is not None
    assert "try again" in refused["hint"]


async def test_a_new_preview_drops_only_the_older_code_for_the_same_action_and_room(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    coordinator.control.room(_living_area(coordinator)).comfort = 21.0
    coordinator.control.room(_bathroom_area(coordinator)).comfort = 19.0
    old_living = (await _change(hass, {"action": "boost", "room": LIVING_NAME}))["confirmation"]
    bathroom = (await _change(hass, {"action": "boost", "room": BATHROOM_NAME}))["confirmation"]
    new_living = (await _change(hass, {"action": "boost", "room": LIVING_NAME}))["confirmation"]
    pending = coordinator.llm_control.pending
    assert old_living not in pending and bathroom in pending and new_living in pending
    assert (await _change(hass, {"action": "boost", "room": LIVING_NAME, "confirmation": old_living}))["reason"] == "code_unknown"
    assert (await _change(hass, {"action": "boost", "room": BATHROOM_NAME, "confirmation": bathroom}))["changed"] is True


async def test_a_change_of_the_home_state_after_the_preview_is_a_new_preview(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    end = _in_days(3)
    preview = await _preview_holiday(hass, end)
    coordinator.control.home_until = dt_util.now() + timedelta(hours=1)  # a state field other than the mode
    result = await _change(hass, {"action": "holiday", "end": end, "confirmation": preview["confirmation"]})
    assert result["changed"] is False and result["reason"] == "state_changed"
    assert coordinator.control.mode == MODE_AUTO and coordinator.control.holiday_end is None


async def test_a_change_of_the_boost_minutes_after_the_preview_is_a_new_preview(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    area = _living_area(coordinator)
    coordinator.control.room(area).comfort = 21.0
    preview = await _change(hass, {"action": "boost", "room": LIVING_NAME})
    minutes = float(coordinator.options[CONF_BOOST_MINUTES]) + 5
    changed = {**coordinator.options, CONF_BOOST_MINUTES: minutes}
    with patch.object(DegreeDealerCoordinator, "options", new_callable=PropertyMock, return_value=changed):
        result = await _change(hass, {"action": "boost", "room": LIVING_NAME, "confirmation": preview["confirmation"]})
    assert result["reason"] == "state_changed" and coordinator.control.rooms[area].boost is None


async def test_the_expiry_is_utc_through_the_autumn_change_and_the_code_lasts_five_minutes(hass: HomeAssistant, entry: MockConfigEntry, freezer: Any) -> None:
    coordinator = await _set_up(hass, entry)
    freezer.move_to("2027-10-31T00:58:00+00:00")  # the whole clock is frozen: the change back to winter time is at 01:00 UTC
    end = "2027-11-02T10:00:00+01:00"
    preview = await _preview_holiday(hass, end)
    freezer.tick(timedelta(minutes=4))  # across the change, still inside the 5 minutes
    done = await _change(hass, {"action": "holiday", "end": end, "confirmation": preview["confirmation"]})
    assert done["changed"] is True, done
    assert coordinator.control.mode == MODE_HOLIDAY
    await coordinator.control.async_set_mode(MODE_AUTO)
    preview = await _preview_holiday(hass, end)
    freezer.tick(timedelta(minutes=6))  # past the 5 minutes, across the change
    expired = await _change(hass, {"action": "holiday", "end": end, "confirmation": preview["confirmation"]})
    assert expired["reason"] == "code_expired"
    assert coordinator.control.mode == MODE_AUTO


async def test_a_failing_write_after_a_real_holiday_change_is_rolled_back_and_stored_as_it_was(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    control = coordinator.control
    end = _in_days(3)
    preview = await _preview_holiday(hass, end)
    original_save = control.async_save
    calls: list[int] = []

    async def failing_once() -> None:
        calls.append(1)
        if len(calls) == 1:
            raise OSError("the storage is full")  # the holiday is already set in memory when the save fails
        await original_save()

    with patch.object(control, "async_save", new=failing_once):
        result = await _change(hass, {"action": "holiday", "end": end, "confirmation": preview["confirmation"]})
    assert result["changed"] is False and result["reason"] == "failed" and result["rolled_back"] is True
    assert control.mode == MODE_AUTO and control.holiday_end is None and control.home_until is None
    stored = await _stored(coordinator)
    assert stored["mode"] == MODE_AUTO and stored["holiday_end"] is None
    assert coordinator.llm_control.changes[-1]["result"] == "failed"


async def test_a_failure_after_an_early_ended_holiday_is_rolled_back(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    control = coordinator.control
    end = _in_days(0.5)
    original_save = control.async_save
    calls: list[int] = []

    async def failing_once() -> None:
        calls.append(1)
        if len(calls) == 1:
            raise OSError("the storage is full")  # after the holiday has already ended early
        await original_save()

    with patch.object(control, "_heat_up_lead", return_value=500.0), patch.object(control, "async_save", new=failing_once):
        preview = await _preview_holiday(hass, end)
        result = await _change(hass, {"action": "holiday", "end": end, "confirmation": preview["confirmation"]})
    assert result["reason"] == "failed" and result["rolled_back"] is True and result["changed"] is False
    assert control.mode == MODE_AUTO and control.holiday_end is None and control.home_until is None


async def test_a_rollback_that_cannot_be_written_is_reported_as_changed(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    control = coordinator.control
    end = _in_days(3)
    preview = await _preview_holiday(hass, end)
    original_save = control.async_save
    calls: list[int] = []

    async def failing_once() -> None:
        calls.append(1)
        if len(calls) == 1:
            raise OSError("the storage is full")
        await original_save()

    async def restore_fails(part: dict[str, Any]) -> None:
        raise OSError("still full")

    with patch.object(control, "async_save", new=failing_once), patch.object(control, "async_restore_house", new=restore_fails):
        result = await _change(hass, {"action": "holiday", "end": end, "confirmation": preview["confirmation"]})
    assert result["reason"] == "failed" and result["rolled_back"] is False
    assert result["changed"] is True and control.mode == MODE_HOLIDAY


async def test_a_failing_write_after_a_real_boost_is_rolled_back(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    area = _living_area(coordinator)
    coordinator.control.room(area).comfort = 21.0
    preview = await _change(hass, {"action": "boost", "room": LIVING_NAME})
    original_save = coordinator.control.async_save
    calls: list[int] = []

    async def failing_once() -> None:
        calls.append(1)
        if len(calls) == 1:
            raise OSError("the storage is full")
        await original_save()

    with patch.object(coordinator.control, "async_save", new=failing_once):
        result = await _change(hass, {"action": "boost", "room": LIVING_NAME, "confirmation": preview["confirmation"]})
    assert result["reason"] == "failed" and result["rolled_back"] is True
    assert coordinator.control.rooms[area].boost is None and coordinator.control.rooms[area].boost_until is None
    assert (await _stored(coordinator))["rooms"][area]["boost"] is None


async def test_a_rollback_of_a_boost_keeps_a_hand_change_made_in_another_room(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    control = coordinator.control
    area, bathroom = _living_area(coordinator), _bathroom_area(coordinator)
    control.room(area).comfort = 21.0
    preview = await _change(hass, {"action": "boost", "room": LIVING_NAME})
    original_save = control.async_save
    calls: list[int] = []

    async def hand_change_then_fails() -> None:
        calls.append(1)
        if len(calls) == 1:
            control.room(bathroom).override = 19.5  # a change by hand in another room while the write fails
            raise OSError("the storage is full")
        await original_save()

    with patch.object(control, "async_save", new=hand_change_then_fails):
        result = await _change(hass, {"action": "boost", "room": LIVING_NAME, "confirmation": preview["confirmation"]})
    assert result["reason"] == "failed" and result["rolled_back"] is True
    assert control.rooms[area].boost is None
    assert control.rooms[bathroom].override == 19.5


async def test_a_rollback_of_a_holiday_keeps_a_hand_change_made_in_another_room(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    control = coordinator.control
    bathroom = _bathroom_area(coordinator)
    end = _in_days(3)
    preview = await _preview_holiday(hass, end)
    original_save = control.async_save
    calls: list[int] = []

    async def hand_change_then_fails() -> None:
        calls.append(1)
        if len(calls) == 1:
            control.room(bathroom).override = 19.5
            raise OSError("the storage is full")
        await original_save()

    with patch.object(control, "async_save", new=hand_change_then_fails):
        result = await _change(hass, {"action": "holiday", "end": end, "confirmation": preview["confirmation"]})
    assert result["reason"] == "failed" and result["rolled_back"] is True
    assert control.mode == MODE_AUTO and control.rooms[bathroom].override == 19.5


async def test_a_user_change_during_a_failing_write_is_not_overwritten(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    control = coordinator.control
    end = _in_days(3)
    preview = await _preview_holiday(hass, end)
    original_save = control.async_save
    calls: list[int] = []

    async def user_changes_then_fails_once() -> None:
        calls.append(1)
        if len(calls) == 1:
            control.mode = MODE_HOME  # the user sets the house to home on the dashboard while the write fails
            raise OSError("the storage is full")
        await original_save()

    with patch.object(control, "async_save", new=user_changes_then_fails_once):
        result = await _change(hass, {"action": "holiday", "end": end, "confirmation": preview["confirmation"]})
    assert result["reason"] == "failed" and result["rolled_back"] is False
    assert control.mode == MODE_HOME


async def test_cancelling_the_call_still_writes_logs_and_counts(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    control = coordinator.control
    end = _in_days(3)
    preview = await _preview_holiday(hass, end)
    entered, gate = asyncio.Event(), asyncio.Event()
    original_save = control.async_save

    async def slow_save() -> None:
        entered.set()
        await gate.wait()
        await original_save()

    with patch.object(control, "async_save", new=slow_save):
        caller = asyncio.ensure_future(_change(hass, {"action": "holiday", "end": end, "confirmation": preview["confirmation"]}))
        await asyncio.wait_for(entered.wait(), 5)
        caller.cancel()  # the call is cancelled while the write waits for the storage
        with suppress(asyncio.CancelledError):
            await caller
        gate.set()
        for _ in range(200):
            if coordinator.llm_control.changes:
                break
            await asyncio.sleep(0.01)
    assert control.mode == MODE_HOLIDAY
    assert coordinator.llm_control.changes[-1]["result"] == "done"
    assert len(coordinator.llm_control.applied) == 1
    assert (await _stored(coordinator))["mode"] == MODE_HOLIDAY


async def test_an_unload_during_the_write_lets_it_finish_and_is_logged_once(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    control = coordinator.control
    end = _in_days(3)
    preview = await _preview_holiday(hass, end)
    entered, gate = asyncio.Event(), asyncio.Event()
    original_save = control.async_save

    async def slow_save() -> None:
        entered.set()
        await gate.wait()
        await original_save()

    with patch.object(control, "async_save", new=slow_save):
        caller = asyncio.ensure_future(_change(hass, {"action": "holiday", "end": end, "confirmation": preview["confirmation"]}))
        await asyncio.wait_for(entered.wait(), 5)
        unloading = asyncio.ensure_future(hass.config_entries.async_unload(entry.entry_id))
        await asyncio.sleep(0.5)  # the unload has begun and waits for the write: it must not cancel it
        gate.set()
        result = await asyncio.wait_for(caller, 10)
        assert await asyncio.wait_for(unloading, 10)
    assert result["changed"] is True and result["reloaded"] is True
    assert len(coordinator.llm_control.changes) == 1 and coordinator.llm_control.changes[0]["result"] == "done"
    assert len(coordinator.llm_control.applied) == 1


async def test_a_house_reloaded_while_the_change_waits_writes_nothing(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    state = coordinator.llm_control
    end = _in_days(3)
    preview = await _preview_holiday(hass, end)
    await state.lock.acquire()  # another change of this house holds the lock
    reached = asyncio.Event()
    entry.async_on_unload(reached.set)  # HA runs this when the unload is under way, just before it cancels background tasks
    try:
        waiting = asyncio.ensure_future(_change(hass, {"action": "holiday", "end": end, "confirmation": preview["confirmation"]}))
        await asyncio.sleep(0.05)
        unloading = asyncio.ensure_future(hass.config_entries.async_unload(entry.entry_id))
        await asyncio.wait_for(reached.wait(), 5)
    finally:
        state.lock.release()  # released only after the unload has begun
    assert await asyncio.wait_for(unloading, 10)
    assert await asyncio.wait_for(waiting, 10) == {"house": entry.title, "changed": False, "reason": "house_reloaded"}
    assert coordinator.control.mode == MODE_AUTO and state.changes == deque() and state.applied == deque()


async def test_a_closed_house_refuses_before_it_writes(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    end = _in_days(3)
    preview = await _preview_holiday(hass, end)
    coordinator.control.closed = True  # the control is closed but the entry still points at it
    result = await _change(hass, {"action": "holiday", "end": end, "confirmation": preview["confirmation"]})
    assert result == {"house": entry.title, "changed": False, "reason": "house_reloaded"}
    assert coordinator.control.mode == MODE_AUTO and coordinator.llm_control.changes == deque()


async def test_a_reload_during_the_write_is_reported_with_the_outcome(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    end = _in_days(3)
    preview = await _preview_holiday(hass, end)
    real_still_ours = llm_control._still_ours
    checks: list[int] = []

    def reloaded_after_the_write(hass_: HomeAssistant, entry_: Any, coordinator_: Any) -> bool:
        checks.append(1)
        return len(checks) == 1 and real_still_ours(hass_, entry_, coordinator_)  # reloaded once the write is made

    with patch.object(llm_control, "_still_ours", side_effect=reloaded_after_the_write):
        result = await _change(hass, {"action": "holiday", "end": end, "confirmation": preview["confirmation"]})
    assert result["changed"] is True and result["reloaded"] is True and result["done"]
    assert coordinator.control.mode == MODE_HOLIDAY


async def test_another_agent_or_platform_cannot_use_the_code(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    end = _in_days(3)
    preview = await _preview_holiday(hass, end)
    other_agent = llm.LLMContext(platform="test", context=None, language="en", assistant="conversation", device_id=None, agent_id="other")
    assert (await _change(hass, {"action": "holiday", "end": end, "confirmation": preview["confirmation"]}, other_agent))["reason"] == "code_for_someone_else"
    preview = await _preview_holiday(hass, end)
    other_platform = llm.LLMContext(platform="other", context=None, language="en", assistant="conversation", device_id=None)
    assert (await _change(hass, {"action": "holiday", "end": end, "confirmation": preview["confirmation"]}, other_platform))["reason"] == "code_for_someone_else"
    assert coordinator.control.mode == MODE_AUTO


async def test_an_expired_code_is_checked_again_after_the_wait_for_the_lock(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    end = _in_days(3)
    preview = await _preview_holiday(hass, end)
    pending = coordinator.llm_control.pending[preview["confirmation"]]
    await coordinator.llm_control.lock.acquire()
    try:
        waiting = asyncio.ensure_future(_change(hass, {"action": "holiday", "end": end, "confirmation": preview["confirmation"]}))
        await asyncio.sleep(0.05)
        pending.expires = dt_util.utcnow() - timedelta(seconds=1)  # it expires while the change waits
    finally:
        coordinator.llm_control.lock.release()
    assert (await waiting)["reason"] == "code_expired"
    assert coordinator.control.mode == MODE_AUTO


async def test_an_impossible_date_is_refused_as_invalid(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await _set_up(hass, entry)
    assert (await _change(hass, {"action": "holiday", "end": "2027-02-30T10:00:00+01:00"}))["reason"] == "naive_or_invalid_end"


async def test_two_houses_with_the_same_name_are_refused(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await _set_up(hass, entry)
    twin = MockConfigEntry(domain=DOMAIN, title=entry.title, data=dict(entry.data), options=dict(entry.options))
    twin.add_to_hass(hass)
    result = await _change(hass, {"action": "auto", "name": entry.title})
    assert result["changed"] is False and result["reason"] == "ambiguous_house"


async def test_a_boost_while_one_runs_and_a_switched_off_room_are_refused(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    area = _living_area(coordinator)
    coordinator.control.room(area).comfort = 21.0
    preview = await _change(hass, {"action": "boost", "room": LIVING_NAME})
    await _change(hass, {"action": "boost", "room": LIVING_NAME, "confirmation": preview["confirmation"]})
    again = await _change(hass, {"action": "boost", "room": LIVING_NAME})
    assert again["reason"] == "boost_running" and again["until"] is not None
    coordinator.control.room(area).enabled = False
    coordinator.control.room(area).boost = None
    assert (await _change(hass, {"action": "boost", "room": LIVING_NAME}))["reason"] == "room_off"


async def test_the_holiday_preview_names_the_holiday_temperature_and_a_change_of_it_refuses_the_code(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    end = _in_days(3)
    preview = await _preview_holiday(hass, end)
    text = " ".join(preview["preview"]["side_effects"])
    assert "holiday temperature of" in text and "every controlled room" in text
    assert "heat up early" in text or "ends early at once" in text
    temperature = float(coordinator.options[CONF_HOLIDAY_TEMPERATURE])
    changed = {**coordinator.options, CONF_HOLIDAY_TEMPERATURE: temperature + 2}
    with patch.object(DegreeDealerCoordinator, "options", new_callable=PropertyMock, return_value=changed):
        result = await _change(hass, {"action": "holiday", "end": end, "confirmation": preview["confirmation"]})
    assert result["reason"] == "state_changed"
    assert coordinator.control.mode == MODE_AUTO


async def test_a_holiday_moved_into_the_heat_up_lead_is_never_left_without_an_end(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    control = coordinator.control
    end = _in_days(0.5)
    with patch.object(control, "_heat_up_lead", return_value=500.0):  # the heat-up estimate: far longer than the time left
        preview = await _preview_holiday(hass, end)
        text = " ".join(preview["preview"]["side_effects"])
        assert "ends early at once" in text and "kept at the holiday temperature" not in text
        assert f"counts as home until {int(ARRIVAL_GRACE.total_seconds() // 3600)} hours after the end" in text
        assert preview["preview"]["changes"]["mode"]["to"] == MODE_AUTO
        assert coordinator.llm_control.pending[preview["confirmation"]].state["early"] is True
        result = await _change(hass, {"action": "holiday", "end": end, "confirmation": preview["confirmation"]})
    assert result["changed"] is True
    assert control.mode == MODE_AUTO and control.holiday_end is None
    assert control.home_until == datetime.fromisoformat(end) + ARRIVAL_GRACE
    stored = await _stored(coordinator)
    assert stored["mode"] == MODE_AUTO and stored["holiday_end"] is None


async def test_the_controller_uses_its_holiday_lead_for_an_early_end(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    control = coordinator.control
    with patch.object(control, "holiday_lead", return_value=500.0):
        await control.async_set_holiday(dt_util.now() + timedelta(hours=12))
    assert control.mode == MODE_AUTO and control.holiday_end is None


def test_an_arrival_that_lost_its_time_still_counts_as_asked() -> None:
    end = dt_util.now() + timedelta(days=1)
    values = {"action": "holiday", "end": end.isoformat()}
    early = {"mode": MODE_AUTO, "holiday_end": None, "home_until": end + ARRIVAL_GRACE, "rooms": {}}
    cleared = {**early, "home_until": None}  # somebody came home: the arrival time was cleared
    other = {**early, "home_until": end + ARRIVAL_GRACE + timedelta(hours=1)}
    assert llm_control._as_asked("holiday", values, early) is True
    assert llm_control._as_asked("holiday", values, cleared) is True
    assert llm_control._as_asked("holiday", values, other) is False


async def test_going_back_to_auto_from_home_names_the_mode_and_the_way_back(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    await coordinator.control.async_set_mode(MODE_HOME)
    preview = await _change(hass, {"action": "auto"})
    assert any("home" in line and "set by hand" in line for line in preview["preview"]["side_effects"])
    assert preview["preview"]["way_back"]["mode"] == MODE_HOME
    done = await _change(hass, {"action": "auto", "confirmation": preview["confirmation"]})
    assert done["changed"] is True and coordinator.control.mode == MODE_AUTO


async def test_permission_is_the_dashboard_control_of_the_entities(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    no_rights = MockUser(name="Guest").add_to_hass(hass)  # no group: no control at all
    read_only = MockUser(name="Reader", groups=[await hass.auth.async_get_group(GROUP_ID_READ_ONLY)]).add_to_hass(hass)
    user_group = MockUser(name="Member", groups=[await hass.auth.async_get_group(GROUP_ID_USER)]).add_to_hass(hass)

    def ctx(user: MockUser) -> llm.LLMContext:
        return llm.LLMContext(platform="test", context=Context(user_id=user.id), language="en", assistant="conversation", device_id=None)

    assert (await _change(hass, {"action": "auto"}, ctx(no_rights)))["reason"] == "not_allowed"
    assert (await _change(hass, {"action": "auto"}, ctx(read_only)))["reason"] == "not_allowed"
    assert (await _change(hass, {"action": "holiday", "end": _in_days(2)}, ctx(no_rights)))["reason"] == "not_allowed"
    granted = await _change(hass, {"action": "auto"}, ctx(user_group))
    assert granted.get("reason") != "not_allowed"
    assert "confirmation" in (await _change(hass, {"action": "holiday", "end": _in_days(2)}, ctx(user_group)))
    unknown = llm.LLMContext(platform="test", context=Context(user_id="unknown"), language="en", assistant="conversation", device_id=None)
    assert (await _change(hass, {"action": "auto"}, unknown))["reason"] == "not_allowed"
    assert coordinator.control.mode == MODE_AUTO


async def test_the_rate_limit_is_reached_by_real_changes(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await _set_up(hass, entry)
    for step in range(llm_control.RATE_LIMIT):
        if step % 2 == 0:
            args = {"action": "holiday", "end": _in_days(2 + step / 100)}
        else:
            args = {"action": "auto"}
        preview = await _change(hass, args)
        done = await _change(hass, {**args, "confirmation": preview["confirmation"]})
        assert done["changed"] is True, (step, done)
    end = _in_days(2)
    preview_refused = await _change(hass, {"action": "holiday", "end": end})
    assert preview_refused.get("reason") is None and "confirmation" in preview_refused  # a preview is not refused for the rate
    refused = await _change(hass, {"action": "holiday", "end": end, "confirmation": preview_refused["confirmation"]})
    assert refused == {"house": entry.title, "changed": False, "reason": "rate_limited", "per_hour": llm_control.RATE_LIMIT}


async def test_the_change_module_imports_no_llm_and_the_coordinator_uses_the_state_class(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    source = pathlib.Path(llm_state.__file__).read_text(encoding="utf-8")
    assert "helpers import llm" not in source and "llm_control" not in source
    from custom_components.degree_dealer.coordinator import coordinator as coordinator_module
    assert coordinator_module.ChangeState is llm_state.ChangeState
    coordinator = await _set_up(hass, entry)
    assert isinstance(coordinator.llm_control, llm_state.ChangeState)


async def test_a_result_says_the_thermostats_are_not_confirmed(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await _set_up(hass, entry)
    end = _in_days(3)
    preview = await _preview_holiday(hass, end)
    done = await _change(hass, {"action": "holiday", "end": end, "confirmation": preview["confirmation"]})
    assert done["changed"] is True and done["thermostats_confirmed"] is False


async def _stored(coordinator: DegreeDealerCoordinator) -> dict[str, Any]:
    """What the house has in its storage, read back from the store (not from the object, and not saved again first)."""
    return await coordinator.control._store.async_load()


async def test_asking_for_the_holiday_already_set_is_refused_as_already_holiday(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    control = coordinator.control
    end = _in_days(3)
    preview = await _preview_holiday(hass, end)
    assert (await _change(hass, {"action": "holiday", "end": end, "confirmation": preview["confirmation"]}))["changed"] is True
    again = await _change(hass, {"action": "holiday", "end": end})
    assert again["changed"] is False and again["reason"] == "already_holiday" and again["end"] is not None
    assert "confirmation" not in again
    assert control.mode == MODE_HOLIDAY


async def test_asking_for_the_early_holiday_already_set_is_refused_as_already_holiday(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = await _set_up(hass, entry)
    control = coordinator.control
    end = _in_days(0.5)
    with patch.object(control, "_heat_up_lead", return_value=500.0):
        preview = await _preview_holiday(hass, end)
        assert (await _change(hass, {"action": "holiday", "end": end, "confirmation": preview["confirmation"]}))["changed"] is True
        assert control.mode == MODE_AUTO and control.home_until == datetime.fromisoformat(end) + ARRIVAL_GRACE
        again = await _change(hass, {"action": "holiday", "end": end})
    assert again["reason"] == "already_holiday" and "confirmation" not in again
