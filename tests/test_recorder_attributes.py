"""Recorder attributes: the large lists are left out of the recorded state attributes."""
from __future__ import annotations

import json
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any

import pytest

from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import Event, HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.degree_dealer.coordinator import RoomStatus
from custom_components.degree_dealer.model import SetbackOption
from custom_components.degree_dealer.sensor import DegreeDealerSensor

from .conftest import set_plant

UNRECORDED = {"rooms", "options", "last_night"}
# Home Assistant stores attributes only below MAX_STATE_ATTRS_BYTES (16 KiB); stay well below it
LIMIT = 12 * 1024


def _room(index: int) -> dict[str, Any]:
    return RoomStatus(
        area_id=f"area_{index:02d}_abcdef0123456789",
        name=f"Room number {index}",
        temperature=21.37,
        setpoint=21.5,
        demand=63.2,
        cold_minutes=12.0,
        exclude=False,
        time_constant=48.3,
        heat_up_rate=1.23,
        window_open=False,
        occupied=True,
        last_motion=datetime(2026, 1, 1, 12, 0, tzinfo=UTC),
        humidity=45.6,
        fast_drop=0.31,
        fast_time_constant=3.4,
        slow_time_constant=52.1,
    ).as_dict()


def _option(depth: float) -> dict[str, Any]:
    option = SetbackOption(
        depth=depth, lowest_temperature=17.4, saving_kwh=3.21, saving_cost=2.46, penalty_cost=0.87, recovery_hours=2.5
    )
    return {**asdict(option), "net": round(option.net, 2)}


def _attributes_bytes(state: State) -> bytes:
    from homeassistant.components.recorder.db_schema import StateAttributes

    event = Event(EVENT_STATE_CHANGED, {"entity_id": state.entity_id, "new_state": state, "old_state": None})
    return StateAttributes.shared_attrs_bytes_from_event(event, None)


def test_unrecorded_attributes_declared() -> None:
    effective = DegreeDealerSensor._unrecorded_attributes | DegreeDealerSensor._entity_component_unrecorded_attributes
    assert UNRECORDED <= effective


async def test_large_attributes_not_recorded(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    pytest.importorskip("homeassistant.components.recorder.db_schema")
    set_plant(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    registry = er.async_get(hass)
    indoor_id = registry.async_get_entity_id("sensor", "degree_dealer", f"{entry.entry_id}_indoor_temperature")
    night_id = registry.async_get_entity_id("sensor", "degree_dealer", f"{entry.entry_id}_night_setback")
    assert indoor_id and night_id

    # the state_info (with the entity's unrecorded attributes) comes from the real entity
    indoor = hass.states.get(indoor_id)
    night = hass.states.get(night_id)
    assert indoor and night
    for state in (indoor, night):
        assert UNRECORDED <= set(state.state_info["unrecorded_attributes"])

    rooms = [_room(index) for index in range(50)]
    options = [_option(depth / 2) for depth in range(1, 21)]
    last_night = {"date": "2026-01-01", "depth": 2.0, "lowest": 18.1, "comfort_reached": True, "valid": True}
    indoor_attrs = {**indoor.attributes, "rooms": rooms}
    night_attrs = {**night.attributes, "options": options, "last_night": last_night, "max_setback": 10}

    for entity_id, attrs, omitted in (
        (indoor_id, indoor_attrs, ["rooms"]),
        (night_id, night_attrs, ["options", "last_night"]),
    ):
        state = State(entity_id, "20", attrs, state_info=hass.states.get(entity_id).state_info)
        recorded = _attributes_bytes(state)
        assert len(recorded) < LIMIT
        for key in omitted:
            assert key.encode() not in recorded
        # what is left out is larger than what is recorded: the keys really are omitted
        omitted_size = len(json.dumps({key: attrs[key] for key in omitted}))
        assert omitted_size > len(recorded)
    # without the unrecorded attributes this many rooms would exceed the recorder's limit, and
    # the recorder would drop all attributes of the state (here: an empty object)
    assert _attributes_bytes(State(indoor_id, "20", indoor_attrs)) == b"{}"
    # unit and state class stay for the long-term statistics
    kept = _attributes_bytes(State(indoor_id, "20", indoor_attrs, state_info=indoor.state_info))
    assert b"unit_of_measurement" in kept
    assert b"state_class" in kept
