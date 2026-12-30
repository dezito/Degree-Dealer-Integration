"""The GitHub issue link of the debug notification: the form's fields, the link's content and encoding, no private data,
and the text in every language. Nothing is sent: the link only opens the form in the user's browser."""
from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml

from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import HomeAssistant

from custom_components.degree_dealer import debug_export
from custom_components.degree_dealer.const import (
    CONF_HEAT_SOURCE,
    CONF_ROOMS,
    HEAT_SOURCES,
    SOURCE_HEAT_PUMP,
)
from custom_components.degree_dealer.debug_export import ISSUE_TEMPLATE, ISSUE_URL, issue_link

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / ".github" / "ISSUE_TEMPLATE" / ISSUE_TEMPLATE
MANIFEST = ROOT / "custom_components" / "degree_dealer" / "manifest.json"
TEXTS_DIR = ROOT / "custom_components" / "degree_dealer" / "texts"
LANGUAGES = ("da", "de", "en", "pl", "uk", "nl", "sv", "nb", "fr", "fi", "es", "it")
# the only facts the link carries besides the template: the field ids the form has for them
PREFILLED = {"version", "ha_version", "heat_source"}
PLACEHOLDER = re.compile(r"\{([a-zA-Z_0-9]+)\}")


def _form() -> dict:
    return yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))


def _fields() -> list[dict]:
    return [item for item in _form()["body"] if item["type"] != "markdown"]


def _query(url: str) -> dict[str, str]:
    """The link's query, one value per key (a repeated key would fail here)."""
    parsed = parse_qs(urlsplit(url).query, keep_blank_values=True, strict_parsing=True)
    assert all(len(values) == 1 for values in parsed.values()), parsed
    return {key: values[0] for key, values in parsed.items()}


def test_the_form_is_a_labelled_bug_report() -> None:
    form = _form()
    assert form["name"] == "Bug report"
    assert form["description"]
    assert "bug" in form["labels"]
    assert ISSUE_TEMPLATE == TEMPLATE.name == "bug_report.yml"


def test_the_form_fields_have_unique_ids_and_labels() -> None:
    for item in _form()["body"]:
        assert item["type"] in {"markdown", "textarea", "input", "dropdown", "checkboxes"}, item
        if item["type"] != "markdown":
            assert item["attributes"]["label"], item
    ids = [item["id"] for item in _fields()]
    assert len(ids) == len(set(ids))


def test_the_form_asks_for_the_debug_file_and_the_heating_facts() -> None:
    ids = {item["id"] for item in _fields()}
    assert {"what_happened", "expected", "when", "heat_source", "debug_file"} <= ids


def test_the_prefilled_fields_are_plain_inputs_in_the_form() -> None:
    # GitHub fills a field from the link by its id; an input takes the value as it is
    by_id = {item["id"]: item for item in _fields()}
    assert PREFILLED <= set(by_id)
    for field in PREFILLED:
        assert by_id[field]["type"] == "input", field


def test_the_link_names_exactly_the_form_fields_it_fills() -> None:
    link = issue_link("0.0.1", HA_VERSION, SOURCE_HEAT_PUMP)
    keys = set(_query(link))
    assert keys == PREFILLED | {"template"}
    assert keys - {"template"} <= {item["id"] for item in _fields()}


def test_the_link_goes_to_the_repository_issue_form() -> None:
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    assert ISSUE_URL == f"{manifest['issue_tracker']}/new"
    assert issue_link("0.0.1", HA_VERSION, None).startswith(f"{manifest['issue_tracker']}/new?")


def test_the_link_has_the_template_and_the_harmless_facts() -> None:
    link = issue_link("0.0.1", "2026.12.0", SOURCE_HEAT_PUMP)
    assert link == f"{ISSUE_URL}?template=bug_report.yml&version=0.0.1&ha_version=2026.12.0&heat_source=heat_pump"
    assert _query(link) == {
        "template": "bug_report.yml",
        "version": "0.0.1",
        "ha_version": "2026.12.0",
        "heat_source": "heat_pump",
    }


@pytest.mark.parametrize("source", HEAT_SOURCES)
def test_every_heat_source_is_prefilled_as_its_key(source: str) -> None:
    assert _query(issue_link("0.0.1", "2026.12.0", source))["heat_source"] == source


@pytest.mark.parametrize("source", [None, "", "weird&heat_source=x", "Heat Pump"])
def test_an_unknown_heat_source_is_not_prefilled(source: str | None) -> None:
    link = issue_link("0.0.1", "2026.12.0", source)
    assert "heat_source" not in _query(link)
    assert "weird" not in link and "Heat" not in link


def test_values_are_url_encoded_and_round_trip() -> None:
    odd = "1.0 beta&x=y#z+%"
    link = issue_link(odd, "2026.12.0 rc", "boiler")
    query_part = link.split("?", 1)[1]
    assert " " not in link and "#" not in query_part
    assert "&x=y" not in query_part  # the ampersand of the value is encoded, not a new key
    parsed = _query(link)
    assert parsed["version"] == odd
    assert parsed["ha_version"] == "2026.12.0 rc"
    assert set(parsed) == {"template", "version", "ha_version", "heat_source"}


def test_the_link_stays_short() -> None:
    longest = issue_link("10.20.30-beta.1234", "2026.12.10", max(HEAT_SOURCES, key=len))
    assert len(longest) < 300


async def test_the_notification_links_the_form_and_holds_no_private_data(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    notifications: list[str] = []
    monkeypatch.setattr(
        debug_export.persistent_notification,
        "async_create",
        lambda hass, message, title=None, notification_id=None: notifications.append(message),
    )
    coordinator = SimpleNamespace(
        entry=SimpleNamespace(entry_id="01ABCDEFGHJKLMNPQRSTUVWXYZ"),
        options={
            CONF_HEAT_SOURCE: SOURCE_HEAT_PUMP,
            CONF_ROOMS: [{"area_id": "living_room", "climate_entity_ids": ["climate.living_trv"]}],
        },
    )
    await debug_export.async_notify_debug(hass, coordinator, "degree_dealer_01abcdef_20261229_120000.json.gz")  # type: ignore[arg-type]
    [message] = notifications
    links = re.findall(r'<a href="(https://github\.com/[^"]+)"', message)
    assert len(links) == 1  # no download link without a session: only the issue form
    url = links[0]
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    assert _query(url) == {
        "template": "bug_report.yml",
        "version": manifest["version"],
        "ha_version": HA_VERSION,
        "heat_source": SOURCE_HEAT_PUMP,
    }
    for private in ("living", "climate", "01abcdef", "degree_dealer_", ".json", "20261229", "/config", "\\", "@"):
        assert private not in url, private
    assert "{" not in message and "}" not in message
    assert "/api/degree_dealer/debug/" not in message  # no download link without a session
    assert f">{texts_label('en')}</a>" in message


async def test_a_failing_link_drops_only_the_github_paragraph(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    notifications: list[str] = []
    monkeypatch.setattr(
        debug_export.persistent_notification,
        "async_create",
        lambda hass, message, title=None, notification_id=None: notifications.append(message),
    )

    def broken(*args: object) -> str:
        raise RuntimeError("no link today")

    monkeypatch.setattr(debug_export, "issue_link", broken)
    coordinator = SimpleNamespace(entry=SimpleNamespace(entry_id="01ABCDEFGHJKLMNPQRSTUVWXYZ"), options={})
    await debug_export.async_notify_debug(hass, coordinator, "degree_dealer_01abcdef_20261229_120000.json.gz")  # type: ignore[arg-type]
    [message] = notifications
    assert "degree_dealer_debug/degree_dealer_01abcdef_20261229_120000.json.gz" in message  # the file is still announced
    assert "issues/new" not in message


def texts_label(language: str) -> str:
    return json.loads((TEXTS_DIR / f"{language}.json").read_text(encoding="utf-8"))["dashboard"]["debug_issue_link"]


@pytest.mark.parametrize("language", LANGUAGES)
def test_every_language_has_the_issue_text_with_one_placeholder(language: str) -> None:
    texts = json.loads((TEXTS_DIR / f"{language}.json").read_text(encoding="utf-8"))["dashboard"]
    text = texts["debug_issue"]
    assert PLACEHOLDER.findall(text) == ["issue"], language
    assert text.count("{issue}") == 1, language
    assert "GitHub" in text, language
    assert text.format(issue="LINK").count("LINK") == 1, language
    assert "GitHub" in text and "README" in text, language  # the file, the public issues and the editing are mentioned
    label = texts["debug_issue_link"]
    assert label and not PLACEHOLDER.findall(label), language
    assert "GitHub" in texts["easy_debug"], language  # the Overview text names the report link too
