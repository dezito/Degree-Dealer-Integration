"""Text checks of the bundled Degree Dealer dashboard cards file (no Home Assistant needed).

The card file is JavaScript, so these checks read its text: the general regions name no integration, the element names
are the ``degree-dealer-*`` set, and every in-card text table has the same keys (and placeholders) in all 12 dashboard
languages. The JavaScript behaviour is tested by the scripts in ``tests/frontend`` (``test_frontend_js.py``).
"""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any

import pytest

CARDS_FILE = (
    Path(__file__).resolve().parents[1] / "custom_components" / "degree_dealer" / "frontend" / "degree-dealer-cards.js"
)
JS = CARDS_FILE.read_text(encoding="utf-8")

GENERAL_RE = re.compile(r"/\* ---- general ---- \*/(.*?)/\* ---- end general ---- \*/", re.S)
INTEGRATION_RE = re.compile(r"/\* ---- integration ---- \*/(.*?)/\* ---- end integration ---- \*/", re.S)
# integration names: none may appear in the general regions. The word "degree" alone is allowed inside an identifier
# (a data key such as per_degree is the heat-curve's name, not this integration's name).
FORBIDDEN_IN_GENERAL = re.compile(r"battmind|cjp|cable juice|degree[-_ ]?dealer|\bdegree\b(?!_)|\bdealer\b", re.I)
ELEMENTS = {
    "degree-dealer-chart-card",
    "degree-dealer-template-card",
    "degree-dealer-status-card",
    "degree-dealer-demo-card",
    "degree-dealer-effects-panel",
    "degree-dealer-heading-card",
    "degree-dealer-markdown-card",
    "degree-dealer-progress-card",
    "degree-dealer-weekly-plan-card",
    "ll-strategy-view-degree-dealer-effects",
}
LANGUAGES = ("da", "en", "de", "pl", "uk", "nl", "sv", "nb", "fr", "fi", "es", "it")
# the in-card text tables: top-level constants in the general region, and the SPEC.txt tables that extend some of them
TEXT_TABLES = (
    "TXT",
    "LTXT",
    "SOLAR_TXT",
    "AVG_TXT",
    "SPOT_TXT",
    "STATUS_TXT",
    "INSIGHT_TXT",
    "PRESET_TXT",
    "DEBUG_OFF_TXT",
    "WEEK_TXT",
)
SPEC_TEXT_TABLES = ("LTXT", "STATUS_TXT", "INSIGHT_TXT", "PRESET_TXT")
def _value_end(text: str, start: int) -> int:
    """Index just after the JavaScript value (object, array or string) that starts at <start>.

    Brackets inside quoted strings are skipped, so placeholders such as {n} do not count. The sources use no
    template expressions inside these tables.
    """
    depth = 0
    quote = None
    i = start
    while i < len(text):
        ch = text[i]
        if quote is not None:
            if ch == "\\":
                i += 1
            elif ch == quote:
                quote = None
                if depth == 0:
                    return i + 1
        elif ch in "'\"`":
            quote = ch
        elif ch in "{[":
            depth += 1
        elif ch in "}]":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    raise ValueError("unterminated value in the card file")


def _language_values(body: str) -> dict[str, str]:
    """The source of the value of each language key (da, en, de, pl, uk, en-GB) in a table body."""
    lang_key = re.compile(r"(?<![\w-])(en-GB|da|en|de|pl|uk|nl|sv|nb|fr|fi|es|it)\s*:\s*(?=[{\['\"`])")
    values: dict[str, str] = {}
    pos = 0
    while match := lang_key.search(body, pos):
        end = _value_end(body, match.end())
        values[match.group(1)] = body[match.end() : end]
        pos = end
    return values


def _top_level_keys(value: str) -> frozenset[str]:
    """Keys of an object literal at its top level, whatever kind of value each one has (text, number, array, object)."""
    flat: list[str] = []
    depth = 0
    quote = None
    i = 0
    while i < len(value):
        ch = value[i]
        if quote is not None:
            if ch == "\\":
                i += 1
            elif ch == quote:
                quote = None
        elif ch in "'\"`":
            quote = ch
            if depth == 1:
                flat.append("S")  # a string value, kept as one token
        elif ch in "{[":
            if depth == 1:
                flat.append(ch)
            depth += 1
        elif ch in "}]":
            depth -= 1
            if depth == 1:
                flat.append(ch)
        elif depth == 1:
            flat.append(ch)
        i += 1
    return frozenset(re.findall(r"(?:^|[{,])\s*(\w+)\s*:", "".join(flat)))


def _shape(value: str) -> tuple[str, Any]:
    """Kind of a value and its size: the keys of an object, the number of strings in an array, None for a string."""
    if value.startswith("{"):
        return "object", _top_level_keys(value)
    if value.startswith("["):
        return "array", len(re.findall(r"'[^']*'|\"[^\"]*\"|`[^`]*`", value))
    return "string", None


def _text_sources(name: str) -> dict[str, list[str]]:
    """Language -> the source texts of its value: the general table's, then the SPEC.txt table's for the extended ones."""
    top = re.search(rf"^const {name} = (?=\{{)", JS, re.M)
    assert top, f"const {name} is missing"
    sources = {lang: [value] for lang, value in _language_values(JS[top.end() : _value_end(JS, top.end())]).items()}
    if name in SPEC_TEXT_TABLES:
        nested = re.search(rf"^    {name}: (?=\{{)", JS, re.M)  # SPEC.txt: this integration's own texts, if it has any
        if nested:
            for lang, value in _language_values(JS[nested.end() : _value_end(JS, nested.end())]).items():
                sources.setdefault(lang, []).append(value)
    return sources


def _text_table(name: str) -> dict[str, tuple[str, Any]]:
    """Language -> (kind, size): the keys of an object (all parts merged), the entries of an array, None for a string."""
    table: dict[str, tuple[str, Any]] = {}
    for lang, parts in _text_sources(name).items():
        shapes = [_shape(part) for part in parts]
        kinds = {kind for kind, _ in shapes}
        assert len(kinds) == 1, f"{name}.{lang}: parts of different kinds {kinds}"
        if kinds == {"object"}:
            table[lang] = ("object", frozenset().union(*(keys for _, keys in shapes)))
        else:
            assert len(parts) == 1, f"{name}.{lang}: a {kinds} value is in more than one part"
            table[lang] = shapes[0]
    return table




def test_shape_counts_every_key_whatever_its_value() -> None:
    kind, keys = _shape("{ a: 1, b: 'x', c: [1, 2], d: { e: 'y' }, f: `t`, g: -1, h: true }")
    assert kind == "object"
    assert keys == frozenset({"a", "b", "c", "d", "f", "g", "h"})  # e is nested, not a key of this object


def test_card_file_has_the_marked_regions() -> None:
    assert len(GENERAL_RE.findall(JS)) == 2
    assert len(INTEGRATION_RE.findall(JS)) == 1
    # general, integration, general: the integration's own parts sit between the two general regions
    assert JS.index("/* ---- end general ---- */") < JS.index("/* ---- integration ---- */")
    assert JS.index("/* ---- end integration ---- */") < JS.rindex("/* ---- general ---- */")


def test_the_general_regions_name_no_integration() -> None:
    for block in GENERAL_RE.findall(JS):
        match = FORBIDDEN_IN_GENERAL.search(block)
        assert match is None, f"integration-specific name {match.group(0)!r} in a general region"


def test_the_integration_region_names_the_integration() -> None:
    integration = "".join(INTEGRATION_RE.findall(JS))
    assert "prefix: 'degree-dealer'" in integration
    assert "domain: 'degree_dealer'" in integration
    assert "label: 'Degree Dealer'" in integration
    # no calendar; the chart presets are this integration's own (hand-written, found by the entity registry)
    assert "calendar-card" not in JS and "EmCalendarCard" not in JS
    assert "anchorOf" in integration
    for preset in ("house", "heat_per_day", "room", "year_return"):
        assert f"{preset}: {{ label: 'preset_{preset}'" in integration, preset


def test_elements_are_the_degree_dealer_set() -> None:
    general = "".join(GENERAL_RE.findall(JS))
    for suffix in ("chart-card", "template-card", "status-card", "demo-card", "effects-panel", "heading-card", "markdown-card", "progress-card"):
        assert f"`${{P}}-{suffix}`" in general, suffix
    assert "`ll-strategy-view-${P}-effects`" in general
    names = set(re.findall(r"degree-dealer-[a-z-]+|ll-strategy-view-degree-dealer-[a-z-]+", JS))
    assert names <= ELEMENTS, names - ELEMENTS
    assert "battmind" not in JS.lower() and "cjp" not in JS.lower()
    for card_type in ("degree-dealer-chart-card", "degree-dealer-status-card", "degree-dealer-heading-card", "degree-dealer-markdown-card"):
        assert f"type: '{card_type}'" in JS, card_type
    assert "window.customCards" in JS
    assert "window[`__${P}Cards`]" in JS


@pytest.mark.parametrize("name", TEXT_TABLES)
def test_text_table_has_every_language_with_the_same_keys(name: str) -> None:
    """Objects: the same keys in every language. Arrays: the same number of entries. Strings: only the languages."""
    table = _text_table(name)
    assert sorted(table) == sorted(LANGUAGES), f"{name}: languages"
    kinds = {kind for kind, _ in table.values()}
    assert len(kinds) == 1, f"{name}: mixed value types {kinds}"
    kind = kinds.pop()
    if kind == "string":
        return
    reference = table["en"][1]
    assert reference, f"{name}: no entries parsed for en"
    for lang, (_, size) in table.items():
        assert size == reference, f"{name}: {lang} differs from en: {size!r} vs {reference!r}"


@pytest.mark.parametrize("name", TEXT_TABLES)
def test_placeholders_match_across_languages(name: str) -> None:
    """Each key (or the string) uses the same {placeholders} in every language, so no text shows a raw {x}."""
    by_lang: dict[str, dict[str, list[str]]] = {}
    for lang, parts in _text_sources(name).items():
        found: dict[str, list[str]] = {}
        for part in parts:
            kind, _ = _shape(part)
            if kind == "object":
                # single or double quoted texts (an English text with an apostrophe is double quoted)
                for key, single, double in re.findall(r"(\w+)\s*:\s*(?:'((?:[^'\\]|\\.)*)'|\"((?:[^\"\\]|\\.)*)\")", part):
                    found[key] = sorted(set(re.findall(r"\{(\w+)\}", single or double)))
            elif kind == "string":
                text = re.search(r"'((?:[^'\\]|\\.)*)'", part).group(1)
                found[""] = sorted(set(re.findall(r"\{(\w+)\}", text)))
        by_lang[lang] = found
    keys = set().union(*(set(found) for found in by_lang.values()))
    for key in keys:
        values = {lang: found.get(key) for lang, found in by_lang.items()}
        assert len({repr(v) for v in values.values()}) == 1, f"{name}.{key or '(string)'}: placeholders differ {values}"
