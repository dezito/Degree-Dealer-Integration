"""The repair for a saved copy of the Degree Dealer dashboard that still uses the old built-in cards.

The generated dashboard uses the bundled `custom:degree-dealer-*` cards (cards.py). A copy the user saved in the UI is
not rewritten, so it keeps the old cards: the repair tells the user to reset the dashboard. The repair is raised from
the saved copy, re-evaluated when the copy is saved, and cleared by a reset, a clean copy, turning the dashboard option
off or removing the entry.
"""
from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN

ISSUE_SAVED_COPY_OLD = "dashboard_saved_copy_old"
NEW_CARD_PREFIX = "custom:degree-dealer-"


def saved_copy_issue(entry_id: str) -> str:
    """The issue id of the entry's repair (one per entry)."""
    return f"{entry_id}_{ISSUE_SAVED_COPY_OLD}"


def _cards(value: Any) -> Iterator[dict[str, Any]]:
    """Every card in a dashboard config, also the cards nested in stacks (their `cards` lists)."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "cards" and isinstance(item, list):
                yield from (card for card in item if isinstance(card, dict))
            yield from _cards(item)
    elif isinstance(value, list):
        for item in value:
            yield from _cards(item)


def saved_copy_uses_old_cards(config: dict[str, Any]) -> bool:
    """True when the saved copy has cards and none of them is a bundled `custom:degree-dealer-*` card.

    A copy without any card (for example an empty one) is not a copy of the old dashboard: no repair for it.
    """
    types = [card["type"] for card in _cards(config) if isinstance(card.get("type"), str)]
    return bool(types) and not any(card_type.startswith(NEW_CARD_PREFIX) for card_type in types)


@callback
def async_check_saved_copy(hass: HomeAssistant, entry_id: str, config: dict[str, Any] | None) -> None:
    """Raise the repair while the saved copy uses the old cards, clear it otherwise.

    `config` is the saved copy; None (no copy, or the copy was reset) clears the repair. Call it when the copy is loaded
    and each time it is saved. Not async: the issue registry is synchronous. Safe to call without awaiting.
    """
    if config is None or not saved_copy_uses_old_cards(config):
        async_clear_saved_copy_issue(hass, entry_id)
        return
    if hass.config_entries.async_get_entry(entry_id) is None:
        return  # the entry is being removed: Home Assistant would never clear a repair raised now
    ir.async_create_issue(
        hass,
        DOMAIN,
        saved_copy_issue(entry_id),
        config_entry_id=entry_id,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_SAVED_COPY_OLD,
    )


@callback
def async_clear_saved_copy_issue(hass: HomeAssistant, entry_id: str) -> None:
    """Clear the repair: after a reset, a clean copy, the dashboard option turned off, or the entry removed."""
    ir.async_delete_issue(hass, DOMAIN, saved_copy_issue(entry_id))
