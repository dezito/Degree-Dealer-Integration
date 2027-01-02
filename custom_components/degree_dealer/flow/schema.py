"""Selectors, the fields of each control mode and validation of the config flow pages."""
from __future__ import annotations

from typing import Any

from homeassistant.helpers import selector

from ..const import (
    CONF_CONTROL_MODE,
    CONF_RETURN_LIMIT,
    CONF_RETURN_LIMIT_MAX,
    CONF_RETURN_LIMIT_MIN,
    CONF_SUPPLY_MAX,
    CONF_SUPPLY_MIN,
    CONF_SUPPLY_REFERENCE,
    PLANT_KEYS,
)


def _entity(domain: str | list[str], multiple: bool = False) -> selector.EntitySelector:
    return selector.EntitySelector(selector.EntitySelectorConfig(domain=domain, multiple=multiple))


def _number(minimum: float, maximum: float, step: float, unit: str | None = None) -> selector.NumberSelector:
    config = selector.NumberSelectorConfig(min=minimum, max=maximum, step=step, mode=selector.NumberSelectorMode.BOX)
    if unit:
        config["unit_of_measurement"] = unit
    return selector.NumberSelector(config)


def _suggested(options: dict[str, Any], key: str) -> dict[str, Any]:
    """Optional fields use a suggested value, so the user can clear them again."""
    return {"suggested_value": options.get(key)}


# the fields of one control mode are shown only in that mode (Home Assistant 2026.11+). A hidden field is left out of
# user_input; it keeps its saved value, so a limit the user set is still there when the mode is chosen again
RETURN_MODE = {"field": CONF_CONTROL_MODE, "value": "return"}
SUPPLY_MODE = {"field": CONF_CONTROL_MODE, "value": "supply"}
RETURN_MODE_KEYS = (CONF_RETURN_LIMIT, CONF_RETURN_LIMIT_MIN, CONF_RETURN_LIMIT_MAX)
SUPPLY_MODE_KEYS = (CONF_SUPPLY_REFERENCE, CONF_SUPPLY_MIN, CONF_SUPPLY_MAX)


def _shown_plant_keys(mode: Any) -> tuple[str, ...]:
    """The plant page's fields shown in this control mode (the same conditions as RETURN_MODE / SUPPLY_MODE)."""
    hidden = (RETURN_MODE_KEYS if mode != "return" else ()) + (SUPPLY_MODE_KEYS if mode != "supply" else ())
    return tuple(key for key in PLANT_KEYS if key not in hidden)


def _replace(options: dict[str, Any], keys: tuple[str, ...], user_input: dict[str, Any]) -> None:
    """A cleared optional field is missing from user_input and must disappear from the options."""
    for key in keys:
        options.pop(key, None)
    options.update(user_input)


def _limits_reversed(user_input: dict[str, Any]) -> bool:
    """The lowest limit of the chosen control mode is not below its highest (only the fields of that mode are checked: the
    other mode's are hidden and keep what was saved)."""
    mode = user_input.get(CONF_CONTROL_MODE)
    lowest, highest = (
        (CONF_RETURN_LIMIT_MIN, CONF_RETURN_LIMIT_MAX) if mode == "return" else (CONF_SUPPLY_MIN, CONF_SUPPLY_MAX)
    )
    return lowest in user_input and highest in user_input and float(user_input[lowest]) >= float(user_input[highest])
