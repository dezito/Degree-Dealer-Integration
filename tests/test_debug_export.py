"""The debug file: diagnostics and the last 3 days of history, without room names or presence."""
from __future__ import annotations

import gzip
import json
import re
from datetime import timedelta
from http import HTTPStatus
from pathlib import Path
from types import SimpleNamespace

import pytest

from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant.components.recorder.common import async_wait_recording_done

from homeassistant.components import websocket_api
from homeassistant.components.http.auth import async_sign_path
from homeassistant.components.recorder import history as recorder_history

from custom_components.degree_dealer import debug_export
from custom_components.degree_dealer.const import (
    CONF_ROOMS,
    CONF_WORKDAY,
    ROOM_HEATER,
    ROOM_HEATER_METER,
    ROOM_MOTION,
    ROOM_PRESENCE,
)
from custom_components.degree_dealer.debug_export import _write, history_entity_ids
from custom_components.degree_dealer.download import KEEP_FILES, LINK_VALID, file_prefix

from .conftest import SUPPLY, set_climate, set_plant


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(recorder_mock, enable_custom_integrations) -> None:  # type: ignore[no-untyped-def]
    """The recorder has to start before hass, so it is requested first in this module."""


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(debug_export, "debug_dir", lambda hass: str(tmp_path))
    return tmp_path


def _button(hass: HomeAssistant, entry) -> str:  # type: ignore[no-untyped-def]
    entity_id = er.async_get(hass).async_get_entity_id("button", "degree_dealer", f"{entry.entry_id}_export_debug")
    assert entity_id is not None
    return entity_id


async def test_the_debug_file_has_the_history_without_names_or_presence(
    hass: HomeAssistant, entry, folder: Path, monkeypatch, hass_access_token, hass_read_only_access_token, hass_client_no_auth
) -> None:
    notifications: list[dict] = []
    monkeypatch.setattr(
        debug_export.persistent_notification, "async_create",
        lambda hass, message, title=None, notification_id=None: notifications.append(
            {"message": message, "title": title, "id": notification_id}
        ),
    )
    set_plant(hass)
    set_climate(hass, "climate.living_trv", 20.5, 21.0, "heating")
    hass.states.async_set("sensor.living_temperature", "20.4", {"friendly_name": "Living room temperature"})
    hass.states.async_set("binary_sensor.living_motion", "on")
    hass.states.async_set("binary_sensor.living_window", "off")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)  # the first replay of the history
    await async_wait_recording_done(hass)
    button = _button(hass, entry)
    assert er.async_get(hass).async_get(button).entity_category == "diagnostic"
    # not for a user who is not an administrator
    user = await hass.auth.async_create_user("Test user", group_ids=["system-users"])
    with pytest.raises(Unauthorized):
        await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True, context=Context(user_id=user.id))
    assert not list(folder.iterdir())

    # pressed in the UI: the websocket connection of the administrator's session
    token = hass.auth.async_validate_access_token(hass_access_token)
    reset = websocket_api.current_connection.set(SimpleNamespace(refresh_token_id=token.id))  # type: ignore[arg-type]
    try:
        await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True, context=Context(user_id=token.user.id))
    finally:
        websocket_api.current_connection.reset(reset)
    files = list(folder.iterdir())
    assert len(files) == 1 and files[0].name.startswith(file_prefix(entry.entry_id))
    text = gzip.decompress(files[0].read_bytes()).decode("utf-8")
    data = json.loads(text)
    assert data["integration"] == "degree_dealer" and data["history_hours"] == 72
    assert data["diagnostics"]["options"]["supply_temperature_entity_id"] == SUPPLY
    history = data["history"]
    assert history["status"] == "ok"
    rows = history["entities"]
    assert rows["climate.living_trv"][-1][1:] == ["heat", {"temperature": 21.0, "current_temperature": 20.5, "hvac_action": "heating"}]
    assert rows["sensor.living_temperature"][-1][1:] == ["20.4"]  # no friendly name
    assert rows["binary_sensor.living_window"][-1][1] == "off"
    assert rows[SUPPLY][-1][1:] == ["45.0"]
    assert "binary_sensor.living_motion" not in rows
    # Degree Dealer's own thermostat of the room, by its number
    assert any(entity_id.startswith("climate.") and "room_1" in entity_id for entity_id in rows)
    assert "living room" not in text.lower() and "living_room" not in text.lower() and "bathroom" not in text.lower()
    start = dt_util.parse_datetime(history["start"])
    assert start is not None and abs(dt_util.utcnow() - timedelta(hours=72) - start) < timedelta(minutes=5)
    [notification] = notifications
    assert notification["id"] == f"degree_dealer_{entry.entry_id}_debug"
    assert notification["title"] == "Degree Dealer debug file"
    assert files[0].name in notification["message"] and "{" not in notification["message"]
    assert "an hour, for anyone who can see this notification" in notification["message"]
    link = re.search(r'<a href="([^"]+)"', notification["message"])
    assert link is not None
    browser = await hass_client_no_auth()
    response = await browser.get(link.group(1).replace("&amp;", "&"))
    assert response.status == HTTPStatus.OK
    assert gzip.decompress(await response.read()) == gzip.decompress(files[0].read_bytes())

    # set off by a user who is not an administrator (an automation's task carries that user's connection): no link,
    # it would be refused
    reader_token = hass.auth.async_validate_access_token(hass_read_only_access_token)
    reset = websocket_api.current_connection.set(SimpleNamespace(refresh_token_id=reader_token.id))  # type: ignore[arg-type]
    try:
        await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True, context=Context())
    finally:
        websocket_api.current_connection.reset(reset)
    # no download link (the GitHub issue link of the notification is always there)
    assert "/api/degree_dealer/debug/" not in notifications[-1]["message"] and "degree_dealer_debug/" in notifications[-1]["message"]
    # pressed by an automation: no session to sign a link with, the file is named only
    await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True, context=Context())
    assert "/api/degree_dealer/debug/" not in notifications[-1]["message"] and "degree_dealer_debug/" in notifications[-1]["message"]
    assert "{" not in notifications[-1]["message"]


async def test_the_file_leaves_out_motion_heater_presence_and_workday_ids(hass: HomeAssistant, entry, folder: Path) -> None:
    """Through the real export: the options of the diagnostics and the rest of the file hold none of these ids."""
    options = {**entry.options}
    rooms = [dict(room) for room in options[CONF_ROOMS]]
    rooms[0][ROOM_HEATER] = "switch.living_heater"
    rooms[0][ROOM_HEATER_METER] = "sensor.living_heater_energy"
    rooms[0][ROOM_PRESENCE] = ["person.someone_special"]
    options[CONF_ROOMS] = rooms
    options[CONF_WORKDAY] = "binary_sensor.workday_holiday"
    hass.config_entries.async_update_entry(entry, options=options)
    set_plant(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    name = await debug_export.async_export_debug(hass, entry.runtime_data)
    text = gzip.decompress((folder / name).read_bytes()).decode("utf-8")
    for leaked in ("living_motion", "living_heater", "heater_energy", "someone_special", "workday_holiday"):
        assert leaked not in text, leaked
    exported = json.loads(text)["diagnostics"]["options"]
    assert exported[CONF_WORKDAY] == "**REDACTED**"  # still shows that a value is set
    assert exported[CONF_ROOMS][0][ROOM_MOTION] == "**REDACTED**"
    assert exported[CONF_ROOMS][0][ROOM_HEATER] == "**REDACTED**"
    assert exported[CONF_ROOMS][0][ROOM_PRESENCE] == "**REDACTED**"


async def test_a_recorder_error_still_gives_the_diagnostics(hass: HomeAssistant, entry, folder: Path, monkeypatch) -> None:
    set_plant(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    def broken(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise RuntimeError("database is locked")

    monkeypatch.setattr(recorder_history, "get_significant_states", broken)
    name = await debug_export.async_export_debug(hass, entry.runtime_data)
    data = json.loads(gzip.decompress((folder / name).read_bytes()))
    assert data["history"] == {"status": "error", "error": "RuntimeError"}
    assert data["diagnostics"]["options"]


async def test_the_files_go_with_the_entry(hass: HomeAssistant, entry, folder: Path) -> None:
    set_plant(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    await debug_export.async_export_debug(hass, entry.runtime_data)
    other = folder / f"{file_prefix('someotherentry')}20270101_000000.json.gz"
    other.write_bytes(b"")
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert [path.name for path in folder.iterdir()] == [other.name]


def test_heat_sources_and_presence_are_not_exported(hass: HomeAssistant) -> None:
    """A heater switched by hand or held for nobody home tells who is at home, as motion and presence do."""
    room = {
        "area_id": "living",
        "climate_entity_ids": ["climate.living_trv"],
        "motion_entity_ids": ["binary_sensor.living_motion"],
        "presence_entity_ids": ["person.someone"],
        ROOM_HEATER: "switch.living_heater",
        ROOM_HEATER_METER: "sensor.living_heater_energy",
    }
    coordinator = SimpleNamespace(
        options={CONF_ROOMS: [room], "presence_entity_id": "group.family", "distance_entity_id": "sensor.distance"},
        entry=SimpleNamespace(entry_id="x"),
    )
    assert history_entity_ids(hass, coordinator) == ["climate.living_trv"]  # type: ignore[arg-type]
    assert ("sensor", "heater") not in debug_export.OWN_ENTITIES


async def test_without_the_recorder_the_file_says_so(hass: HomeAssistant, entry, folder: Path, monkeypatch) -> None:
    set_plant(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)  # the first replay of the history
    monkeypatch.setattr(hass.config, "components", hass.config.components - {"recorder"})
    data = await debug_export.async_debug_data(hass, entry.runtime_data)
    assert data["history"] == {"status": "no_recorder"}


def test_only_the_newest_files_of_the_entry_are_kept(tmp_path: Path) -> None:
    prefix = file_prefix("01ABCDEFGHJ")
    other = file_prefix("02ZZZZZZZZ")
    (tmp_path / f"{other}20270101_000000.json.gz").write_bytes(b"")
    for day in range(1, KEEP_FILES + 3):
        _write(str(tmp_path), f"{prefix}202701{day:02d}_120000.json.gz", prefix, {"day": day})
    own = sorted(path.name for path in tmp_path.iterdir() if path.name.startswith(prefix))
    assert len(own) == KEEP_FILES and own[-1] == f"{prefix}202701{KEEP_FILES + 2:02d}_120000.json.gz"
    assert (tmp_path / f"{other}20270101_000000.json.gz").exists()  # another entry's file stays
    assert json.loads(gzip.decompress((tmp_path / own[-1]).read_bytes())) == {"day": KEEP_FILES + 2}
    # what a failed write left behind goes at the next one
    (tmp_path / f"{prefix}20270201_000000.json.gz.tmp").write_bytes(b"")
    _write(str(tmp_path), f"{prefix}20270202_120000.json.gz", prefix, {})
    assert not list(tmp_path.glob("*.tmp"))


async def test_the_download_is_for_administrators(
    hass: HomeAssistant, entry, folder: Path, hass_client, hass_client_no_auth, hass_access_token, hass_read_only_access_token
) -> None:
    set_plant(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)  # the first replay of the history
    name = await debug_export.async_export_debug(hass, entry.runtime_data)
    admin = await hass_client()
    response = await admin.get(f"/api/degree_dealer/debug/{name}")
    assert response.status == HTTPStatus.OK
    assert json.loads(gzip.decompress(await response.read()))["integration"] == "degree_dealer"
    # a path out of the folder never gets there (Home Assistant's own check, or the name check)
    assert (await admin.get("/api/degree_dealer/debug/..%2Fsecrets.yaml")).status in (HTTPStatus.BAD_REQUEST, HTTPStatus.NOT_FOUND)
    assert (await admin.get("/api/degree_dealer/debug/degree_dealer_x_20270101_000000.json.gz")).status == HTTPStatus.NOT_FOUND
    reader = await hass_client(hass_read_only_access_token)
    assert (await reader.get(f"/api/degree_dealer/debug/{name}")).status == HTTPStatus.UNAUTHORIZED
    # the notification's link: signed with the session of who pressed
    admin_token = hass.auth.async_validate_access_token(hass_access_token)
    reader_token = hass.auth.async_validate_access_token(hass_read_only_access_token)
    browser = await hass_client_no_auth()
    path = f"/api/degree_dealer/debug/{name}"
    assert (await browser.get(async_sign_path(hass, path, LINK_VALID, refresh_token_id=admin_token.id))).status == HTTPStatus.OK
    assert (await browser.get(async_sign_path(hass, path, LINK_VALID, refresh_token_id=reader_token.id))).status == HTTPStatus.UNAUTHORIZED
    # without a session (an automation) Home Assistant signs with its content user, which may not download it
    assert (await browser.get(async_sign_path(hass, path, LINK_VALID))).status == HTTPStatus.UNAUTHORIZED
    assert (await browser.get(path)).status == HTTPStatus.UNAUTHORIZED
