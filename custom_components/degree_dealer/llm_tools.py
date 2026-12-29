"""Read-only AI lookup tools (Home Assistant's LLM API) for Degree Dealer.

The tools answer from a small snapshot that the coordinator publishes after each update (`build_snapshot`), so they
read only what Degree Dealer has already worked out. They never call a service, change a setting, start a calculation
or write state. The snapshot never holds presence (who is home, where, when they were out) or learnt absences. `lowered`
is used only when presence lowers the room: if every room is `lowered`, nobody is home; if one is, nobody is in it.
Targets below the plan can show the same.

The snapshot is built and read in the event loop and replaced as a whole, never changed in place.

Registration: the API is registered by the first step of setting up an entry and kept over unload, reload and a failed
setup, because Home Assistant fails a conversation agent that ticks an API which is not registered. It is removed only
when the last entry is removed.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import logging
from typing import TYPE_CHECKING, Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import llm
from homeassistant.util import dt as dt_util

from .const import CONF_SUMMER_STOP, DOMAIN, ROOM_AREA, ROOM_CLIMATES
from .control import MODE_AWAY, MODE_HOLIDAY

if TYPE_CHECKING:
    from .coordinator import DegreeDealerCoordinator, DegreeDealerData

_LOGGER = logging.getLogger(__name__)

API_NAME = "Degree Dealer"
API_PROMPT = (
    "Read-only tools about Degree Dealer, which optimises the heating of the house. Temperatures are in degrees "
    "Celsius and times are local. Use the status tool for the house mode, each room's temperature, target and why it "
    "heats or not, open windows and problems with the heating; the plan tool for tonight's setback and heat-up, the "
    "planned temperatures of the coming hours and when a holiday ends; the savings tool for what the lower temperatures "
    "saved. Answer in the user's language. Never invent a figure: when a tool says available is false, or a field is "
    "null, say why instead of guessing. A plan is not a measurement, and savings are estimates. These lookup tools change nothing."
)
TEMPERATURE_UNIT = "°C"
STALE = timedelta(minutes=15)  # three updates of five minutes
OUTLOOK_MAX = 48  # stretches of the plan, about two days
OUTLOOK_BASIS = "The house's temperature before the rooms' offsets and mould limit, assuming somebody is home."
PROBLEMS_MAX = 20
MONTHS_MAX = 12
STATE_KEY = f"{DOMAIN}_llm"
# savings.py: what is estimated; the cost is the metered heat at today's heat price
ESTIMATED_FIELDS = ["saved_kwh", "cost_without", "saved_cost", "percent"]
COST_BASIS = "cost is the metered heat times today's heat price; the saving and the cost without the lowering are estimates"
SAVINGS_KEYS = {
    "days": "days",
    "counted": "counted_days",
    "estimated": "estimated_days",
    "assumed": "assumed_days",
    "kwh": "kwh",
    "saved_kwh": "saved_kwh",
    "cost": "cost",
    "cost_without": "cost_without",
    "saved_cost": "saved_cost",
    "percent": "percent",
}

# the plan's reasons (control.plan_room, outlook.py) as they are told. "away" and "room_away" come from presence and are
# told as "lowered" (or "away_mode" when the house is set to away). A reason not listed here is told as "other".
PUBLIC_REASONS = {
    "off": "off",
    "summer": "summer_stop",
    "holiday": "holiday",
    "cold_snap": "cold_snap",
    "preheat": "preheat",
    "night": "night_setback",
    "night_no_setback": "night_no_setback",
    "night_unplanned": "night_unplanned",
    "recovery": "recovery",
    "day": "day",
    "away_period": "weekly_away",
}


# the extra heat source's reasons (heat_source.REASONS) the AI may be told: an allow-list, so a new reason is not told by
# accident. nobody_home is also set while a return is learnt, so it is never told: it is "not_allowed_now".
HEATER_TOLD = (
    "cheaper", "finishing", "too_expensive", "no_price", "warm_enough", "too_warm", "pause", "window", "no_temperature",
    "other_heat", "summer", "room_off", "control_off", "option_off", "unavailable", "not_answering", "by_hand", "manual",
    "battery", "stopping",
)


def _heater_reason(reason: str | None) -> str | None:
    if reason == "nobody_home":
        return "not_allowed_now"
    return reason if reason in HEATER_TOLD else None


def public_reason(reason: str | None, mode: str) -> str | None:
    """The reason of a plan as the AI may tell it. "away" and "room_away" come from presence, so they are only
    "away_mode" when the user set the house to away; otherwise "lowered"."""
    if reason is None:
        return None
    if reason in ("away", "room_away"):
        return "away_mode" if mode == MODE_AWAY else "lowered"
    return PUBLIC_REASONS.get(reason, "other")


def _iso(value: Any) -> str | None:
    """A local ISO time with its offset, from a datetime or an ISO string; None for anything else."""
    if isinstance(value, str):
        value = dt_util.parse_datetime(value)
    if not isinstance(value, datetime):
        return None
    return dt_util.as_local(value).isoformat()


def _round(value: Any, digits: int = 1) -> float | None:
    try:
        return None if value is None else round(float(value), digits)
    except (TypeError, ValueError):
        return None


def _night_applies(coordinator: DegreeDealerCoordinator, control: Any, window: Any) -> tuple[bool, str | None]:
    """Whether a night setback happens at all, and if not, why not. The control being off is not a reason: the figures
    are still given, and the user's own automation may apply them (applied_by). A holiday counts only while it lasts into
    the night: one that ends before the night starts does not cancel it."""
    if control.mode == MODE_HOLIDAY and (window is None or control.holiday_end is None or control.holiday_end > window[0]):
        return False, "holiday"
    if control.mode == MODE_AWAY:
        return False, "away_mode"
    if coordinator.options[CONF_SUMMER_STOP] and control.summer.active:
        return False, "summer_stop"
    return True, None


def _room_rows(coordinator: DegreeDealerCoordinator, data: DegreeDealerData, mode: str) -> list[dict[str, Any]]:
    # imported here: controller.py and heater_control.py import the coordinator's package, which imports this module
    from .controller import controlled_rooms  # noqa: PLC0415
    from .heater_control import heater_rooms  # noqa: PLC0415

    control, options = coordinator.control, coordinator.options
    configs = {config[ROOM_AREA]: config for config in controlled_rooms(options)}
    heated = {config[ROOM_AREA] for config in heater_rooms(options)}
    rejecting = set(control.rejecting())
    rows = []
    for room in data.rooms:
        state = control.rooms.get(room.area_id)  # not room(): that would store a new room
        config = configs.get(room.area_id)
        room_on = state.enabled if state is not None else True
        # in scope: under control and switched on; controlled: in scope and the control is on
        in_scope = config is not None and room_on
        controlled = in_scope and bool(control.enabled)
        plan = control.plans.get(room.area_id) if in_scope else None
        raw_target = state.target if state is not None else None
        has_target = in_scope and raw_target is not None
        source: str | None = None
        until: Any = None
        manual_waiting = False
        if has_target and state is not None:
            # what set the target at the controller's last update (a boost, a change by hand, or the plan)
            source = control.target_sources.get(room.area_id, "plan")
            if source == "boost":
                until = state.boost_until
            elif source == "manual":
                until = state.override_until
            # a change by hand is kept but not in effect: it waits (the heating rests, the house is away) or a boost is ahead
            manual_waiting = state.override is not None and source != "manual"
        would_be = in_scope and not control.enabled and has_target
        heater = control.heaters.rooms.get(room.area_id)
        rows.append(
            {
                "name": room.name,
                "temperature": _round(room.temperature, 1),
                # a controlled room's setpoint is the one read before this update, so it is not shown
                "setpoint": None if controlled else _round(room.setpoint, 1),
                "controlled": controlled,
                "enabled": room_on,
                "target": _round(raw_target, 1) if controlled and has_target else None,
                "would_be_target": _round(raw_target, 1) if would_be else None,
                "target_source": source if (controlled or would_be) else None,
                "target_until": _iso(until) if source in ("boost", "manual") and (controlled or would_be) else None,
                "manual_waiting": manual_waiting and (controlled or would_be),
                "plan_reason": public_reason(plan.reason if plan is not None else None, mode) if in_scope else None,
                "thermostat_not_responding": bool(config) and any(entity in rejecting for entity in config.get(ROOM_CLIMATES, [])),
                "demand": _round(room.demand, 0),
                "heater": {
                    "configured": room.area_id in heated,
                    # switched on by Degree Dealer and not seen off since; "manual" as reason means somebody else switched it on
                    "run_by_degree_dealer": bool(heater.on) if heater is not None else False,
                    "reason": _heater_reason(heater.reason) if heater is not None else None,
                },
                # a stove or a shower the learning found in the room: not the configured extra heat source
                "other_heat_detected": bool(room.extra_heat),
                "window_open": bool(room.window_open),
                "window_by_temperature": bool(room.window_drop),
                "excluded_from_supply": bool(room.exclude),
            }
        )
    return rows


def _problem_rows(data: DegreeDealerData) -> list[dict[str, Any]]:
    # the problems' entity ids are left out: the room's name says where it is
    return [
        {"kind": item.get("kind"), "room": item.get("room"), "percent": _round(item.get("percent"), 0)}
        for item in data.problems[:PROBLEMS_MAX]
    ]


def _night(data: DegreeDealerData, applies: bool, reason: str | None, applied_by: str) -> dict[str, Any]:
    plan = data.night_plan
    fixed = plan is not None
    shown: dict[str, Any] = plan if fixed else (data.night_preview or {})
    window = data.window
    if fixed:
        status = "fixed"  # the depth the thermostats or the owner's automation use tonight
    elif data.night_preview is not None:
        status = "preview"  # what it would be if fixed now; it is fixed an hour before the night
    else:
        status = "none"
    heating_up = None
    if data.heat_after and applies:
        # the heat-up after the night that has ended (no preheat): its own times, not the next night's
        heating_up = {"night_end": _iso(data.heat_after.get("end")), "warm_at": _iso(data.heat_after.get("warm_at"))}
    base: dict[str, Any] = {
        "start": _iso(window[0]) if window else None,
        "end": _iso(window[1]) if window else None,
        "status": status,
        "running": bool(data.night_running),
        "applies": applies,
        "applies_reason": reason,
        # the figures are the ones Degree Dealer applies, or the ones the user's own automation may apply when the control is off
        "applied_by": applied_by,
        "heat_after_night": bool(shown.get("heat_after")) if shown else False,
        "heating_up_now": heating_up,
    }
    if not applies or status == "none":
        return {
            **base,
            "depth_k": None,
            "recovery_start": None,
            "warm_at": None,
            "outdoor_c": None,
            "outdoor_source": None,
            "comfort_c": None,
            "lowest_room_c": None,
            "heat_up_rate_k_per_h": None,
            "heat_up_learnt": None,
            "heat_up_limit": None,
            "dead_time_h": None,
        }
    # a fixed night keeps the values it was fixed with; the latest calculation may differ from them. Keys are read with
    # get(): a plan stored by an older version may lack some of them, and that must not take the whole snapshot down.
    values: dict[str, Any] = shown if fixed else {}
    # the mould limit the night was fixed with (the room minimum raised for mould), as the preview judges it
    mould = values.get("mould") if fixed else None
    lowest = (mould or {}).get("min_room_temperature") if fixed else data.min_room_temperature
    return {
        **base,
        "depth_k": _round(shown.get("depth"), 1),
        "recovery_start": _iso(shown.get("recovery_start")),
        "warm_at": _iso(shown.get("warm_at")),
        "outdoor_c": _round(shown.get("outdoor"), 1),
        "outdoor_source": values.get("outdoor_source") if fixed else data.night_outdoor_source,
        "comfort_c": _round(values.get("comfort") if fixed else data.comfort, 1),
        "lowest_room_c": _round(lowest, 1),
        "heat_up_rate_k_per_h": _round(values.get("heat_up_rate") if fixed else data.heat_up_rate, 2),
        "heat_up_learnt": bool(data.heat_up_rate_learnt),
        "heat_up_limit": None if fixed else data.heat_up_limit,
        "dead_time_h": _round(values.get("dead_time") if fixed else data.dead_time, 1),
    }


def _outlook(coordinator: DegreeDealerCoordinator, mode: str) -> dict[str, Any]:
    rows = coordinator.control.ahead.get("rows") or []
    shown = []
    for row in rows[:OUTLOOK_MAX]:
        public = public_reason(row.get("reason"), mode)
        shown.append(
            {
                "start": _iso(row.get("start")),
                "end": _iso(row.get("end")),
                "temperature": _round(row.get("temperature"), 1),
                "reason": public,
                # a night not planned yet has no plan: its stretch is not fixed
                "fixed": bool(row.get("fixed")) and public != "night_unplanned",
            }
        )
    return {"basis": OUTLOOK_BASIS, "rows": shown, "truncated": len(rows) > OUTLOOK_MAX}


def _savings(savings: dict[str, Any] | None) -> dict[str, Any] | None:
    if not savings:
        return None

    def block(item: dict[str, Any]) -> dict[str, Any]:
        return {name: item.get(key) for key, name in SAVINGS_KEYS.items()}

    year, total = savings.get("year"), savings.get("total")
    return {
        "estimated_fields": ESTIMATED_FIELDS,
        "cost_basis": COST_BASIS,
        "year": None if not year else {"since": year.get("since"), **block(year)},
        "total": None if not total else block(total),
        "months": [{"month": item.get("month"), **block(item)} for item in (savings.get("months") or [])[:MONTHS_MAX]],
    }


def _changes(coordinator: DegreeDealerCoordinator) -> list[dict[str, Any]]:
    """The changes made at the assistant's request (llm_control.py), newest last: time, what, old and new."""
    state = getattr(coordinator, "llm_control", None)
    return [dict(item) for item in state.changes] if state is not None else []


def build_snapshot(
    coordinator: DegreeDealerCoordinator,
    data: DegreeDealerData | None,
    now: datetime,
    calculated_at: datetime | None,
    control_at: datetime | None,
    holiday_ending: datetime | None,
) -> dict[str, Any] | None:
    """The answer material of one house. None until calculated.

    calculated_at: when the data was worked out. control_at: when the thermostat control finished its update. The rooms
    and the plan's outlook are the controller's, so they count only when control_at is not older than calculated_at.
    holiday_ending: the holiday's end, while the controller has ended the holiday early to heat the house for it.
    """
    if data is None:
        return None
    control = coordinator.control
    mode = control.mode
    control_ok = control_at is not None and calculated_at is not None and control_at >= calculated_at
    applies, reason = _night_applies(coordinator, control, data.window)
    return {
        "calculated_at": _iso(calculated_at),
        "control_at": _iso(control_at),
        "control_ok": control_ok,
        "published_at": _iso(now),
        "temperature_unit": TEMPERATURE_UNIT,
        "currency": coordinator.hass.config.currency,
        "control": {
            "enabled": bool(control.enabled),
            "mode": mode,
            "control_mode": data.control_mode,
            "outdoor_c": _round(data.outdoor, 1),
            "indoor_c": _round(data.indoor, 1),
        },
        "holiday": {
            "end": _iso(control.holiday_end) if mode == MODE_HOLIDAY else None,
            "ending": {"holiday_end": _iso(holiday_ending)} if holiday_ending is not None else None,
        },
        "outlook_failed": bool(control.ahead.get("failed")),
        "changes": _changes(coordinator),
        "rooms": _room_rows(coordinator, data, mode) if control_ok else None,
        "problems": _problem_rows(data),
        "night": _night(data, applies, reason, "degree_dealer" if control.enabled else "own_automation_if_any"),
        "outlook": _outlook(coordinator, mode) if control_ok else None,
        "savings": _savings(data.savings),
    }


def _availability(coordinator: DegreeDealerCoordinator, snapshot: dict[str, Any] | None, now: datetime) -> dict[str, Any] | None:
    """Why the figures cannot be given now, or None when they can."""
    if snapshot is None:
        return {"available": False, "reason": "unavailable" if coordinator.data is not None else "not_calculated_yet"}
    calculated = dt_util.parse_datetime(snapshot.get("calculated_at") or "")
    if calculated is None:
        return {"available": False, "reason": "not_calculated_yet"}
    if not coordinator.last_update_success:
        return {"available": False, "reason": "update_failed", "calculated_at": snapshot["calculated_at"]}
    if now - calculated > STALE:
        return {"available": False, "reason": "stale", "calculated_at": snapshot["calculated_at"]}
    return None


def _status(snapshot: dict[str, Any]) -> dict[str, Any]:
    ok = snapshot["control_ok"]
    return {
        "control": snapshot["control"],
        "holiday": snapshot["holiday"],
        "rooms": snapshot["rooms"],
        "rooms_reason": None if ok else "control_not_updated",
        # only the changes the AI assistant made through the change tool, not those made on the dashboard
        "changes_made_by_assistant": snapshot["changes"],
        "problems": snapshot["problems"],
    }


def _plan(snapshot: dict[str, Any]) -> dict[str, Any]:
    ok = snapshot["control_ok"]
    return {
        "control": {"enabled": snapshot["control"]["enabled"], "mode": snapshot["control"]["mode"]},
        "holiday": snapshot["holiday"],
        "night": snapshot["night"],
        "outlook": snapshot["outlook"],
        "outlook_reason": "control_not_updated" if not ok else ("not_worked_out" if snapshot["outlook_failed"] else None),
    }


def _savings_answer(snapshot: dict[str, Any]) -> dict[str, Any]:
    if snapshot["savings"] is None:
        return {"available": False, "reason": "not_measured_yet"}
    return {"currency": snapshot["currency"], "savings": snapshot["savings"]}


def _answer(hass: HomeAssistant, name: str | None, section: Any) -> dict[str, Any]:
    """The answer for one house (name) or for all of them, each with its own availability."""
    entries = list(hass.config_entries.async_entries(DOMAIN))
    if not entries:
        return {"available": False, "reason": "no_house", "temperature_unit": TEMPERATURE_UNIT}
    chosen = entries
    if name:
        chosen = [entry for entry in entries if entry.title.casefold() == name.strip().casefold()]
        if not chosen:
            return {
                "available": False,
                "reason": "unknown_house",
                "valid_names": [entry.title for entry in entries],
                "temperature_unit": TEMPERATURE_UNIT,
            }
    now = dt_util.now()
    answers = []
    for entry in chosen:
        coordinator = getattr(entry, "runtime_data", None)
        if entry.state is not ConfigEntryState.LOADED or coordinator is None:
            answers.append({"house": entry.title, "available": False, "reason": "not_loaded"})
            continue
        snapshot = coordinator.llm_snapshot
        if (problem := _availability(coordinator, snapshot, now)) is not None:
            answers.append({"house": entry.title, **problem})
            continue
        # the section may say itself that a figure is not there (available false): it overrides this
        answers.append({"house": entry.title, "available": True, "calculated_at": snapshot["calculated_at"], **section(snapshot)})
    return {"temperature_unit": TEMPERATURE_UNIT, "houses": answers}


def _result(data: dict[str, Any], error: bool = False) -> Any:
    """A ToolResult where Home Assistant has one; a plain object otherwise (older versions)."""
    result_cls = getattr(llm, "ToolResult", None)
    if result_cls is None:
        return data
    return result_cls(data=data, error=True) if error else result_cls(data=data)


def _annotations() -> Any:
    annotations_cls = getattr(llm, "ToolAnnotations", None)
    if annotations_cls is None:
        return None
    return annotations_cls(read_only=True, destructive=False, idempotent=True, open_world=False)


_ANNOTATIONS = _annotations()
_PARAMETERS = vol.Schema({vol.Optional("name"): str})


class _DegreeDealerTool(llm.Tool):
    """A read-only lookup. Subclasses set name, description and section (a function of the snapshot)."""

    integration = DOMAIN
    parameters = _PARAMETERS
    section: Any = staticmethod(_status)
    if _ANNOTATIONS is not None:
        annotations = _ANNOTATIONS

    async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> Any:
        try:
            name = tool_input.tool_args.get("name")
            answer = _answer(hass, None if name is None else str(name), self.section)
        except Exception:  # noqa: BLE001 - a tool never raises into the conversation
            _LOGGER.debug("Degree Dealer AI tool %s failed", self.name, exc_info=True)
            return _result({"available": False, "reason": "error", "temperature_unit": TEMPERATURE_UNIT}, error=True)
        return _result(answer)


class DegreeDealerStatusTool(_DegreeDealerTool):
    name = f"{DOMAIN}_status"
    description = (
        "Use for the house mode, why a room is warm or cold or does or does not heat (its temperature, target and where "
        "it comes from, the plan's reason, valve demand, whether a window is open or a stove or shower is heating it), "
        "the extra heat source of a room (whether it is configured, whether Degree Dealer switched it on, and why it is or "
        "is not running), "
        "open windows and problems with the heating. Optional name: the house, when several are set up; leave it out "
        "for all. Also the changes the assistant made with the change tool, if any (time, what, old and new)."
    )
    section = staticmethod(_status)


class DegreeDealerPlanTool(_DegreeDealerTool):
    name = f"{DOMAIN}_plan"
    description = (
        "Use for tonight's setback (depth, when it recovers, when the house is warm again, or that it does not happen "
        "and why), any heating up after the night, the planned temperatures of the coming hours and days (times, "
        "temperature, reason), and when a holiday ends. Plans are not measurements. Optional name: the house; leave it "
        "out for all."
    )
    section = staticmethod(_plan)


class DegreeDealerSavingsTool(_DegreeDealerTool):
    name = f"{DOMAIN}_savings"
    description = (
        "Use for what the lower temperatures saved, and the heat cost without them, per year, in total and per month. "
        "The saved amounts and the cost without the lowering are estimates, listed in estimated_fields: say so. "
        "Optional name: the house; leave it out for all."
    )
    section = staticmethod(_savings_answer)


class DegreeDealerLLMAPI(llm.API):
    """The Home Assistant LLM API of Degree Dealer: one per Home Assistant, however many houses."""

    async def async_get_api_instance(self, llm_context: llm.LLMContext) -> llm.APIInstance:
        return llm.APIInstance(
            api=self,
            api_prompt=API_PROMPT,
            llm_context=llm_context,
            tools=[DegreeDealerStatusTool(), DegreeDealerPlanTool(), DegreeDealerSavingsTool()],
        )


def _state(hass: HomeAssistant) -> dict[str, Any]:
    if (state := hass.data.get(STATE_KEY)) is None:
        state = hass.data[STATE_KEY] = {"unregister": None}
    return state


@callback
def async_register_llm_api(hass: HomeAssistant) -> None:
    """Register the API (once for all). Never raises: a failure is logged."""
    state = _state(hass)
    if state["unregister"] is not None:
        return
    try:
        state["unregister"] = llm.async_register_api(hass, DegreeDealerLLMAPI(hass=hass, id=DOMAIN, name=API_NAME))
    except Exception:  # noqa: BLE001 - the AI tools are optional: the integration sets up without them
        _LOGGER.exception("Could not register the Degree Dealer AI tools")


@callback
def async_unregister_llm_api(hass: HomeAssistant, entry_id: str) -> None:
    """Remove the API when no other entry is left. The registry is the count: a disabled entry still counts, as it may
    be enabled again, and the entry being removed does not."""
    state = hass.data.get(STATE_KEY)
    if state is None or state["unregister"] is None:
        return
    if any(entry.entry_id != entry_id for entry in hass.config_entries.async_entries(DOMAIN)):
        return
    state["unregister"]()
    state["unregister"] = None
