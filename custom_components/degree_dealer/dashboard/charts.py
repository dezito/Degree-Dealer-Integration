"""The dashboard's cards: heading, text, status rows and the charts with their data."""
from __future__ import annotations

from typing import Any

from ..const import ROOM_CLIMATES, ROOM_HUMIDITY, ROOM_TEMPERATURES, ROOM_VALVES

CARD = "custom:degree-dealer-"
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

COST_JS = """\
return ((entity.attributes || {}).history || []).slice(0, 30).reverse().filter((d) => d.KEY !== null && d.KEY !== undefined).map((d) => [new Date(d.date + 'T12:00:00').getTime(), d.KEY]);"""


def _heading(text: str, icon: str, style: str = "title") -> dict[str, Any]:
    return {"type": f"{CARD}heading-card", "heading": text, "icon": icon, "heading_style": style}


def _read_more(texts: dict[str, str], key: str) -> dict[str, Any]:
    return _markdown(f"<details><summary>{texts['read_more']}</summary>\n\n{texts[key]}\n\n</details>")


def _status(entity_ids: list[str | None], own: bool = False, insights: bool = False) -> list[dict[str, Any]]:
    """A status card with a row per entity (none without entities); own: Degree Dealer's, named without the device;
    insights: the card's tiles for tonight's setback and the advice (the status sections' cards)."""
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
    """The last 4 days: outdoor, indoor and the rooms' mean setpoint, supply, return, the advice and what it controls, the heat
    demand and the nights."""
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
        if key == "indoor" and entity_id and sensors.get("setpoint"):
            # the rooms' mean setpoint next to the indoor temperature it is meant to give
            series.append(_series(sensors["setpoint"], "temperature", COLORS["setpoint"], texts["chart_setpoint"], unit, curve="stepline", stroke_dash=4))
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


def _cost_chart(texts: dict[str, str], saved: str, currency: str) -> dict[str, Any]:
    """The heat's cost of the last 30 metered days: with the lower temperatures (columns), and without (line)."""
    series = [
        _series(saved, "money", COLORS["measured"], texts["savings_cost"], currency, type="column", data_generator=COST_JS.replace("KEY", "cost")),
        _series(saved, "money", COLORS["predicted"], texts["savings_without"], currency, type="line", data_generator=COST_JS.replace("KEY", "cost_without")),
    ]
    return _chart("365d", series, [{"id": "money", "min": 0, "decimals": 0}], height=240, title=texts["chart_savings"], span={"end": "day", "trim_to": True})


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
    # a valve entity's state is open or closed, not a number
    for index, entity_id in enumerate((item for item in valves if not item.startswith("valve.")), 1):
        series.append(_series(entity_id, "percent", COLORS["demand"], f"{texts['room_demand']}{number(valves, index)}", "%", type="area", opacity=0.15, stroke_width=1, float_precision=0))
    for index, entity_id in enumerate(humidity, 1):
        series.append(_series(entity_id, "percent", COLORS["humidity"], f"{texts['room_humidity']}{number(humidity, index)}", "%", float_precision=0))
    if not series:
        return None
    return _chart("72h", series, [TEMPERATURE_AXIS, PERCENT_AXIS] if valves or humidity else [TEMPERATURE_AXIS], height=220, title=texts["chart_room"])
