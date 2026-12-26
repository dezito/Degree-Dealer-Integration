"""Degree Dealer - district heating optimiser for Home Assistant."""
from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_CORE_CONFIG_UPDATE
from homeassistant.core import Event, HomeAssistant, callback

from .cards import async_load_cards, async_unload_cards
from .const import CONF_DASHBOARD, PLATFORMS
from .coordinator import DegreeDealerCoordinator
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
    entry.async_on_unload(entry.add_update_listener(_async_reload))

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


async def async_unload_entry(hass: HomeAssistant, entry: DegreeDealerConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.async_save()
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: DegreeDealerConfigEntry) -> None:
    """Delete what was learnt about the house and the edited dashboard together with the entry."""
    await DegreeDealerCoordinator(hass, entry).async_remove_store()
    await async_remove_dashboard(hass, entry.entry_id)


async def _async_reload(hass: HomeAssistant, entry: DegreeDealerConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
