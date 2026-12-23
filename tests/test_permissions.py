"""button.press and switch.turn_on are not admin checked by Home Assistant: the entities check it themselves."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import Unauthorized

from custom_components.degree_dealer.coordinator import DegreeDealerCoordinator

from .conftest import set_plant

BUTTON = {"entity_id": "button.degree_dealer_learn_from_history"}
SWITCH = {"entity_id": "switch.degree_dealer_try_setbacks"}


async def _user(hass: HomeAssistant) -> Context:
    """A normal user: may control entities, is no administrator. Create it after hass_admin_user: the first user of an
    installation becomes its owner."""
    user = await hass.auth.async_create_user("Test user", group_ids=["system-users"])
    assert not user.is_admin
    return Context(user_id=user.id)


async def _setup(hass: HomeAssistant, entry) -> None:  # type: ignore[no-untyped-def]
    set_plant(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_the_learn_button_needs_an_administrator(hass: HomeAssistant, entry, hass_admin_user) -> None:
    await _setup(hass, entry)
    with patch.object(DegreeDealerCoordinator, "async_learn_from_history", new=AsyncMock()) as replay:
        with pytest.raises(Unauthorized):
            await hass.services.async_call("button", "press", BUTTON, blocking=True, context=await _user(hass))
        await hass.async_block_till_done(wait_background_tasks=True)
        assert replay.await_count == 0
        for context in (Context(user_id=hass_admin_user.id), Context()):  # (an automation has no user)
            await hass.services.async_call("button", "press", BUTTON, blocking=True, context=context)
            await hass.async_block_till_done(wait_background_tasks=True)
        assert replay.await_count == 2


async def test_the_explore_switch_needs_an_administrator(hass: HomeAssistant, entry, hass_admin_user) -> None:
    await _setup(hass, entry)
    assert hass.states.get(SWITCH["entity_id"]) is not None
    before = entry.runtime_data.learner.exploring
    with pytest.raises(Unauthorized):
        await hass.services.async_call("switch", "toggle", SWITCH, blocking=True, context=await _user(hass))
    assert entry.runtime_data.learner.exploring is before
    for context in (Context(user_id=hass_admin_user.id), Context()):
        await hass.services.async_call("switch", "toggle", SWITCH, blocking=True, context=context)
    assert entry.runtime_data.learner.exploring is before  # toggled twice
    await hass.services.async_call("switch", "turn_on", SWITCH, blocking=True, context=Context(user_id=hass_admin_user.id))
    assert entry.runtime_data.learner.exploring is True
