"""Serves the dashboard in the sidebar: its texts, the saved copy, and setting it up, resetting and removing it."""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from homeassistant.components import frontend
from homeassistant.components.lovelace import dashboard as lovelace_dashboard
from homeassistant.components.lovelace.const import LOVELACE_DATA, MODE_STORAGE
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import area_registry as ar, entity_registry as er
from homeassistant.helpers.json import cached_json_fragment, json_fragment
from homeassistant.helpers.storage import Store
from homeassistant.util import slugify

from ..const import (
    CONF_CONTROL_MODE,
    CONF_HEAT_ENERGY,
    CONF_OUTDOOR,
    CONF_RETURN,
    CONF_RETURN_LIMIT,
    CONF_ROOMS,
    CONF_SUPPLY,
    CONF_SUPPLY_REFERENCE,
    CONF_WEATHER,
    DOMAIN,
    ROOM_AREA,
)
from ..controller import room_unique_id
from ..dashboard_repair import async_check_saved_copy, async_clear_saved_copy_issue
from .views import ROOM_ENTITIES, ROOM_SETTINGS, SETTINGS_ENTITIES, build_dashboard

_LOGGER = logging.getLogger(__name__)

TEXTS_DIR = Path(__file__).parent.parent / "texts"
LANGUAGES = ("en", "da", "de", "pl", "uk", "nl", "sv", "nb", "fr", "fi", "es", "it")
ICON = "mdi:radiator"
SENSOR_KEYS = (
    "indoor_temperature",
    "setpoint",
    "heat_demand",
    "supply_advice",
    "return_limit_advice",
    "supply_return_difference",
    "return_excess",
    "heat_loss_coefficient",
    "time_constant",
    "heat_up_rate",
    "night_setback",
    "lowering_saved",
    "cost_without_lowering",
    "mould_risk",
    "problems",
    "suggestions",
    "learning_days",
    "comfort",
    "weekly_plan",
)


def dashboard_language(language: str | None) -> str:
    code = (language or "en").split("-")[0].lower()
    return code if code in LANGUAGES else "en"


def load_texts(language: str) -> dict[str, str]:
    """Dashboard texts of the language, English for anything missing (blocking file I/O)."""
    texts: dict[str, str] = json.loads((TEXTS_DIR / "en.json").read_text(encoding="utf-8"))["dashboard"]
    if language != "en":
        texts = {**texts, **json.loads((TEXTS_DIR / f"{language}.json").read_text(encoding="utf-8"))["dashboard"]}
    return texts


def dashboard_url(title: str) -> str:
    """Frontend url of the dashboard (Lovelace requires a '-' in it)."""
    slug = slugify(title).replace("_", "-") or "degree-dealer"
    return slug if slug.startswith("degree-dealer") else f"degree-dealer-{slug}"


def custom_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    """The user's edited copy of the dashboard."""
    return Store(hass, 1, f"{DOMAIN}.{entry_id}.dashboard_custom")


DEBUG_BUTTON_SWITCH = "input_boolean.dezito_show_debug_button"


# -- serving --------------------------------------------------------------------------------


class DegreeDealerDashboard(lovelace_dashboard.LovelaceConfig):
    """The generated dashboard, editable in the UI (the edited copy is stored separately)."""

    def __init__(
        self,
        hass: HomeAssistant,
        url_path: str,
        config: dict[str, Any],
        generated: dict[str, Any],
        store: Store[dict[str, Any]],
        custom: dict[str, Any] | None,
        entry_id: str,
    ) -> None:
        super().__init__(hass, url_path, config)
        self._entry_id = entry_id
        self._generated = generated
        self._store = store
        self._custom = custom
        self._json: json_fragment | None = None

    @property
    def mode(self) -> str:
        return MODE_STORAGE

    @property
    def customized(self) -> bool:
        return self._custom is not None

    @property
    def _current(self) -> dict[str, Any]:
        return self._custom if self._custom is not None else self._generated

    async def async_get_info(self) -> dict[str, Any]:
        return {"mode": self.mode, "views": len(self._current.get("views", []))}

    async def async_load(self, force: bool) -> dict[str, Any]:
        return self._current

    async def async_json(self, force: bool) -> json_fragment:
        if self._json is None:
            self._json = cached_json_fragment(self._current)
        return self._json

    async def async_save(self, config: dict[str, Any]) -> None:
        self._custom = config
        self._json = None
        await self._store.async_save({"config": config})
        async_check_saved_copy(self.hass, self._entry_id, config)
        self._config_updated()

    async def async_delete(self) -> None:
        """Back to the generated dashboard."""
        self._custom = None
        self._json = None
        await self._store.async_remove()
        async_clear_saved_copy_issue(self.hass, self._entry_id)
        self._config_updated()


async def async_setup_dashboard(hass: HomeAssistant, entry: ConfigEntry, options: dict[str, Any]) -> None:
    """Build the dashboard and add it to the sidebar until the entry unloads."""
    lovelace = hass.data.get(LOVELACE_DATA)
    if lovelace is None:
        _LOGGER.warning("Lovelace is not loaded, the Degree Dealer dashboard is not available")
        return
    url_path = dashboard_url(entry.title)
    existing = lovelace.dashboards.get(url_path)
    if existing is not None and not isinstance(existing, DegreeDealerDashboard):
        _LOGGER.warning("A dashboard already uses /%s, the Degree Dealer dashboard is not added", url_path)
        return

    registry = er.async_get(hass)
    sensors = {key: registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_{key}") for key in SENSOR_KEYS}
    if not options.get(CONF_HEAT_ENERGY):
        # without a heat meter there is never a cost to show
        sensors["lowering_saved"] = sensors["cost_without_lowering"] = None
    sensors["learn_from_history"] = registry.async_get_entity_id("button", DOMAIN, f"{entry.entry_id}_learn_from_history")
    sensors["explore_setback"] = registry.async_get_entity_id("switch", DOMAIN, f"{entry.entry_id}_explore_setback")
    for platform, key in SETTINGS_ENTITIES:
        sensors[key] = registry.async_get_entity_id(platform, DOMAIN, f"{entry.entry_id}_{key}")
    plant = {
        "supply": options.get(CONF_SUPPLY),
        "return": options.get(CONF_RETURN),
        "outdoor": options.get(CONF_OUTDOOR),
        "reference": options.get(CONF_SUPPLY_REFERENCE),
        "return_limit": options.get(CONF_RETURN_LIMIT),
        "weather": options.get(CONF_WEATHER),
    }
    areas = ar.async_get(hass)
    rooms = []
    for room in options.get(CONF_ROOMS, []):
        area = areas.async_get_area(room[ROOM_AREA])
        own, settings = (
            [
                entity_id
                for platform, key in items
                if (entity_id := registry.async_get_entity_id(platform, DOMAIN, room_unique_id(entry.entry_id, room[ROOM_AREA], key)))
            ]
            for items in (ROOM_ENTITIES, ROOM_SETTINGS)
        )
        heater = registry.async_get_entity_id("sensor", DOMAIN, room_unique_id(entry.entry_id, room[ROOM_AREA], "heater"))
        rooms.append({**room, "heater": heater, "name": area.name if area else room[ROOM_AREA], "control": own, "settings": settings})
    texts = await hass.async_add_executor_job(load_texts, dashboard_language(hass.config.language))
    debug = hass.states.get(DEBUG_BUTTON_SWITCH) is not None
    generated = build_dashboard(texts, sensors, plant, rooms, hass.config.currency, options[CONF_CONTROL_MODE], debug, hass.config.units.temperature_unit)

    store = custom_store(hass, entry.entry_id)
    stored = await store.async_load()
    dashboard = DegreeDealerDashboard(
        hass,
        url_path,
        {"mode": MODE_STORAGE, "title": entry.title, "icon": ICON, "show_in_sidebar": True, "require_admin": False},
        generated,
        store,
        stored["config"] if stored else None,
        entry.entry_id,
    )
    # a copy saved before the dashboard had its own cards keeps the old ones: the repair says how to reset it
    async_check_saved_copy(hass, entry.entry_id, stored["config"] if stored else None)
    lovelace.dashboards[url_path] = dashboard
    frontend.async_register_built_in_panel(
        hass,
        "lovelace",
        frontend_url_path=url_path,
        sidebar_title=entry.title,
        sidebar_icon=ICON,
        require_admin=False,
        config={"mode": MODE_STORAGE},
        update=existing is not None,
    )
    _LOGGER.info("Dashboard available at /%s%s", url_path, " (edited in the UI)" if dashboard.customized else "")

    @callback
    def _remove() -> None:
        if lovelace.dashboards.get(url_path) is dashboard:
            lovelace.dashboards.pop(url_path)
            frontend.async_remove_panel(hass, url_path)

    entry.async_on_unload(_remove)


async def async_reset_dashboard(hass: HomeAssistant, title: str) -> None:
    """Drop the edits made in the UI: the generated dashboard is shown again, and the repair goes with the saved copy
    (DegreeDealerDashboard.async_delete). Without the dashboard (another one holds its URL) the copy stays."""
    lovelace = hass.data.get(LOVELACE_DATA)
    dashboard = lovelace.dashboards.get(dashboard_url(title)) if lovelace else None
    if isinstance(dashboard, DegreeDealerDashboard):
        await dashboard.async_delete()


async def async_remove_dashboard(hass: HomeAssistant, entry_id: str) -> None:
    """Delete the user's edited copy together with the entry."""
    async_clear_saved_copy_issue(hass, entry_id)
    await custom_store(hass, entry_id).async_remove()
