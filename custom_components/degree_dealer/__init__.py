"""Degree Dealer - district heating optimiser for Home Assistant."""
from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_CORE_CONFIG_UPDATE, Platform
from homeassistant.core import CoreState, Event, HassJob, HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv, entity_registry as er
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.issue_registry import async_delete_issue
from homeassistant.helpers.service import async_register_platform_entity_service
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.typing import ConfigType

from .cards import async_load_cards, async_unload_cards
from .const import (
    CONF_AWAY_TEMPERATURE,
    BOILER_KEYS,
    CONF_BOILER,
    CONF_CONTROL_MODE,
    CONF_PLANT_CONTROL,
    CONF_HEAT_SOURCE,
    CONF_DASHBOARD,
    CONF_NIGHT_END,
    CONF_NIGHT_START,
    CONF_PRESENCE,
    CONF_REGULATION,
    CONF_ROOMS,
    DOMAIN,
    HEATER_KEYS,
    LIMIT_MODES,
    LIVE_KEYS,
    PLATFORMS,
    ROOM_AREA,
    ROOM_CLIMATES,
    ROOM_CONTROL,
    ROOM_VALVE_CONTROL,
    SOURCE_SETTINGS,
    ROOM_EXCLUDE,
    ROOM_HEATER,
    WEEKDAYS,
)
from .controller import ISSUE, ISSUE_BOILER, ISSUE_PLANT, ISSUE_VALVE, control_store, controlled_rooms, room_unique_id
from .coordinator import HOUSE_SENSOR_ISSUES, PROBLEM_ISSUES, DegreeDealerCoordinator
from .dashboard import async_remove_dashboard, async_setup_dashboard
from .dashboard_repair import async_clear_saved_copy_issue
from .debug_export import DebugDownloadView, async_remove_debug_files
from .history_export import HistoryDownloadView, async_remove_history_files
from .heater_control import ISSUE_STUCK, heater_rooms
from .plant_control import plant_entity
from .valves import room_valves
from .notifier import notify_store
try:  # the AI tools (llm_tools.py): if they cannot be imported, the integration still sets up
    from .llm_tools import async_register_llm_api, async_unregister_llm_api
except Exception:  # noqa: BLE001
    logging.getLogger(__name__).exception("Could not import the Degree Dealer AI tools")
    async_register_llm_api = async_unregister_llm_api = None  # type: ignore[assignment]
try:  # the AI change tools (llm_control.py): a second API, ticked on its own
    from .llm_control import async_register_control_api, async_unregister_control_api
except Exception:  # noqa: BLE001
    logging.getLogger(__name__).exception("Could not import the Degree Dealer AI change tools")
    async_register_control_api = async_unregister_control_api = None  # type: ignore[assignment]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
_LOGGER = logging.getLogger(__name__)

type DegreeDealerConfigEntry = ConfigEntry[DegreeDealerCoordinator]


async def _async_set_weekly_plan(entity: Entity, call: ServiceCall) -> None:
    if (change := getattr(entity, "async_set_weekly_plan", None)) is None:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="not_a_weekly_plan")
    await change({day: call.data[day] for day in WEEKDAYS if day in call.data})


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """The action is there also while the entry is not loaded, so automations with it are valid."""
    async_register_platform_entity_service(
        hass,
        DOMAIN,
        "set_weekly_plan",
        entity_domain=Platform.SENSOR,
        schema={vol.Optional(day): dict for day in WEEKDAYS},
        func=_async_set_weekly_plan,
    )
    async_register_platform_entity_service(
        hass,
        DOMAIN,
        "hold_temperature",
        entity_domain=Platform.CLIMATE,
        schema={
            vol.Required("temperature"): vol.Coerce(float),
            vol.Optional("until"): cv.time,
            vol.Optional("duration"): cv.positive_time_period,
        },
        func="async_hold_temperature",
    )
    if getattr(hass, "http", None) is not None:
        hass.http.register_view(DebugDownloadView())
        hass.http.register_view(HistoryDownloadView())
    return True


async def async_setup_entry(hass: HomeAssistant, entry: DegreeDealerConfigEntry) -> bool:
    # the first step, before anything that can fail: Home Assistant fails a conversation agent that ticks an API
    # which is not registered. It stays registered over unload, reload and a failed setup (see async_remove_entry)
    if async_register_llm_api is not None:
        async_register_llm_api(hass)
    if async_register_control_api is not None:
        async_register_control_api(hass)  # independent of the read-only API: a failure in one does not affect the other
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

    # before the stop event: on that one the integrations of the plugs and heat pumps close too
    entry.async_on_unload(hass.async_add_shutdown_job(HassJob(coordinator.control.async_stop_heaters)))

    @callback
    def _config_updated(event: Event) -> None:
        # the moment the unit system changed (a thermostat may write its state in the new unit in
        # the same event, before this listener)
        coordinator.note_unit(event.time_fired)

    entry.async_on_unload(hass.bus.async_listen(EVENT_CORE_CONFIG_UPDATE, _config_updated))
    if hass.state is not CoreState.running:
        # the integrations of the sensors may load after this one: what was missing is there now, not only at the next update
        async def _started(_hass: HomeAssistant) -> None:
            await coordinator.async_request_refresh()

        entry.async_on_unload(async_at_started(hass, _started))
    if replay_pending:
        # first start, or one that did not finish (restart during the replay, no recorder yet, a failure): learn from
        # everything the recorder has, in the background
        entry.async_create_background_task(hass, coordinator.async_learn_from_history(), "degree_dealer learn from history")
    return True


def _remove_old_rooms(hass: HomeAssistant, entry: DegreeDealerConfigEntry, options: dict[str, Any]) -> None:
    """The entities that no longer apply leave the registry: of a room taken out, a room no longer
    controlled, the limits of another control mode, and the settings that are no entities any more."""
    controlled = {room[ROOM_AREA] for room in controlled_rooms(options)}
    wanted = {f"{entry.entry_id}_{CONF_REGULATION}"}  # starts like a room's
    for room in options[CONF_ROOMS]:
        keys = [ROOM_EXCLUDE]
        if room.get(ROOM_CLIMATES):
            keys.append(ROOM_CONTROL)
        if room[ROOM_AREA] in controlled:
            keys += ["room", "offset", "boost"]
            if room_valves(room):
                keys.append(ROOM_VALVE_CONTROL)
            if room.get(ROOM_HEATER):
                keys.append("heater")
        wanted |= {room_unique_id(entry.entry_id, room[ROOM_AREA], key) for key in keys}
    unwanted = {f"{entry.entry_id}_{key}" for key, mode in LIMIT_MODES.items() if mode != options[CONF_CONTROL_MODE]}
    unwanted |= {f"{entry.entry_id}_{key}" for key in (CONF_NIGHT_START, CONF_NIGHT_END, CONF_PRESENCE, CONF_AWAY_TEMPERATURE)}
    unwanted |= {f"{entry.entry_id}_{key}" for key, sources in SOURCE_SETTINGS.items() if options[CONF_HEAT_SOURCE] not in sources}
    if not heater_rooms(options):
        unwanted |= {f"{entry.entry_id}_{key}" for key in HEATER_KEYS}
    if not options.get(CONF_BOILER):
        unwanted |= {f"{entry.entry_id}_{key}" for key in BOILER_KEYS}
    if plant_entity(options) is None:
        unwanted.add(f"{entry.entry_id}_{CONF_PLANT_CONTROL}")
    if not options[CONF_DASHBOARD]:
        unwanted.add(f"{entry.entry_id}_reset_dashboard")  # no dashboard to reset
    registry = er.async_get(hass)
    for item in er.async_entries_for_config_entry(registry, entry.entry_id):
        if item.unique_id in unwanted or (item.unique_id.startswith(f"{entry.entry_id}_room_") and item.unique_id not in wanted):
            registry.async_remove(item.entity_id)


async def async_unload_entry(hass: HomeAssistant, entry: DegreeDealerConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.async_save()
        await entry.runtime_data.notifier.async_save()
        await entry.runtime_data.control.async_close()
        # the house sensor repairs stay over an unload, as the other repairs do: the first update after a reload
        # settles them, and they are deleted only with the entry (async_remove_entry)
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: DegreeDealerConfigEntry) -> None:
    """Delete what was learnt about the house, the edited dashboard and the exported files together with the entry."""
    if async_unregister_llm_api is not None:
        # the AI tools go when the last entry is removed (not on unload: a conversation agent may still tick them).
        # Guarded: a failure here must not skip the release of the thermostats below.
        try:
            async_unregister_llm_api(hass, entry.entry_id)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Could not remove the Degree Dealer AI tools")
    if async_unregister_control_api is not None:
        try:
            async_unregister_control_api(hass, entry.entry_id)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Could not remove the Degree Dealer AI change tools")
    coordinator = DegreeDealerCoordinator(hass, entry)
    await coordinator.control.async_load()
    if coordinator.control.enabled or coordinator.control.handing or any(room.valves for room in coordinator.control.rooms.values()) or any(state.on for state in coordinator.control.heaters.rooms.values()):
        await coordinator.control.async_release()
    if coordinator.control.plant.holds:
        await coordinator.control.async_release_plant()
    await coordinator.async_remove_store()
    await control_store(hass, entry.entry_id).async_remove()
    await notify_store(hass, entry.entry_id).async_remove()
    for key in (ISSUE, ISSUE_VALVE, ISSUE_PLANT, ISSUE_BOILER, ISSUE_STUCK, *PROBLEM_ISSUES, *HOUSE_SENSOR_ISSUES):
        async_delete_issue(hass, DOMAIN, f"{key}_{entry.entry_id}")
    await async_remove_dashboard(hass, entry.entry_id)
    await async_remove_debug_files(hass, entry.entry_id)
    await async_remove_history_files(hass, entry.entry_id)


async def _async_options_changed(hass: HomeAssistant, entry: DegreeDealerConfigEntry) -> None:
    """Reload, unless only settings changed that the dashboard has too: those apply at once."""
    coordinator = entry.runtime_data
    before, after = coordinator.loaded_options, coordinator.options
    coordinator.loaded_options = after
    changed = {key for key in before.keys() | after.keys() if before.get(key) != after.get(key)}
    if changed == {CONF_ROOMS}:
        # the valve switch: a reload would leave the room alone until the next update
        plain = [[{key: value for key, value in room.items() if key != ROOM_VALVE_CONTROL} for room in options[CONF_ROOMS]] for options in (before, after)]
        if plain[0] == plain[1]:
            await coordinator.async_apply_settings()
            return
    if changed and changed <= set(LIVE_KEYS):
        await coordinator.async_apply_settings()
        return
    await hass.config_entries.async_reload(entry.entry_id)
