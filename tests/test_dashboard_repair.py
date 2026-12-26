"""The repair for a saved copy of the dashboard that still uses the old built-in cards."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from custom_components.degree_dealer.const import DOMAIN
from custom_components.degree_dealer.dashboard_repair import (
    ISSUE_SAVED_COPY_OLD,
    async_check_saved_copy,
    async_clear_saved_copy_issue,
    saved_copy_issue,
    saved_copy_uses_old_cards,
)

INTEGRATION = Path(__file__).resolve().parents[1] / "custom_components" / "degree_dealer"
LANGUAGES = {"da", "de", "en", "pl", "uk", "nl", "sv", "nb", "fr", "fi", "es", "it"}

OLD_COPY: dict[str, Any] = {
    "views": [
        {
            "title": "Overview",
            "sections": [
                {"type": "grid", "cards": [{"type": "tile", "entity": "sensor.degree_dealer_indoor_temperature"}]},
                {"type": "grid", "cards": [{"type": "markdown", "content": "Text"}]},
            ],
        }
    ]
}

NEW_COPY: dict[str, Any] = {
    "views": [
        {
            "title": "Overview",
            "cards": [
                {"type": "custom:degree-dealer-chart-card", "entities": ["sensor.degree_dealer_indoor_temperature"]},
                {"type": "vertical-stack", "cards": [{"type": "custom:degree-dealer-status-card"}]},
            ],
        }
    ]
}


def _issue(hass: HomeAssistant, entry_id: str):
    return ir.async_get(hass).async_get_issue(DOMAIN, saved_copy_issue(entry_id))


def test_old_built_in_copy_uses_old_cards() -> None:
    assert saved_copy_uses_old_cards(OLD_COPY) is True


def test_copy_with_new_cards_does_not_use_old_cards() -> None:
    assert saved_copy_uses_old_cards(NEW_COPY) is False


def test_copy_with_new_card_nested_in_a_stack_is_found() -> None:
    config = {"views": [{"cards": [{"type": "vertical-stack", "cards": [{"type": "custom:degree-dealer-status-card"}]}]}]}
    assert saved_copy_uses_old_cards(config) is False


def test_copy_with_a_new_card_next_to_old_ones_gets_no_repair() -> None:
    config = {"views": [{"cards": [{"type": "custom:degree-dealer-chart-card"}, {"type": "tile"}]}]}
    assert saved_copy_uses_old_cards(config) is False  # it already uses a new card: no repair


def test_copy_without_any_card_is_not_an_old_copy() -> None:
    assert saved_copy_uses_old_cards({}) is False
    assert saved_copy_uses_old_cards({"views": []}) is False
    assert saved_copy_uses_old_cards({"views": [{"title": "Empty"}]}) is False


async def test_raised_for_a_saved_copy_without_the_new_cards(hass: HomeAssistant, entry) -> None:
    async_check_saved_copy(hass, entry.entry_id, OLD_COPY)

    issue = _issue(hass, entry.entry_id)
    assert issue is not None
    assert issue.translation_key == ISSUE_SAVED_COPY_OLD
    assert issue.severity == ir.IssueSeverity.WARNING
    assert issue.is_fixable is False
    assert issue.config_entry_id == entry.entry_id


async def test_cleared_for_a_saved_copy_with_the_new_cards(hass: HomeAssistant, entry) -> None:
    async_check_saved_copy(hass, entry.entry_id, OLD_COPY)
    assert _issue(hass, entry.entry_id) is not None

    async_check_saved_copy(hass, entry.entry_id, NEW_COPY)

    assert _issue(hass, entry.entry_id) is None


async def test_cleared_when_there_is_no_saved_copy(hass: HomeAssistant, entry) -> None:
    async_check_saved_copy(hass, entry.entry_id, OLD_COPY)
    async_check_saved_copy(hass, entry.entry_id, None)

    assert _issue(hass, entry.entry_id) is None


async def test_clear_function_removes_the_repair(hass: HomeAssistant, entry) -> None:
    async_check_saved_copy(hass, entry.entry_id, OLD_COPY)

    async_clear_saved_copy_issue(hass, entry.entry_id)

    assert _issue(hass, entry.entry_id) is None


async def test_clear_without_an_issue_is_not_an_error(hass: HomeAssistant, entry) -> None:
    async_clear_saved_copy_issue(hass, entry.entry_id)
    assert _issue(hass, entry.entry_id) is None


async def test_not_raised_for_an_entry_being_removed(hass: HomeAssistant) -> None:
    """Home Assistant would never clear a repair raised for an entry that is gone."""
    async_check_saved_copy(hass, "missing_entry", OLD_COPY)
    assert _issue(hass, "missing_entry") is None


def _translation_issue(language: str) -> dict[str, Any]:
    path = INTEGRATION / "translations" / f"{language}.json"
    return json.loads(path.read_text(encoding="utf-8"))["issues"][ISSUE_SAVED_COPY_OLD]


def test_translation_key_exists_in_strings_and_every_translation() -> None:
    strings = json.loads((INTEGRATION / "strings.json").read_text(encoding="utf-8"))
    entry = strings["issues"][ISSUE_SAVED_COPY_OLD]
    assert entry["title"] and entry["description"]

    for language in LANGUAGES:
        translated = _translation_issue(language)
        assert translated["title"], language
        assert translated["description"], language
        assert set(translated) == {"title", "description"}, language


def test_translations_have_no_placeholders_the_repair_does_not_pass() -> None:
    """The repair passes no placeholders: a `{...}` in a text would show as it is."""
    for language in LANGUAGES:
        translated = _translation_issue(language)
        assert "{" not in translated["title"] and "{" not in translated["description"], language
