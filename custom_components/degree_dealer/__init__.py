"""Degree Dealer - district heating optimiser for Home Assistant."""
from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_CORE_CONFIG_UPDATE
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.issue_registry import async_delete_issue

from .cards import async_load_cards, async_unload_cards
from .const import (
    CONF_CONTROL_MODE,
    CONF_DASHBOARD,
    CONF_REGULATION,
    CONF_ROOMS,
    DOMAIN,
    LIMIT_MODES,
    LIVE_KEYS,
    PLATFORMS,
    ROOM_AREA,
    ROOM_CLIMATES,
    ROOM_CONTROL,
    ROOM_EXCLUDE,
    ROOM_SCHEDULE,
)
from .controller import ISSUE, control_store, controlled_rooms, room_unique_id
from .coordinator import PROBLEM_ISSUES, DegreeDealerCoordinator
from .dashboard import async_remove_dashboard, async_setup_dashboard
from .dashboard_repair import async_clear_saved_copy_issue

type DegreeDealerConfigEntry = ConfigEntry[DegreeDealerCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: DegreeDealerConfigEntry) -> bool:
    coordinator = DegreeDealerCoordinator(hass, entry)
    await coordinator.async_load()
    replay_pending = coordinator.history_replay_pending()
    if not replay_pending:
        # before the first refresh: its data (history_status) must not show an interrupted replay as running
        coordinator.settle_interrupted_history()
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    _remove_old_rooms(hass, entry, coordinator.options)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # registered before the cards are loaded: Home Assistant also runs it when a later setup step fails
    entry.async_on_unload(lambda: async_unload_cards(hass, entry.entry_id))
    # the dashboard cards are for every dashboard, not only the generated one: independent of the dashboard option
    await async_load_cards(hass, entry.entry_id)
    if coordinator.options[CONF_DASHBOARD]:
        # after the platforms, so the sensors' entity ids are in the registry
        await async_setup_dashboard(hass, entry, coordinator.options)
    else:
        # no dashboard, so no saved copy of it to reset
        async_clear_saved_copy_issue(hass, entry.entry_id)
    entry.async_on_unload(entry.add_update_listener(_async_options_changed))
    # from the next update on (the thermostats' integrations have loaded by then)
    coordinator.control.ready = True
    entry.async_on_unload(coordinator.control.async_track())

    @callback
    def _config_updated(event: Event) -> None:
        # the moment the unit system changed (a thermostat may write its state in the new unit in
        # the same event, before this listener)
        coordinator.note_unit(event.time_fired)

    entry.async_on_unload(hass.bus.async_listen(EVENT_CORE_CONFIG_UPDATE, _config_updated))
    if replay_pending:
        # first start, or one that did not finish (restart during the replay, no recorder yet, a failure): learn from
        # everything the recorder has, in the background
        entry.async_create_background_task(hass, coordinator.async_learn_from_history(), "degree_dealer learn from history")
    return True


def _remove_old_rooms(hass: HomeAssistant, entry: DegreeDealerConfigEntry, options: dict[str, Any]) -> None:
    """The entities that no longer apply leave the registry: of a room taken out, a room no longer
    controlled or without a schedule, and the limits of another control mode."""
    controlled = {room[ROOM_AREA] for room in controlled_rooms(options)}
    wanted = {f"{entry.entry_id}_{CONF_REGULATION}"}  # starts like a room's
    for room in options[CONF_ROOMS]:
        keys = [ROOM_EXCLUDE]
        if room.get(ROOM_CLIMATES):
            keys.append(ROOM_CONTROL)
        if room[ROOM_AREA] in controlled:
            keys += ["room", "day_temperature", ROOM_SCHEDULE]
            if room.get(ROOM_SCHEDULE):
                keys.append("reduced_temperature")
        wanted |= {room_unique_id(entry.entry_id, room[ROOM_AREA], key) for key in keys}
    unwanted = {f"{entry.entry_id}_{key}" for key, mode in LIMIT_MODES.items() if mode != options[CONF_CONTROL_MODE]}
    registry = er.async_get(hass)
    for item in er.async_entries_for_config_entry(registry, entry.entry_id):
        if item.unique_id in unwanted or (item.unique_id.startswith(f"{entry.entry_id}_room_") and item.unique_id not in wanted):
            registry.async_remove(item.entity_id)


async def async_unload_entry(hass: HomeAssistant, entry: DegreeDealerConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.async_save()
        await entry.runtime_data.control.async_close()
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: DegreeDealerConfigEntry) -> None:
    """Delete what was learnt about the house and the edited dashboard together with the entry."""
    coordinator = DegreeDealerCoordinator(hass, entry)
    await coordinator.control.async_load()
    if coordinator.control.enabled or coordinator.control.handing:
        await coordinator.control.async_release()
    await coordinator.async_remove_store()
    await control_store(hass, entry.entry_id).async_remove()
    for key in (ISSUE, *PROBLEM_ISSUES):
        async_delete_issue(hass, DOMAIN, f"{key}_{entry.entry_id}")
    await async_remove_dashboard(hass, entry.entry_id)


async def _async_options_changed(hass: HomeAssistant, entry: DegreeDealerConfigEntry) -> None:
    """Reload, unless only settings changed that the dashboard has too: those apply at once."""
    coordinator = entry.runtime_data
    before, after = coordinator.loaded_options, coordinator.options
    coordinator.loaded_options = after
    changed = {key for key in before.keys() | after.keys() if before.get(key) != after.get(key)}
    if changed and changed <= set(LIVE_KEYS):
        await coordinator.async_apply_settings()
        return
    await hass.config_entries.async_reload(entry.entry_id)
