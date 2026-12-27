"""Generated sidebar dashboard: an overview plus one section per configured room.

It uses Degree Dealer's own cards (frontend/degree-dealer-cards.js, served by cards.py):
headings, markdown, status rows and charts in the style of the sister projects.

The dashboard is built from the entry's options (rooms, plant sensors) and the texts in
texts/<language>.json (Home Assistant's language, English as fallback). It is served as a
Lovelace dashboard that can be edited in the UI: once the user saves it, the saved copy is
shown instead of the generated one until it is deleted in the raw configuration editor.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
import re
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

from .const import (
    CONF_CONTROL_MODE,
    CONF_OUTDOOR,
    CONF_RETURN,
    CONF_RETURN_LIMIT,
    CONF_ROOMS,
    CONF_SUPPLY,
    CONF_SUPPLY_REFERENCE,
    CONF_WEATHER,
    CONTROL_RETURN,
    CONTROL_SUPPLY,
    DOMAIN,
    MESSAGE_KEYS,
    ROOM_AREA,
    ROOM_CLIMATES,
    ROOM_CONTROL,
    ROOM_EXCLUDE,
    ROOM_HUMIDITY,
    ROOM_MOTION,
    ROOM_OPENINGS,
    ROOM_TEMPERATURES,
    ROOM_VALVES,
)
from .controller import room_unique_id
from .dashboard_repair import async_check_saved_copy, async_clear_saved_copy_issue
from .learning import OFFSET_MIN_SAMPLES

_LOGGER = logging.getLogger(__name__)

TEXTS_DIR = Path(__file__).parent / "texts"
LANGUAGES = ("en", "da", "de", "pl", "uk", "nl", "sv", "nb", "fr", "fi", "es", "it")
ICON = "mdi:radiator"
SENSOR_KEYS = (
    "indoor_temperature",
    "heat_demand",
    "supply_advice",
    "return_limit_advice",
    "supply_return_difference",
    "return_excess",
    "heat_loss_coefficient",
    "time_constant",
    "heat_up_rate",
    "night_setback",
    "mould_risk",
    "problems",
    "learning_days",
    "weekly_plan",
)
_TEXT = re.compile(r"\[\[(\w+)\]\]")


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


# -- building -----------------------------------------------------------------------------


def _fill(template: str, texts: dict[str, str], **values: str) -> str:
    """[[key]] -> dashboard text, <<name>> -> value (entity ids, area ids, currency)."""
    for name, value in values.items():
        template = template.replace(f"<<{name}>>", value)
    return _TEXT.sub(lambda match: texts.get(match.group(1), match.group(1)), template)


CARD = "custom:degree-dealer-"
DEBUG_BUTTON_SWITCH = "input_boolean.dezito_show_debug_button"
DEBUG_VIEW = {"title": "Effekter", "path": "effekter", "icon": "mdi:creation", "strategy": {"type": f"{CARD}effects"}}
COLORS = {
    "outdoor": "#38bdf8",
    "indoor": "#f5a524",
    "supply": "#ef4444",
    "return": "#2a78d6",
    "advice": "#8b5cf6",
    "controlled": "#a78bfa",
    "demand": "#22c55e",
    "night": "#6366f1",
    "setpoint": "#9ca3af",
    "measured": "#14b8a6",
    "predicted": "#f5a524",
    "humidity": "#a855f7",
}
# the night windows of the last nights (attribute nights) and tonight's, as a block from 0 to 100 %
NIGHTS_JS = """\
const a = entity.attributes || {}, out = [];
const add = (s, e) => { const x = new Date(s).getTime(), y = new Date(e).getTime(); if (isFinite(x) && isFinite(y) && y > x) out.push([x, 100], [y, 0]); };
(a.nights || []).forEach((n) => add(n.start, n.end));
add(a.window_start, a.window_end);
return out.sort((p, q) => p[0] - q[0]);"""
# an entity attribute's history (the series' history is the state only): Home Assistant's compressed history
# format, attributes under "a", the time under "lu" (or "lc" when the state changed with it), and the value now.
# The chart regenerates on every state change of its entities: the history is fetched at most every 5 minutes per
# entity (shared by the thermostat's two series)
ATTRIBUTE_JS = """\
const cache = (window.__degreeDealerHistory = window.__degreeDealerHistory || new Map()), id = entity.entity_id, hit = cache.get(id);
if (!hit || Date.now() - hit.at > 300000 || hit.start > start.getTime()) cache.set(id, { at: Date.now(), start: start.getTime(), r: hass.callWS({ type: 'history/history_during_period', start_time: start.toISOString(), end_time: end.toISOString(), entity_ids: [id], minimal_response: false, no_attributes: false, significant_changes_only: false }).catch((e) => { cache.delete(id); throw e; }) });
const r = await cache.get(id).r;
const out = ((r && r[entity.entity_id]) || []).map((p) => [(p.lu !== undefined ? p.lu : p.lc) * 1000, Number((p.a || {}).KEY)]).filter((x) => isFinite(x[0]) && isFinite(x[1]));
const now = Number((entity.attributes || {}).KEY);
if (isFinite(now)) out.push([Date.now(), now]);
return out;"""
# a curve attribute [[ISO time, °C], ...] (the night plan's predicted room temperature), in °F when F is true
CURVE_JS = """\
const F = FAHRENHEIT;
return (((entity.attributes || {}).KEY) || []).map((p) => [new Date(p[0]).getTime(), F ? Number(p[1]) * 1.8 + 32 : Number(p[1])]).filter((x) => isFinite(x[0]) && isFinite(x[1]));"""
# the return by month (attribute months, °C): KEY of each month in the middle of it, or the penalty temperature across them
MONTHS_JS = """\
const F = FAHRENHEIT, a = entity.attributes || {}, ms = a.months || [], c = (v) => (v === null || v === undefined ? null : F ? Number(v) * 1.8 + 32 : Number(v));
const at = (m) => new Date(m.month + '-15T12:00:00').getTime();
if ('KEY' === 'penalty_temperature') return ms.length && a.penalty_temperature !== null && a.penalty_temperature !== undefined ? [[at(ms[0]), c(a.penalty_temperature)], [at(ms[ms.length - 1]), c(a.penalty_temperature)]] : [];
return ms.map((m) => [at(m), c(m.KEY)]).filter((x) => x[1] !== null && isFinite(x[1]));"""
ENERGY_JS = """\
return ((entity.attributes || {}).energy_days || []).filter((d) => d.KEY !== null && d.KEY !== undefined).map((d) => [new Date(d.date + 'T12:00:00').getTime(), d.KEY]);"""


def _heading(text: str, icon: str, style: str = "title") -> dict[str, Any]:
    return {"type": f"{CARD}heading-card", "heading": text, "icon": icon, "heading_style": style}


def _read_more(texts: dict[str, str], key: str) -> dict[str, Any]:
    return _markdown(f"<details><summary>{texts['read_more']}</summary>\n\n{texts[key]}\n\n</details>")


def _status(entity_ids: list[str | None], own: bool = False, insights: bool = False) -> list[dict[str, Any]]:
    """A status card with a row per entity (none without entities); own: Degree Dealer's, named without the device;
    insights: the card's tiles for tonight's setback and the advice (only the status section's card)."""
    rows = [{"entity": entity_id, **({"name": {"type": "entity"}} if own else {})} for entity_id in entity_ids if entity_id]
    return [{"type": f"{CARD}status-card", "entities": rows, "insights": insights}] if rows else []


def _markdown(content: str) -> dict[str, Any]:
    return {"type": f"{CARD}markdown-card", "content": content, "grid_options": {"columns": "full"}}


def _series(entity_id: str, axis: str, color: str, name: str, unit: str, **extra: Any) -> dict[str, Any]:
    """A series of the entity's recorded history (unless it has its own data_generator)."""
    series = {"entity": entity_id, "name": name, "unit": f" {unit}" if unit else "", "yaxis_id": axis, "color": color, "float_precision": 1}
    if "data_generator" not in extra:
        series["history"] = True
    return {**series, **extra}


def _chart(graph_span: str, series: list[dict[str, Any]], yaxis: list[dict[str, Any]], height: int = 280, title: str | None = None, **extra: Any) -> dict[str, Any]:
    return {
        "type": f"{CARD}chart-card",
        "header": {"show": title is not None, "title": title or "", "show_states": False},
        "graph_span": graph_span,
        "now": {"show": False},
        "yaxis": yaxis,
        "all_series_config": {"stroke_width": 2, "show": {"legend_value": False, "in_header": False}},
        "apex_config": {"chart": {"height": f"{height}px"}, "dataLabels": {"enabled": False}},
        "series": series,
        "grid_options": {"columns": "full"},
        **extra,
    }


TEMPERATURE_AXIS = {"id": "temperature", "decimals": 0}
PERCENT_AXIS = {"id": "percent", "min": 0, "max": 100, "decimals": 0, "opposite": True}


def _house_chart(
    texts: dict[str, str], sensors: dict[str, str | None], plant: dict[str, str | None], advice: str | None, controlled: str | None, control_mode: str, unit: str
) -> dict[str, Any] | None:
    """The last 4 days: outdoor, indoor, supply, return, the advice and what it controls, the heat demand and the nights."""
    series = []
    if sensors.get("night_setback"):
        series.append(_night_series(texts, sensors["night_setback"]))
    if plant.get("outdoor"):
        series.append(_series(plant["outdoor"], "temperature", COLORS["outdoor"], texts["chart_outdoor"], unit))
    elif plant.get("weather"):
        # without an outdoor sensor the weather entity's temperature is the outdoor temperature (as Degree Dealer reads it)
        series.append(_series(plant["weather"], "temperature", COLORS["outdoor"], texts["chart_outdoor"], unit, data_generator=ATTRIBUTE_JS.replace("KEY", "temperature")))
    for key, entity_id in (("indoor", sensors.get("indoor_temperature")), ("supply", plant.get("supply")), ("return", plant.get("return"))):
        if entity_id:
            series.append(_series(entity_id, "temperature", COLORS[key], texts[f"chart_{key}"], unit))
    if advice:
        series.append(_series(advice, "temperature", COLORS["advice"], texts["advice"], unit, curve="stepline", stroke_dash=4))
    if controlled:
        series.append(_series(controlled, "temperature", COLORS["controlled"], texts[f"chart_controlled_{control_mode}"], unit, curve="stepline"))
    if sensors.get("heat_demand"):
        series.append(_series(sensors["heat_demand"], "percent", COLORS["demand"], texts["chart_demand"], "%", type="area", opacity=0.15, stroke_width=1, float_precision=0))
    if not any(item["yaxis_id"] == "temperature" for item in series):
        return None
    return _chart("4d", series, [TEMPERATURE_AXIS, PERCENT_AXIS], height=320)


def _night_series(texts: dict[str, str], setback: str) -> dict[str, Any]:
    """The night windows as blocks on the percent axis."""
    return _series(setback, "percent", COLORS["night"], texts["chart_night"], "", type="area", curve="stepline", opacity=0.12, stroke_width=0, float_precision=0, data_generator=NIGHTS_JS)


def _night_chart(texts: dict[str, str], sensors: dict[str, str | None], unit: str) -> dict[str, Any] | None:
    """Last night and tonight: the indoor temperature measured and the plan's predicted room temperature."""
    setback, indoor = sensors.get("night_setback"), sensors.get("indoor_temperature")
    if not setback or not indoor:
        return None
    fahrenheit = "true" if unit == "°F" else "false"

    def curve(key: str) -> str:
        return CURVE_JS.replace("KEY", key).replace("FAHRENHEIT", fahrenheit)

    series = [
        _night_series(texts, setback),
        _series(indoor, "temperature", COLORS["indoor"], texts["chart_indoor"], unit),
        _series(setback, "temperature", COLORS["setpoint"], texts["chart_last_night_curve"], unit, stroke_dash=4, data_generator=curve("last_night_curve")),
        _series(setback, "temperature", COLORS["advice"], texts["chart_plan_curve"], unit, stroke_dash=4, data_generator=curve("plan_curve")),
    ]
    # from yesterday morning to tomorrow morning: last night measured and predicted, tonight's prediction
    return _chart("48h", series, [TEMPERATURE_AXIS, {**PERCENT_AXIS, "show": False}], height=240, title=texts["chart_night_curve"], span={"end": "day", "offset": "+8h"})


def _year_return_chart(texts: dict[str, str], return_excess: str, unit: str) -> dict[str, Any]:
    """The return by month from the measured days, year to date, against the tariff's penalty temperature."""
    fahrenheit = "true" if unit == "°F" else "false"

    def months(key: str) -> str:
        return MONTHS_JS.replace("KEY", key).replace("FAHRENHEIT", fahrenheit)

    series = [
        _series(return_excess, "temperature", COLORS["return"], texts["chart_year_return"], unit, data_generator=months("year_return")),
        _series(return_excess, "temperature", COLORS["measured"], texts["chart_month_return"], unit, type="column", opacity=0.5, data_generator=months("return")),
        _series(return_excess, "temperature", COLORS["supply"], texts["penalty_temperature"], unit, stroke_dash=4, data_generator=months("penalty_temperature")),
    ]
    # the last 24 months, starting at the first month with data
    return _chart("730d", series, [TEMPERATURE_AXIS], height=240, title=texts["chart_return_months"], span={"end": "month", "trim_to": True})


def _energy_chart(texts: dict[str, str], heat_loss: str) -> dict[str, Any]:
    """The heat of the last 30 days the heat loss fit uses: measured (columns) and the model's prediction (line)."""
    series = [
        _series(heat_loss, "energy", COLORS["measured"], texts["energy_measured"], "kWh", type="column", data_generator=ENERGY_JS.replace("KEY", "measured")),
        _series(heat_loss, "energy", COLORS["predicted"], texts["energy_predicted"], "kWh", type="line", data_generator=ENERGY_JS.replace("KEY", "predicted")),
    ]
    # the 30 heating days end today in winter and further back outside the heating season: the year, from the first day
    return _chart("365d", series, [{"id": "energy", "min": 0, "decimals": 0}], height=240, title=texts["chart_energy"], span={"end": "day", "trim_to": True})


def _room_chart(texts: dict[str, str], room: dict[str, Any], unit: str) -> dict[str, Any] | None:
    """The room's last 3 days: its temperature (the sensors, else the thermostats), the setpoints and the valves."""
    climates, sensors, valves = room.get(ROOM_CLIMATES, []), room.get(ROOM_TEMPERATURES, []), room.get(ROOM_VALVES, [])
    humidity = room.get(ROOM_HUMIDITY, [])

    def number(items: list[str], index: int) -> str:
        return f" {index}" if len(items) > 1 else ""

    series = []
    for index, entity_id in enumerate(sensors, 1):
        series.append(_series(entity_id, "temperature", COLORS["indoor"], f"{texts['room_temperature']}{number(sensors, index)}", unit))
    for index, entity_id in enumerate(climates, 1):
        if not sensors:
            series.append(_series(entity_id, "temperature", COLORS["indoor"], f"{texts['room_temperature']}{number(climates, index)}", unit, data_generator=ATTRIBUTE_JS.replace("KEY", "current_temperature")))
        series.append(
            _series(entity_id, "temperature", COLORS["setpoint"], f"{texts['room_setpoint']}{number(climates, index)}", unit, curve="stepline", stroke_dash=4, data_generator=ATTRIBUTE_JS.replace("KEY", "temperature"))
        )
    for index, entity_id in enumerate(valves, 1):
        series.append(_series(entity_id, "percent", COLORS["demand"], f"{texts['room_demand']}{number(valves, index)}", "%", type="area", opacity=0.15, stroke_width=1, float_precision=0))
    for index, entity_id in enumerate(humidity, 1):
        series.append(_series(entity_id, "percent", COLORS["humidity"], f"{texts['room_humidity']}{number(humidity, index)}", "%", float_precision=0))
    if not series:
        return None
    return _chart("72h", series, [TEMPERATURE_AXIS, PERCENT_AXIS] if valves or humidity else [TEMPERATURE_AXIS], height=220, title=texts["chart_room"])


REASONS = (
    "rooms_starved",
    "valves_mostly_closed",
    "valves_partly_closed",
    "in_band",
    "return_starved",
    "starved_not_limited",
    "above_target",
    "at_target",
    "at_limit",
)
# the setback's unit (f): dk shows a difference in K or °F, dc a temperature in °C or °F; - for none
UNITS = """{% set f = is_state_attr(e, 'unit_of_measurement', '°F') %}{% macro dk(v, f, s='') %}{% if v is not defined or v is none %}-{% elif f %}{{ (v | float * 1.8) | round(1) }} °F{{ s }}{% else %}{{ v }} K{{ s }}{% endif %}{% endmacro %}{% macro dc(v, f) %}{% if v is not defined or v is none %}-{% elif f %}{{ (v | float * 1.8 + 32) | round(1) }} °F{% else %}{{ v }} °C{% endif %}{% endmacro %}"""

ADVICE = (
    """\
{% set e = '<<advice>>' %}{% set f = is_state_attr(e, 'unit_of_measurement', '°F') %}{% set cur = state_attr(e, 'current') %}
{% set action = state_attr(e, 'action') %}
{% if action is none %}[[no_advice]]{% else %}
**[[advice]]:** {% if action == 'raise' %}[[action_raise_<<mode>>]]{% elif action == 'lower' %}[[action_lower_<<mode>>]]{% else %}[[action_hold_<<mode>>]]{% endif %} ({% if f and cur is not none %}{{ (cur | float * 1.8 + 32) | round(1) }} °F{% else %}{{ cur }} °C{% endif %} → {{ states(e) }} {{ state_attr(e, 'unit_of_measurement') or '°C' }})

{% set reason = state_attr(e, 'reason') %}"""
    + "".join(f"{{% {'if' if i == 0 else 'elif'} reason == '{reason}' %}}[[reason_{reason}]]" for i, reason in enumerate(REASONS))
    + """{% endif %}

[[key_room]]: {{ state_attr(e, 'key_room') }} ({{ state_attr(e, 'key_demand') }} %){% endif %}"""
)

SETBACK = (
    """{% set e = '<<setback>>' %}"""
    + UNITS
    + """{% set mode = state_attr(e, 'mode') %}{% set pm = state_attr(e, 'preview_mode') %}{% set m = state_attr(e, 'missing') or [] %}
{% if states(e) in ['unknown', 'unavailable'] %}{% if not m and states(e) == 'unknown' and state_attr(e, 'window_start') is not none %}**[[setback_no_plan]]**{% endif %}
{% elif mode == 'test' or pm == 'test' %}**[[setback_test]]: {{ states(e) }} {{ state_attr(e, 'unit_of_measurement') or 'K' }}**
{% elif states(e) | float(0) > 0 %}**[[setback_worth_it]]: {{ states(e) }} {{ state_attr(e, 'unit_of_measurement') or 'K' }}**
{% elif mode == 'plan' or pm == 'plan' %}**[[setback_none]]**
{% else %}**[[setback_not_worth_it]]**
{% endif %}
{% if m %}**[[setback_learning]]**
{% if 'heat_loss_coefficient' in m %}
- [[missing_ua]]{% endif %}{% if 'time_constant' in m %}
- [[missing_tau]]{% endif %}{% if 'comfort_temperature' in m %}
- [[missing_comfort]]{% endif %}{% if 'outdoor_temperature' in m %}
- [[missing_outdoor]]{% endif %}{% if 'return_tariff' in m %}
- [[missing_tariff]]{% endif %}
{% endif %}

| | |
|---|---|
| [[setback_mode]] | {% if mode == 'test' %}[[mode_test]]{% elif mode == 'plan' %}[[mode_plan]]{% elif mode == 'advice' %}[[mode_advice]]{% elif mode == 'preview' %}[[mode_preview]]{% if pm == 'test' %} ([[mode_test]]){% endif %}{% else %}-{% endif %} |
| [[setback_window]] | {% if state_attr(e, 'window_start') and state_attr(e, 'window_end') %}{{ as_timestamp(state_attr(e, 'window_start')) | timestamp_custom('%H:%M') }} - {{ as_timestamp(state_attr(e, 'window_end')) | timestamp_custom('%H:%M') }}{% else %}-{% endif %} |
| [[comfort]] | {{ dc(state_attr(e, 'comfort_temperature'), f) }} |
| [[outdoor]] | {{ dc(state_attr(e, 'outdoor_temperature'), f) }}{% if state_attr(e, 'outdoor_source') == 'forecast' %} ([[outdoor_forecast]]){% elif state_attr(e, 'outdoor_source') == 'current' %} ([[outdoor_now]]){% endif %} |
| [[recovery_start]] | {{ as_timestamp(state_attr(e, 'recovery_start')) | timestamp_custom('%H:%M') if state_attr(e, 'recovery_start') else '-' }} |
| [[model_best]] | {{ dk(state_attr(e, 'model_best'), f) }} |
| [[explore]] | {% if state_attr(e, 'exploring') %}[[explore_on]]{% else %}[[explore_off]]{% endif %} |
| [[test_nights]] | {% for depth, count in (state_attr(e, 'test_nights') or {}).items() %}{{ dk(depth, f) }}: {{ count }}/{{ state_attr(e, 'test_nights_wanted') }}{% if not loop.last %}, {% endif %}{% endfor %} |
| [[return_rise]] | {{ dk(state_attr(e, 'return_rise'), f) }} ({% if state_attr(e, 'return_rise_learnt') %}[[learnt]]{% else %}[[configured]]{% endif %}) |
| [[cooling_model]] | {% if state_attr(e, 'cooling_model') == 'two_stage' %}[[cooling_two_stage]]{% else %}[[cooling_single]]{% if state_attr(e, 'two_stage_learnt') %} ([[two_stage_shadow]]){% endif %}{% endif %} |
{% set low = state_attr(e, 'min_room_temperature') %}{% if low is not none %}| [[min_room]] | {{ dc(low, f) }}{% if state_attr(e, 'mould_no_outdoor') %} ([[mould_no_outdoor]]){% elif state_attr(e, 'mould_raised') %} ([[mould_min_set_by]] {{ state_attr(e, 'mould_room') }}: {{ dc(state_attr(e, 'mould_min_temperature'), f) }}){% endif %} |
{% endif %}{% set n = state_attr(e, 'last_night') %}{% if n %}| [[last_night]] | {{ n.date }}: {{ dk(n.depth, f) }}, [[lowest_temperature]] {{ dc(n.lowest, f) }}, {% if n.comfort_reached is none %}[[comfort_unknown]]{% elif n.comfort_reached %}[[comfort_ok]]{% else %}[[comfort_missed]]{% endif %}{% if n.return_rise is not none %}, [[return_rise]] {{ dk(n.return_rise, f) }}{% endif %}{% if not n.valid %} ([[night_invalid]]){% endif %} |
{% endif %}{% set c = state_attr(e, 'model_check') or {} %}{% if c.drop or c.saving_kwh or c.recovery_hours or c.outdoor %}{% set s = c.drop %}{% if s %}| [[check_drop]] | [[predicted]] {{ dk(s.predicted, f) }}, [[measured]] {{ dk(s.measured, f) }}, ± {{ dk(s.mean_abs_error, f) }} ({{ s.nights }} [[nights]]) |
{% endif %}{% set s = c.saving_kwh %}{% if s %}| [[check_saving]] | [[predicted]] {{ s.predicted }} kWh, [[measured]] {{ s.measured }} kWh, ± {{ s.mean_abs_error }} kWh ({{ s.nights }} [[nights]]) |
{% endif %}{% set s = c.recovery_hours %}{% if s %}| [[check_recovery]] | [[predicted]] {{ s.predicted }} h, [[measured]] {{ s.measured }} h, ± {{ s.mean_abs_error }} h ({{ s.nights }} [[nights]]{% if s.unfinished %}, {{ s.unfinished }} [[check_unfinished]]{% endif %}) |
{% endif %}{% set s = c.outdoor %}{% if s %}| [[check_outdoor]] | [[predicted]] {{ dc(s.predicted, f) }}, [[measured]] {{ dc(s.measured, f) }}, ± {{ dk(s.mean_abs_error, f) }} ({{ s.nights }} [[nights]]) |
{% endif %}{% set s = c.two_stage %}{% if s %}| [[check_two_stage]] | ± {{ dk(s.drop_error, f) }}, ± {{ dk(s.kelvin_hours_error, f, '·h') }}; [[cooling_single]] ± {{ dk(s.single_drop_error, f) }}, ± {{ dk(s.single_kelvin_hours_error, f, '·h') }} ({{ s.distinct_nights }}/{{ s.nights }} [[nights]]) |
{% endif %}{% else %}| [[model_check]] | [[check_none]] |
{% endif %}{% if state_attr(e, 'worth_it') %}| [[lowest_temperature]] | {{ dc(state_attr(e, 'best_lowest_temperature'), f) }} |
| [[net]] | {{ state_attr(e, 'best_net') }} <<currency>> |
{% endif %}
{% set options = state_attr(e, 'options') or [] %}{% if options %}
| [[depth]] | [[saving]] | [[penalty]] | [[net]] |
|---|---|---|---|
{% for o in options %}| {{ dk(o.depth, f) }} | {{ o.saving_kwh }} kWh / {{ o.saving_cost }} <<currency>> | {{ o.penalty_cost }} <<currency>> | {{ o.net }} <<currency>> |
{% endfor %}{% endif %}"""
)

MODEL = """\
{% set e = '<<heat_loss>>' %}{% set source = state_attr(e, 'source') %}
{% set h = '<<learning>>' %}{% set status = state_attr(h, 'history_status') %}
{% set t = '<<tau>>' %}{% set u = '<<heat_up>>' %}
| | |
|---|---|
| [[source]] | {% if source == 'manual' %}[[source_manual]]{% elif source == 'learnt' %}[[source_learnt]]{% elif source == 'learnt_sun' %}[[source_learnt_sun]]{% else %}[[not_learnt]]{% endif %} |
| [[days_used]] | {{ state_attr(e, 'days_used') }} |
| [[days_rejected]] | {{ state_attr(e, 'days_rejected') or 0 }} |
| [[base_load]] | {{ state_attr(e, 'base_load_kwh_per_day') if state_attr(e, 'base_load_kwh_per_day') is not none else '-' }} kWh |
| [[r2]] | {{ state_attr(e, 'r2') if state_attr(e, 'r2') is not none else '-' }} |
| [[kwh_per_degree_day]] | {{ state_attr(e, 'kwh_per_degree_day') if state_attr(e, 'kwh_per_degree_day') is not none else '-' }} kWh |
{% set c = state_attr(e, 'energy_check') %}| [[check_energy]] | {% if c %}[[predicted]] {{ c.predicted }} kWh, [[measured]] {{ c.measured }} kWh, ± {{ c.median_abs_error }} kWh ({{ c.days }} [[days]]){% else %}-{% endif %} |
{% set s = state_attr(e, 'sun') %}| [[sun_fit]] | {% if s %}{{ s.learnt_value }} W/K, {% if s.sun_kind == 'power' %}{{ s.sun_gain }} kWh [[sun_per_kwh_pv]]{% else %}{{ s.sun_gain }} m²{% endif %}, {{ s.days_used }} [[days]] ({% if s.in_use %}[[sun_in_use]]{% else %}[[sun_shadow]]{% endif %}){% else %}-{% endif %} |
{% set k = c.sun if c else none %}| [[check_sun]] | {% if k %}± {{ k.median_abs_error }} kWh; [[sun_without]] ± {{ k.plain_median_abs_error }} kWh ({{ k.days }} [[days]]){% else %}-{% endif %} |
| [[fast_drop]] | {{ state_attr(t, 'fast_drop') if state_attr(t, 'fast_drop') is not none else '-' }} K / {{ state_attr(t, 'fast_time_constant') if state_attr(t, 'fast_time_constant') is not none else '-' }} h |
| [[slow_time_constant]] | {{ state_attr(t, 'slow_time_constant') if state_attr(t, 'slow_time_constant') is not none else '-' }} h |
| [[dead_time]] | {{ state_attr(u, 'dead_time') if state_attr(u, 'dead_time') is not none else '-' }} h |
| [[heat_up_learnt]] | {% if state_attr(u, 'learnt_rate') is not none %}{{ state_attr(u, 'learnt_rate') }} K/h{% if state_attr(u, 'learnt_outdoor') is not none %} ([[at_outdoor]] {{ state_attr(u, 'learnt_outdoor') }} °C){% endif %}{% else %}-{% endif %} |
| [[heat_up_slope]] | {% set src = state_attr(u, 'slope_source') %}{% if src %}{{ state_attr(u, 'slope') }} K/h/K ({% if src == 'nights' %}[[slope_nights]]{% else %}[[slope_time_constant]]{% endif %}{% set lim = state_attr(u, 'limit') %}{% if lim == 'slope' %}; [[limit_slope]]{% elif lim == 'measured' %}; [[limit_measured]]{% elif lim == 'faster' %}; [[limit_faster]]{% elif lim == 'forecast' %}; [[limit_forecast]]{% elif lim == 'range' %}; [[limit_range]]{% endif %}){% else %}-{% endif %} |
| [[history]] | {% if status == 'running' %}[[history_running]]{% elif status == 'done' %}[[history_done]]{% elif status == 'failed' %}[[history_failed]]{% elif status == 'no_recorder' %}[[history_no_recorder]]{% else %}-{% endif %} |
{% if status == 'done' %}| [[history_first_day]] | {{ state_attr(h, 'history_first_day') or '-' }} |
| [[history_statistics_days]] | {{ state_attr(h, 'history_statistics_days') }} |
| [[history_state_days]] | {{ state_attr(h, 'history_state_days') }} |
{% endif %}{% set months = state_attr(e, 'degree_months') or [] %}{% if months %}
**[[degree_months]]**

| [[degree_month]] | [[days_used]] | kWh | [[degree_days]] | [[kwh_per_degree_day]] | [[degree_change]] |
|---|---|---|---|---|---|
{% for m in months %}| {{ m.month }} | {{ m.days }} | {{ m.kwh }} | {{ m.degree_days }} | {% if m.per_degree_day is not none %}{{ m.per_degree_day }} kWh{% else %}-{% endif %} | {% if m.change is not none %}{{ '%+d' | format(m.change) }} %{% else %}-{% endif %} |
{% endfor %}{% endif %}"""

HEALTH = (
    """{% set e = '<<problems>>' %}{% set f = is_state_attr('<<indoor>>', 'unit_of_measurement', '°F') %}"""
    + UNITS.partition("%}")[2]
    + """
{% set items = state_attr(e, 'problems') %}{% if items %}
{% for p in items %}- **{{ p.room }}**{% if p.entity_id %} ({{ p.entity_id }}){% endif %}: {% if p.kind == 'cold_radiator' %}[[problem_cold_radiator]]{% elif p.kind == 'leaking_valve' %}[[problem_leaking_valve]]{% elif p.kind == 'no_progress' %}[[problem_no_progress]]{% elif p.kind == 'slower' %}[[problem_slower]]{% elif p.kind == 'offline' %}[[problem_offline]]{% elif p.kind == 'silent' %}[[problem_silent]]{% elif p.kind == 'battery' %}[[problem_battery]]{% endif %}{% if p.percent is not none %} ({{ p.percent }} %){% endif %}

{% endfor %}{% elif items is not none %}[[health_ok]]{% endif %}
{% set un = state_attr(e, 'unchecked') or [] %}{% if un %}
[[health_unchecked]] {{ un | join(', ') }}
{% endif %}
{% set hints = state_attr(e, 'suggestions') or [] %}{% if hints %}
**[[suggestion_title]]**

{% for s in hints %}- **{{ s.room }}**: {% if s.weekend %}[[suggestion_weekend]]{% else %}[[suggestion_weekdays]]{% endif %} {{ s.time }}, {{ dc(s.temperature, f) }} ({{ s.count }} [[suggestion_count]])

{% endfor %}{% endif %}"""
)

ROOM = """\
{% set r = (state_attr('<<indoor>>', 'rooms') or []) | selectattr('area_id', 'eq', '<<area>>') | list | first %}
{% if r %}
| | |
|---|---|
| [[room_temperature]] | {{ r.temperature if r.temperature is not none else '-' }} °C |
| [[room_setpoint]] | {{ r.setpoint if r.setpoint is not none else '-' }} °C |
| [[room_setpoint_offset]] | {% if r.setpoint_offset is not none %}+{{ r.setpoint_offset }} K{% else %}-{% endif %} |
{% if r.level_samples is not none %}| [[room_typical_level]] | {% if r.typical_level is not none %}{{ r.typical_level }} °C{% else %}[[not_learnt]] ({{ r.level_samples }}/%d h){% endif %} |
{% endif %}| [[room_demand]] | {{ r.demand if r.demand is not none else '-' }} % |
| [[room_window]] | {% if r.window_open %}{% if r.window_drop %}[[open_drop]]{% else %}[[open]]{% endif %}{% else %}[[closed]]{% endif %} |
| [[room_occupied]] | {% if r.occupied is none %}-{% elif r.occupied %}[[yes]]{% else %}[[no]]{% endif %} |
| [[room_humidity]] | {{ r.humidity if r.humidity is not none else '-' }} % |
| [[room_surface_humidity]] | {% if r.surface_humidity_mean is not none %}{{ r.surface_humidity_mean }} % ({% if r.mould_risk == 'high' %}[[mould_level_high]]{% elif r.mould_risk == 'elevated' %}[[mould_level_elevated]]{% else %}[[mould_level_ok]]{% endif %}){% else %}-{% endif %} |
| [[room_mould_min]] | {{ r.mould_min_temperature if r.mould_min_temperature is not none else '-' }} °C |
| [[room_cold]] | {{ r.cold_minutes }} min |
| [[room_time_constant]] | {{ r.time_constant if r.time_constant is not none else '-' }} h |
| [[fast_drop]] | {{ r.fast_drop if r.fast_drop is not none else '-' }} K / {{ r.fast_time_constant if r.fast_time_constant is not none else '-' }} h |
| [[slow_time_constant]] | {{ r.slow_time_constant if r.slow_time_constant is not none else '-' }} h |
| [[room_heat_up_rate]] | {{ r.heat_up_rate if r.heat_up_rate is not none else '-' }} K/h |
| [[room_learning]] | {% set l = r.learning %}{% if l == 'no_temperature' %}[[learning_no_temperature]]{% elif l == 'window' %}[[learning_window]]{% elif l == 'extra_heat' %}[[learning_extra_heat]]{% elif l == 'measuring_heating' %}[[learning_measuring_heating]]{% elif l == 'measuring_cooling' %}[[learning_measuring_cooling]]{% elif l == 'warmed_up' %}[[learning_warmed_up]]{% elif l == 'no_setpoint' %}[[learning_no_setpoint]]{% elif l == 'no_demand' %}[[learning_no_demand]]{% elif l == 'no_outdoor' %}[[learning_no_outdoor]]{% elif l == 'night' %}[[learning_night]]{% elif l == 'setpoint' %}[[learning_setpoint]]{% elif l == 'valve' %}[[learning_valve]]{% else %}-{% endif %} |
| [[room_supply]] | {% if r.exclude_from_supply %}[[ignored]]{% else %}[[used]]{% endif %} |
{% else %}[[no_data]]{% endif %}"""
# a room counted from its typical level shows the hourly samples it has of those it needs
ROOM = ROOM.replace("%d h)", f"{OFFSET_MIN_SAMPLES} h)")


NIGHTS = (
    """{% set e = '<<setback>>' %}"""
    + UNITS
    + """{% set ns = state_attr(e, 'nights') or [] %}
{% if ns %}| [[night_date]] | [[depth]] | [[night_lowest]] | [[warm_again]] | [[return_rise]] | [[night_used]] |
|---|---|---|---|---|---|
{% for n in ns %}| {{ n.date }} | {{ dk(n.depth, f) }} | {{ dc(n.lowest, f) }} | {% if n.comfort_reached is none %}-{% elif n.comfort_reached %}{{ as_timestamp(n.comfort_at) | timestamp_custom('%H:%M') if n.comfort_at else '✓' }}{% else %}[[comfort_missed]]{% endif %} | {{ dk(n.return_rise, f) }} | {% if n.valid %}[[yes]]{% else %}[[no]]{% endif %} |
{% endfor %}{% else %}[[nights_none]]{% endif %}"""
)

RETURN = (
    """{% set e = '<<return_excess>>' %}"""
    + UNITS
    + """{% set a = state_attr(e, 'annual_return') %}{% set p = state_attr(e, 'penalty_temperature') %}{% set kwh = state_attr(e, 'year_kwh') %}
| | |
|---|---|
| [[annual_return]] | {{ dc(a, f) }} |
| [[penalty_temperature]] | {{ dc(p, f) }}{% if a is not none and p is not none %} ({% if a > p %}{{ dk((a - p) | round(1), f) }} [[above]]{% else %}{{ dk((p - a) | round(1), f) }} [[below]]{% endif %}){% endif %} |
| [[year_kwh]] | {{ kwh if kwh is not none else '-' }} kWh |
{% macro money(v) %}{% if v is not defined or v is none %}-{% else %}{{ '%.2f' | format(v | float) }} <<currency>>{% endif %}{% endmacro %}{% set t = state_attr(e, 'year_tariff_cost') %}| [[year_heat_cost]] | {{ money(state_attr(e, 'year_heat_cost')) }} |
| [[year_tariff_cost]] | {% if t is none %}-{% elif t < 0 %}{{ money(-t) }} ([[tariff_bonus]]){% else %}{{ money(t) }}{% endif %} |
| [[year_projected]] | {% set pk = state_attr(e, 'year_projected_kwh') %}{% if pk is none %}-{% else %}{{ pk }} kWh, {{ money(state_attr(e, 'year_projected_cost')) }}{% endif %} |
{% set ap = state_attr(e, 'aconto_paid') %}{% if ap is not none %}| [[aconto_paid]] | {{ money(ap) }} ([[aconto_year]] {{ money(state_attr(e, 'aconto_year')) }}) |
| [[settlement]] | {% set st = state_attr(e, 'settlement') %}{% if st is none %}-{% elif st >= 0 %}{{ money(st) }} [[settlement_back]]{% else %}{{ money(-st) }} [[settlement_pay]]{% endif %} |
{% endif %}"""
)


MOULD = """\
{% set e = '<<mould>>' %}{% set level = state_attr(e, 'level') %}
{% if level == 'high' %}**[[mould_status_high]]** ({{ state_attr(e, 'room') }}, {{ states(e) }} %): [[mould_advice_high]]{% elif level == 'elevated' %}**[[mould_status_elevated]]** ({{ state_attr(e, 'room') }}, {{ states(e) }} %): [[mould_advice_elevated]]{% elif level == 'ok' %}[[mould_status_ok]]{% else %}[[mould_status_unknown]]{% endif %}
{% for a in state_attr('<<problems>>', 'airing') or [] %}
- **{{ a.room }}**: {% if a.helps %}[[airing_helps]]{% else %}[[airing_no_help]]{% endif %}
{% endfor %}"""


# the entities of the control and the settings, by the section that shows them
CONTROL_ENTITIES = (
    ("switch", "control_thermostats"),
    ("select", "house_mode"),
    ("datetime", "holiday_end"),
    ("select", "night_mode"),
    ("number", "holiday_temperature"),
    ("select", "recovery_mode"),
    ("switch", "room_regulation"),
)
SETBACK_ENTITIES = (("number", "min_saving"), ("number", "max_setback"), ("number", "min_room_temperature"))
# the Settings view: the heading's text, its icon and the entities
SETTINGS_SECTIONS = (
    ("section_control", "mdi:thermostat-auto", CONTROL_ENTITIES),
    (
        "section_automation",
        "mdi:calendar-sync",
        (
            ("switch", "preheat"),
            ("switch", "early_stop"),
            ("select", "override_mode"),
            ("number", "override_hours"),
            ("number", "boost_raise"),
            ("number", "boost_minutes"),
            ("switch", "summer_stop"),
            ("number", "summer_temperature"),
            ("switch", "window_drop_lowers"),
            ("switch", "valve_exercise"),
            ("select", "distance_entity_id"),
            ("number", "home_distance"),
            ("select", "workday_entity_id"),
            ("select", "day_off_plan"),
        ),
    ),
    ("section_messages", "mdi:bell-outline", tuple(zip(("select", "switch", "switch"), MESSAGE_KEYS))),
    (
        "section_economy",
        "mdi:cash",
        (
            ("switch", "explore_setback"),
            *SETBACK_ENTITIES,
            ("number", "setpoint_margin"),
            ("number", "surface_temperature_factor"),
            ("number", "recovery_return_rise"),
            ("number", "heat_price"),
            ("number", "return_penalty"),
            ("number", "aconto_per_month"),
            ("number", "fixed_charges_per_year"),
        ),
    ),
    (
        "section_plant",
        "mdi:radiator",
        (
            ("select", "control_mode"),
            ("number", "return_limit_min_temperature"),
            ("number", "return_limit_max_temperature"),
            ("number", "supply_min_temperature"),
            ("number", "supply_max_temperature"),
            ("number", "target_return_temperature"),
            ("number", "meter_lag_days"),
            ("number", "manual_heat_loss_coefficient"),
        ),
    ),
)
SETTINGS_ENTITIES = tuple(dict.fromkeys(item for _, _, items in SETTINGS_SECTIONS for item in items))
# "Read more" of a section of the settings, besides the general one in the first
SETTINGS_HELP = {"section_automation": "help_automation", "section_messages": "help_messages"}
ROOM_ENTITIES = (
    ("climate", "room"),
    ("switch", "boost"),
    ("number", "offset"),
)
ROOM_SETTINGS = (("switch", ROOM_CONTROL), ("switch", ROOM_EXCLUDE))


def build_dashboard(
    texts: dict[str, str],
    sensors: dict[str, str | None],
    plant: dict[str, str | None],
    rooms: list[dict[str, Any]],
    currency: str,
    control_mode: str = CONTROL_RETURN,
    debug: bool = False,
    temperature_unit: str = "°C",
) -> dict[str, Any]:
    """Lovelace config of the dashboard (pure, no Home Assistant needed), with Degree Dealer's own cards.

    sensors: Degree Dealer entity key -> entity id (sensors and the learn_from_history button),
    plant: supply/return/outdoor/reference/return_limit entity ids, rooms: the configured rooms
    with their area name under "name", control_mode: what the controller can control,
    debug: add the cards' debug tab (only while input_boolean.dezito_show_debug_button exists),
    temperature_unit: Home Assistant's, in which the graphs' temperatures are (their states and attributes are).
    """
    advice = {CONTROL_SUPPLY: sensors.get("supply_advice"), CONTROL_RETURN: sensors.get("return_limit_advice")}.get(control_mode)
    controlled = {CONTROL_SUPPLY: plant.get("reference"), CONTROL_RETURN: plant.get("return_limit")}.get(control_mode)
    values = {
        "advice": advice or "",
        "mode": control_mode,
        "setback": sensors.get("night_setback") or "",
        "heat_loss": sensors.get("heat_loss_coefficient") or "",
        "learning": sensors.get("learning_days") or "",
        "tau": sensors.get("time_constant") or "",
        "heat_up": sensors.get("heat_up_rate") or "",
        "indoor": sensors.get("indoor_temperature") or "",
        "mould": sensors.get("mould_risk") or "",
        "return_excess": sensors.get("return_excess") or "",
        "problems": sensors.get("problems") or "",
        "currency": currency,
    }
    control = _status([sensors.get(key) for _, key in CONTROL_ENTITIES], own=True)
    # every controlled room's target (its climate entity) in one place
    control += _status([room["control"][0] for room in rooms if room.get("control")], own=True)
    status = [
        _heading(texts["section_status"], "mdi:radiator"),
        _read_more(texts, "help_status"),
        *_status([sensors.get("indoor_temperature"), advice, sensors.get("heat_demand"), sensors.get("return_excess"), sensors.get("supply_return_difference"), sensors.get("night_setback")], own=True, insights=True),
        *_status([plant.get("supply"), plant.get("return"), plant.get("outdoor")]),
    ]
    if sensors.get("problems"):
        status += [*_status([sensors["problems"]], own=True), _markdown(_fill(HEALTH, texts, **values))]
    if advice:
        status.append(_markdown(_fill(ADVICE, texts, **values)))
    if sensors.get("return_excess"):
        status += [_markdown(_fill(RETURN, texts, **values)), _year_return_chart(texts, sensors["return_excess"], temperature_unit)]
    if control:
        status += [_heading(texts["section_control"], "mdi:thermostat-auto"), _read_more(texts, "help_control"), *control]
    house = [_heading(texts["section_supply_return"], "mdi:chart-line"), _read_more(texts, "help_supply_return")]
    if chart := _house_chart(texts, sensors, plant, advice, controlled, control_mode, temperature_unit):
        house.append(chart)
    setback = [
        _heading(texts["section_setback"], "mdi:weather-night"),
        _read_more(texts, "help_setback"),
        *_status([sensors.get("night_setback"), sensors.get("explore_setback"), *(sensors.get(key) for _, key in SETBACK_ENTITIES)], own=True),
        _markdown(_fill(SETBACK, texts, **values)),
    ]
    if chart := _night_chart(texts, sensors, temperature_unit):
        setback.append(chart)
    if sensors.get("night_setback"):
        setback += [_heading(texts["section_nights"], "mdi:calendar-month", "subtitle"), _markdown(_fill(NIGHTS, texts, **values))]
    model = [
        _heading(texts["section_model"], "mdi:home-analytics"),
        _read_more(texts, "help_model"),
        *_status([sensors.get(key) for key in ("heat_loss_coefficient", "time_constant", "heat_up_rate", "learning_days", "learn_from_history")], own=True),
        _markdown(_fill(MODEL, texts, **values)),
    ]
    if sensors.get("heat_loss_coefficient"):
        model.append(_energy_chart(texts, sensors["heat_loss_coefficient"]))
    overview = {
        "type": "sections",
        "title": texts["view_overview"],
        "path": "overview",
        "icon": "mdi:view-dashboard",
        "max_columns": 4,
        "sections": [{"type": "grid", "cards": cards} for cards in (status, house, setback, model)],
    }

    rooms_cards = [_heading(texts["section_rooms"], "mdi:floor-plan"), _read_more(texts, "help_rooms")]
    if sensors.get("mould_risk"):
        rooms_cards += [*_status([sensors["mould_risk"]], own=True), _markdown(_fill(MOULD, texts, **values))]
    room_sections = [{"type": "grid", "cards": rooms_cards}]
    for room in rooms:
        cards = [_heading(room["name"], "mdi:door"), _markdown(_fill(ROOM, texts, **values, area=room[ROOM_AREA]))]
        if chart := _room_chart(texts, room, temperature_unit):
            cards.append(chart)
        cards += _status(room.get("control", []), own=True)
        cards += _status([*room.get(ROOM_CLIMATES, []), *room.get(ROOM_TEMPERATURES, []), *room.get(ROOM_OPENINGS, []), *room.get(ROOM_MOTION, [])])
        room_sections.append({"type": "grid", "cards": cards})
    rooms_view = {
        "type": "sections",
        "title": texts["view_rooms"],
        "path": "rooms",
        "icon": "mdi:floor-plan",
        "max_columns": 4,
        "sections": room_sections,
    }
    views = [overview, rooms_view]
    settings = [
        {"type": "grid", "cards": [_heading(texts[title], icon), *([_read_more(texts, SETTINGS_HELP[title])] if title in SETTINGS_HELP else []), *cards]}
        for title, icon, items in SETTINGS_SECTIONS
        if (cards := _status([sensors.get(key) for _, key in items], own=True))
    ]
    settings += [
        {"type": "grid", "cards": [_heading(room["name"], "mdi:door"), *cards]}
        for room in rooms
        # the room's temperatures and boost, then its settings
        if (cards := _status([*room.get("control", [])[1:], *room.get("settings", [])], own=True))
    ]
    if settings and sensors.get("weekly_plan"):
        # the plan's times and temperatures are entities too; the card has them all
        card = {"type": f"{CARD}weekly-plan-card", "entity": sensors["weekly_plan"]}
        cards = [_heading(texts["section_week"], "mdi:calendar-week"), _read_more(texts, "help_week"), card]
        settings.insert(1, {"type": "grid", "cards": cards})
    if settings:
        # in the first section without its own (a house without thermostats begins with the messages)
        own = {texts[title] for title in SETTINGS_HELP}
        first = next((section for section in settings if section["cards"][0].get("heading") not in own), settings[0])
        first["cards"].insert(1, _read_more(texts, "help_settings"))
        views.append({"type": "sections", "title": texts["view_settings"], "path": "settings", "icon": "mdi:cog", "max_columns": 4, "sections": settings})
    if debug:
        views.append(dict(DEBUG_VIEW))
    return {"views": views}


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
        rooms.append({**room, "name": area.name if area else room[ROOM_AREA], "control": own, "settings": settings})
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


async def async_remove_dashboard(hass: HomeAssistant, entry_id: str) -> None:
    """Delete the user's edited copy together with the entry."""
    async_clear_saved_copy_issue(hass, entry_id)
    await custom_store(hass, entry_id).async_remove()
