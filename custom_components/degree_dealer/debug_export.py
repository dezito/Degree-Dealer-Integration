"""Debug export: one file with what is needed to see why a room did not get warm, or a night went wrong.

The Export debug file button writes <config>/degree_dealer_debug/degree_dealer_<entry>_<time>.json.gz with the
diagnostics (the options, the latest calculation, what has been learnt, all redacted as in diagnostics.py) and the
recorded history of the last HISTORY_HOURS: the thermostats, room temperatures, valves, humidity and windows of the
rooms, the heating plant's sensors, the weather and Degree Dealer's own room thermostats and house sensors. It then
creates a notification with a download link, when a person pressed the button. The notification also links to a new
GitHub issue, prefilled with the integration's version, Home Assistant's version and the heat source type only; the file
is not in that link, the user attaches it in the form. The integration sends nothing.

Room and area names are replaced by room_<n>, also inside entity ids, as in the diagnostics. Motion and presence
sensors, the presence and distance entities and the extra heat sources (a heater switched by hand or held for nobody
home, as diagnostics redacts) are not exported: they say when somebody is at home. The setpoints and the windows over
three days can still tell that, so the notification asks to look before sharing.
Only a few attributes are kept (the setpoint and the measured temperature of a thermostat, the weather's
temperature): never friendly names or other attributes of other integrations.

The link in the notification is signed with the session of the administrator who pressed: Home Assistant shows a
notification to every user, so anyone who sees it can use the link while it is valid (LINK_VALID, said in the text).
Pressed by an automation there is no session to sign with: the notification names the file only.

The recorder is read, and its states turned into rows and redacted, in the recorder's executor; the file is written in
Home Assistant's: the event loop only gathers the diagnostics, as Download diagnostics does.
"""
from __future__ import annotations

import asyncio
import gzip
import json
import logging
import os
import re
from datetime import datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from aiohttp import web

from homeassistant.components import persistent_notification
from homeassistant.components.http import KEY_HASS_USER, HomeAssistantView
from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import HomeAssistant, State, valid_entity_id
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.http import KEY_HASS
from homeassistant.loader import async_get_integration
from homeassistant.util import dt as dt_util

from .const import (
    CONF_BOILER,
    CONF_EXPECTED_RETURN,
    CONF_HEAT_ENERGY,
    CONF_HEAT_SOURCE,
    CONF_OUTDOOR,
    CONF_POWER_PRICE,
    CONF_RETURN,
    CONF_RETURN_LIMIT,
    CONF_RETURN_TARIFF,
    CONF_ROOMS,
    CONF_SUN,
    CONF_SUPPLY,
    CONF_SUPPLY_REFERENCE,
    CONF_WEATHER,
    DOMAIN,
    HEAT_SOURCES,
    ROOM_CLIMATES,
    ROOM_HUMIDITY,
    ROOM_OPENINGS,
    ROOM_TEMPERATURES,
    ROOM_VALVES,
    SOURCE_DISTRICT,
)
from .diagnostics import _aliases, async_get_config_entry_diagnostics, redact_room_names

if TYPE_CHECKING:
    from .coordinator import DegreeDealerCoordinator

_LOGGER = logging.getLogger(__name__)

DEBUG_DIR = f"{DOMAIN}_debug"
DEBUG_FORMAT = 1
HISTORY_HOURS = 72
KEEP_FILES = 5  # per entry
LINK_VALID = timedelta(hours=1)
VIEW_URL = f"/api/{DOMAIN}/debug"
# the repository's issue tracker (manifest.json issue_tracker) and its form (.github/ISSUE_TEMPLATE/bug_report.yml)
ISSUE_URL = "https://github.com/dezito/Degree-Dealer-Integration/issues/new"
ISSUE_TEMPLATE = "bug_report.yml"
# one export of an entry at a time: two writes would prune each other's temporary file
_LOCKS: dict[str, asyncio.Lock] = {}
_NAME_RE = re.compile(r"^degree_dealer_[0-9a-z]+_\d{8}_\d{6}\.json\.gz$")

HOUSE_KEYS = (
    CONF_SUPPLY, CONF_RETURN, CONF_OUTDOOR, CONF_WEATHER, CONF_SUN, CONF_HEAT_ENERGY, CONF_SUPPLY_REFERENCE,
    CONF_RETURN_LIMIT, CONF_EXPECTED_RETURN, CONF_RETURN_TARIFF, CONF_BOILER, CONF_POWER_PRICE,
)
# never the motion and presence sensors of a room (ROOM_MOTION, ROOM_PRESENCE), nor its extra heat source
ROOM_LIST_KEYS = (ROOM_CLIMATES, ROOM_TEMPERATURES, ROOM_VALVES, ROOM_HUMIDITY, ROOM_OPENINGS)
# Degree Dealer's own entities whose history explains a night: the room thermostats and the house's sensors (not the
# house mode, the weekly plan, the savings or the heat sources, which say when nobody was home)
OWN_ENTITIES = {
    ("climate", "room"),
    *(
        ("sensor", key)
        for key in (
            "indoor_temperature", "heat_demand", "supply_advice", "return_limit_advice", "supply_return_difference",
            "return_excess", "night_setback", "comfort", "mould_risk",
        )
    ),
}
ATTRIBUTES = {
    "climate": ("temperature", "target_temp_low", "target_temp_high", "current_temperature", "hvac_action"),
    "water_heater": ("temperature", "current_temperature"),
    "weather": ("temperature", "temperature_unit"),
}


def debug_dir(hass: HomeAssistant) -> str:
    return hass.config.path(DEBUG_DIR)


def history_entity_ids(hass: HomeAssistant, coordinator: DegreeDealerCoordinator) -> list[str]:
    """The entities whose recorded history goes into the file."""
    options = coordinator.options
    ids: list[Any] = [options.get(key) for key in HOUSE_KEYS]
    for room in options.get(CONF_ROOMS) or []:
        for key in ROOM_LIST_KEYS:
            ids.extend(room.get(key) or [])
    registry = er.async_get(hass)
    ids.extend(
        item.entity_id
        for item in er.async_entries_for_config_entry(registry, coordinator.entry.entry_id)
        if (item.domain, item.translation_key) in OWN_ENTITIES
    )
    return sorted({entity_id for entity_id in ids if isinstance(entity_id, str) and valid_entity_id(entity_id)})


def _row(state: State) -> list[Any]:
    """[time (UTC), state] and the kept attributes, if any."""
    row: list[Any] = [state.last_updated.astimezone(dt_util.UTC).isoformat(timespec="seconds"), state.state]
    keys = ATTRIBUTES.get(state.entity_id.split(".", 1)[0], ())  # the recorder's LazyState has no domain
    attributes = {key: state.attributes[key] for key in keys if state.attributes.get(key) is not None}
    if attributes:
        row.append(attributes)
    return row


def _read_history(hass: HomeAssistant, start: datetime, end: datetime, entity_ids: list[str], aliases: dict[str, str]) -> dict[str, Any]:
    """Entity id -> its rows, redacted, as plain JSON values (blocking: runs in the recorder's executor)."""
    from homeassistant.components.recorder import history

    states = history.get_significant_states(
        hass,
        start,
        end,
        entity_ids,
        include_start_time_state=True,
        significant_changes_only=False,
        minimal_response=False,
        no_attributes=False,
    )
    rows = {entity_id: [_row(state) for state in states.get(entity_id, []) if isinstance(state, State)] for entity_id in entity_ids}
    return redact_room_names(json.loads(json.dumps(rows, default=str)), aliases)


async def async_history(hass: HomeAssistant, entity_ids: list[str], now: datetime, aliases: dict[str, str]) -> dict[str, Any]:
    """The rows of the entities over the last HISTORY_HOURS (with the state each had at the start), room names replaced."""
    if "recorder" not in hass.config.components or not entity_ids:
        return {"status": "no_recorder" if entity_ids else "no_entities"}
    from homeassistant.components.recorder import get_instance

    start = now - timedelta(hours=HISTORY_HOURS)
    try:
        rows = await get_instance(hass).async_add_executor_job(_read_history, hass, start, now, entity_ids, aliases)
    except Exception as err:  # noqa: BLE001 - the diagnostics are still worth a file
        _LOGGER.warning("Degree Dealer debug file without history: the recorder could not be read (%s)", type(err).__name__)
        return {"status": "error", "error": type(err).__name__}
    return {"status": "ok", "start": start.astimezone(dt_util.UTC).isoformat(timespec="seconds"), "entities": rows}


async def async_debug_data(hass: HomeAssistant, coordinator: DegreeDealerCoordinator) -> dict[str, Any]:
    """The content of the file: plain JSON values with the room names replaced."""
    now = dt_util.utcnow()
    entry = coordinator.entry
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)  # already redacted
    options = {**entry.data, **entry.options}
    aliases = _aliases(hass, options, {*coordinator.learner.rooms, *coordinator.control.rooms})
    recorded = await async_history(hass, history_entity_ids(hass, coordinator), now, aliases)
    return {
        "integration": DOMAIN,
        "format": DEBUG_FORMAT,
        "created": now.isoformat(timespec="seconds"),
        "version": (await async_get_integration(hass, DOMAIN)).version,
        "ha_version": HA_VERSION,
        "time_zone": hass.config.time_zone,
        "temperature_unit": hass.config.units.temperature_unit,
        "history_hours": HISTORY_HOURS,
        "diagnostics": diagnostics,
        "history": recorded,
    }


def _write(folder: str, name: str, prefix: str, data: dict[str, Any]) -> int:
    """Write the file, remove the oldest files of the entry (blocking)."""
    content = json.dumps(data, ensure_ascii=False, indent=1, default=str).encode("utf-8")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, name)
    with gzip.open(f"{path}.tmp", "wb") as file:
        file.write(content)
    os.replace(f"{path}.tmp", path)
    own = sorted(file for file in os.listdir(folder) if file.startswith(prefix) and _NAME_RE.match(file))
    # and what a write that failed left behind
    left = [file for file in os.listdir(folder) if file.startswith(prefix) and file.endswith(".tmp") and _NAME_RE.match(file[:-4])]
    for old in own[:-KEEP_FILES] + left:
        os.remove(os.path.join(folder, old))
    return os.path.getsize(path)


def _remove_files(folder: str, prefix: str) -> None:
    """Remove every debug file of an entry (blocking)."""
    if not os.path.isdir(folder):
        return
    for file in os.listdir(folder):
        name = file[:-4] if file.endswith(".tmp") else file
        if file.startswith(prefix) and _NAME_RE.match(name):
            os.remove(os.path.join(folder, file))
    if not os.listdir(folder):
        os.rmdir(folder)


async def async_remove_debug_files(hass: HomeAssistant, entry_id: str) -> None:
    """The entry's debug files hold its rooms' history: they go with the entry."""
    try:
        await hass.async_add_executor_job(_remove_files, debug_dir(hass), file_prefix(entry_id))
    except OSError as err:
        _LOGGER.warning("The Degree Dealer debug files could not all be removed from %s (%s)", DEBUG_DIR, type(err).__name__)
    _LOCKS.pop(entry_id, None)


def file_prefix(entry_id: str) -> str:
    """The start of the entry's file names (a part of the entry id, so two entries keep their own files)."""
    return f"{DOMAIN}_{re.sub(r'[^0-9a-z]', '', entry_id.lower())[:8] or 'entry'}_"


async def async_export_debug(hass: HomeAssistant, coordinator: DegreeDealerCoordinator) -> str:
    """Write the debug file, returns its name (in debug_dir)."""
    entry_id = coordinator.entry.entry_id
    async with _LOCKS.setdefault(entry_id, asyncio.Lock()):
        data = await async_debug_data(hass, coordinator)
        prefix = file_prefix(entry_id)
        name = f"{prefix}{dt_util.now().strftime('%Y%m%d_%H%M%S')}.json.gz"
        size = await hass.async_add_executor_job(_write, debug_dir(hass), name, prefix, data)
    _LOGGER.info("Degree Dealer debug file written to %s (%s kB)", os.path.join(DEBUG_DIR, name), round(size / 1024))
    return name


def _session_token(hass: HomeAssistant) -> str | None:
    """The refresh token of the administrator who pressed in the UI (websocket) or through the REST API; None for an
    automation, whose link Home Assistant would sign with its read-only content user (refused by the view), and for an
    automation a user who is not an administrator set off (its task carries that user's connection)."""
    from homeassistant.components import websocket_api
    from homeassistant.components.http import KEY_HASS_REFRESH_TOKEN_ID
    from homeassistant.helpers.http import current_request

    token_id = None
    if (connection := websocket_api.current_connection.get()) is not None and connection.refresh_token_id:
        token_id = connection.refresh_token_id
    elif (request := current_request.get()) is not None and KEY_HASS_REFRESH_TOKEN_ID in request:
        token_id = request[KEY_HASS_REFRESH_TOKEN_ID]
    token = hass.auth.async_get_refresh_token(token_id) if token_id else None
    return token_id if token is not None and token.user.is_admin else None


def issue_link(version: str, ha_version: str, heat_source: str | None) -> str:
    """The GitHub form for a new issue, prefilled with the integration's version, Home Assistant's version and the heat
    source type (only when it is one of HEAT_SOURCES). Nothing else: no names, entity ids, paths or times; the debug file
    is attached by the user in the form."""
    fields = {"template": ISSUE_TEMPLATE, "version": version, "ha_version": ha_version}
    if heat_source in HEAT_SOURCES:
        fields["heat_source"] = heat_source
    return f"{ISSUE_URL}?{urlencode(fields)}"


def _download_link(hass: HomeAssistant, name: str) -> str | None:
    """Link to the file signed with the session of who pressed, valid for LINK_VALID; None without one."""
    try:
        from homeassistant.components.http.auth import async_sign_path

        if (token := _session_token(hass)) is None:
            return None
        return async_sign_path(hass, f"{VIEW_URL}/{name}", LINK_VALID, refresh_token_id=token)
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("No download link for %s: %s", name, err)
        return None


async def async_notify_debug(hass: HomeAssistant, coordinator: DegreeDealerCoordinator, name: str) -> None:
    """Notification with the download link and what the file holds (pressed without a session, by an automation, the
    file is named only)."""
    from .dashboard import dashboard_language, load_texts

    texts = await hass.async_add_executor_job(load_texts, dashboard_language(hass.config.language))
    link = _download_link(hass, name)
    file = f"{DEBUG_DIR}/{name}"
    values = {"file": file, "days": HISTORY_HOURS // 24}  # the texts say the link works for an hour (LINK_VALID)
    if link:
        download = f'<a href="{link}" target="_blank" download="{name}">⬇️ {name}</a>'
        message = texts["debug_exported"].format(download=download, **values)
    else:
        message = texts["debug_exported_file"].format(**values)
    try:  # a failure drops only the paragraph with the GitHub link, never the message that the file is ready
        issue = issue_link(
            str((await async_get_integration(hass, DOMAIN)).version),
            HA_VERSION,
            coordinator.options.get(CONF_HEAT_SOURCE, SOURCE_DISTRICT),
        )
        anchor = f'<a href="{issue}" target="_blank" rel="noreferrer">{texts["debug_issue_link"]}</a>'
        message += "\n\n" + texts["debug_issue"].format(issue=anchor)
    except Exception as err:  # noqa: BLE001 - the notification is still worth showing
        _LOGGER.debug("No GitHub issue link in the debug notification (%s)", type(err).__name__)
    persistent_notification.async_create(
        hass,
        message,
        title=texts["debug_title"],
        notification_id=f"{DOMAIN}_{coordinator.entry.entry_id}_debug",
    )


class DebugDownloadView(HomeAssistantView):
    """Download of a debug file for an administrator (logged in, or the signed link of the notification)."""

    url = VIEW_URL + "/{name}"
    name = f"api:{DOMAIN}:debug"
    requires_auth = True

    async def get(self, request: web.Request, name: str) -> web.StreamResponse:
        hass: HomeAssistant = request.app[KEY_HASS]
        user = request.get(KEY_HASS_USER)
        if user is None or not user.is_admin:
            return web.Response(status=HTTPStatus.UNAUTHORIZED)
        if not _NAME_RE.match(name):
            return web.Response(status=HTTPStatus.NOT_FOUND)
        path = os.path.join(debug_dir(hass), name)
        if not await hass.async_add_executor_job(os.path.isfile, path):
            return web.Response(status=HTTPStatus.NOT_FOUND)
        return web.FileResponse(
            path, headers={"Content-Disposition": f'attachment; filename="{name}"', "Content-Type": "application/gzip"}
        )
