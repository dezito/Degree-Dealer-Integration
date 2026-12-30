"""Diagnostics (Settings → Devices & services → Degree Dealer → ⋮ → Download diagnostics).

The options, the latest calculation and what has been learnt. Room and area names can be
personal (a child's room): every area id, area name and area alias is replaced by room_<n>
everywhere, also inside entity ids and as dictionary keys, and other names are redacted.
The replacement works on the strings of the data, never on its JSON text: a name with a quote or
a backslash is escaped in the text and would not be found there, and a name such as 2 or true
would match a number or a literal and make the file invalid. When the last motion of a room or
whether it is occupied is shown it would give away when somebody is at home: both are redacted.
"""
from __future__ import annotations

import dataclasses
import json
import re
from collections.abc import Iterable
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.util import slugify

from .const import CONF_ROOMS, ROOM_AREA

# the house mode, the holiday and the reason of a target say when nobody is home, the presence entity who lives there
TO_REDACT = {
    "name", "title", "last_motion", "occupied", "presence_entity_id", "away", "mode_now", "holiday_end", "home_until", "override_key",
    "away_periods", "days_off", "absences", "opened_at", "presence_entity_ids", "room_away", "room_silent_since",
    # when somebody turned a thermostat
    "manual", "suggestions", "lowering", "lowered", "recovering", "regained", "setpoint_mean", "setpoint_drop", "own_levels", "own_setbacks", "saved_kwh", "saved_cost", "cost_without", "extra", "boost", "boost_until", "override", "override_at", "override_until",
    # says when nobody is home and when somebody switched it
    "heaters", "heater_at", "heater", "unsettled_at", "away_at", "warming", "setpoints", "pause_until", "hand_until",
    # whose phone, and what tells how far away somebody is
    "notify_target", "distance_entity_id",
    # a room's motion and presence sensors, its extra heat source and the sensor of its energy, the workday sensor (days off)
    "motion_entity_ids", "heater_entity_id", "heater_meter_entity_id", "workday_entity_id",
    # filled only while an extra heat source heats the room
    "backup",
}


def _aliases(hass: HomeAssistant, options: dict[str, Any], learnt_area_ids: Iterable[str] = ()) -> dict[str, str]:
    """area id / area name / alias / slug -> room_<n>, longest first so a name is not replaced inside a longer one.

    Every name is there in lower case and as it is written (str.lower() does not always give back a text the original
    still matches: a capital dotted İ). learnt_area_ids: the rooms the learner still has that are no longer in the options
    (a removed room is kept in what was learnt); they are numbered after the rooms of the options."""
    areas = ar.async_get(hass)
    rooms = [(index, room.get(ROOM_AREA)) for index, room in enumerate(options.get(CONF_ROOMS) or [], 1)]
    in_options = {area_id for _, area_id in rooms if area_id}
    removed = sorted(area_id for area_id in learnt_area_ids if isinstance(area_id, str) and area_id and area_id not in in_options)
    rooms += [(len(options.get(CONF_ROOMS) or []) + offset, area_id) for offset, area_id in enumerate(removed, 1)]
    aliases: dict[str, str] = {}
    # every area id first: an id is exact, a name or slug of another room must never take it over
    for index, area_id in rooms:
        if area_id:
            aliases.setdefault(area_id.lower(), f"room_{index}")
    for index, area_id in rooms:
        if not area_id or (area := areas.async_get_area(area_id)) is None:
            continue
        names = [area.name, *area.aliases]
        # entity ids carry the slug of the name (Soveværelse -> sovevaerelse), not the name itself
        names += [slug for name in names if (slug := slugify(name)) and slug != "unknown"]
        names.append(area.name.replace(" ", "_"))
        for name in names:
            # an empty name would match between every two characters
            if isinstance(name, str) and name.strip():
                aliases.setdefault(name.lower(), f"room_{index}")
                aliases.setdefault(name, f"room_{index}")
    return dict(sorted(aliases.items(), key=lambda item: len(item[0]), reverse=True))


def redact_room_names(value: Any, aliases: dict[str, str]) -> Any:
    """The data with every area name of aliases replaced, in text values and in dictionary keys.

    A name is only replaced as a whole word: not inside a longer run of letters or digits, but also inside an
    entity id (sensor.living_room_temperature), where an underscore or a dot separates it. The names known are those
    of the rooms in the options and of the rooms that were learnt and removed since (by their area): an entity id built
    from another name (a device called after a person, or an area's old name) is not recognised.
    """
    if not aliases:
        return value
    pattern = re.compile(
        r"(?<![^\W_])(?:" + "|".join(re.escape(name) for name in aliases) + r")(?![^\W_])", re.IGNORECASE
    )

    def replace(text: str) -> str:
        # str.lower() and re.IGNORECASE do not fold every character alike (dotless i): never fail on that
        return pattern.sub(lambda match: aliases.get(match.group(0).lower()) or aliases.get(match.group(0), "**REDACTED**"), text)

    def walk(item: Any) -> Any:
        if isinstance(item, str):
            return replace(item)
        if isinstance(item, dict):
            return {replace(key) if isinstance(key, str) else key: walk(inner) for key, inner in item.items()}
        if isinstance(item, (list, tuple)):
            return [walk(inner) for inner in item]
        return item

    return walk(value)


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    coordinator = entry.runtime_data
    data = coordinator.data
    options = {**entry.data, **entry.options}
    diagnostics = {
        "options": options,
        "data": dataclasses.asdict(data) if data is not None else None,
        "learning": coordinator.learner.to_dict(),
        "control": {("mode_now" if key == "mode" else key): value for key, value in coordinator.control.to_dict().items()},
        "history_running": coordinator.history_running,
    }
    # plain JSON values (datetimes, tuples); the keys to redact first, while they still have their own names (an area
    # called "Motion" would turn last_motion into last_room_1), then the rooms in the strings of the data
    plain = async_redact_data(json.loads(json.dumps(diagnostics, default=str)), TO_REDACT)
    return redact_room_names(plain, _aliases(hass, options, {*coordinator.learner.rooms, *coordinator.control.rooms}))
