"""The bundled dashboard cards: served by the integration, loaded on every page once, removed with the last entry.

The card file is written by the cards suite; these tests use their own small file (monkeypatched CARDS_FILE), so they do
not depend on the card code itself.
"""
from __future__ import annotations

import hashlib
from unittest.mock import AsyncMock

import pytest
from homeassistant.components import frontend
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from custom_components.degree_dealer import cards
from custom_components.degree_dealer.cards import CARDS_PATH, async_load_cards, async_unload_cards
from custom_components.degree_dealer.const import CONF_DASHBOARD

from .conftest import set_plant

CARD_JS = b'customElements.define("degree-dealer-test-card", class extends HTMLElement {});'


def _cards_urls(hass: HomeAssistant) -> list[str]:
    return sorted(url for url in hass.data[frontend.DATA_EXTRA_MODULE_URL].urls if url.startswith(CARDS_PATH))


@pytest.fixture
def card_file(monkeypatch: pytest.MonkeyPatch, tmp_path):
    path = tmp_path / "degree-dealer-cards.js"
    path.write_bytes(CARD_JS)
    monkeypatch.setattr(cards, "CARDS_FILE", path)
    return path


@pytest.fixture
async def http_hass(hass: HomeAssistant, card_file) -> HomeAssistant:
    """Home Assistant with a web server and the frontend, the two things the cards need."""
    assert await async_setup_component(hass, "http", {})
    assert await async_setup_component(hass, "frontend", {})
    return hass


def test_cards_path_and_file_name() -> None:
    assert CARDS_PATH == "/degree_dealer_frontend/degree-dealer-cards.js"
    assert cards.CARDS_FILE.name == "degree-dealer-cards.js"
    assert cards.CARDS_FILE.parent.name == "frontend"


async def test_two_entries_share_one_url(http_hass: HomeAssistant) -> None:
    await async_load_cards(http_hass, "first")
    await async_load_cards(http_hass, "second")
    urls = _cards_urls(http_hass)
    assert len(urls) == 1
    assert urls[0] == f"{CARDS_PATH}?v={hashlib.sha256(CARD_JS).hexdigest()[:12]}"

    async_unload_cards(http_hass, "first")
    assert _cards_urls(http_hass) == urls  # the second entry still needs the cards

    async_unload_cards(http_hass, "second")
    assert _cards_urls(http_hass) == []


async def test_load_after_unload_adds_url_without_registering_static_path_again(
    http_hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    register = AsyncMock(wraps=http_hass.http.async_register_static_paths)
    monkeypatch.setattr(http_hass.http, "async_register_static_paths", register)

    await async_load_cards(http_hass, "first")
    async_unload_cards(http_hass, "first")
    assert _cards_urls(http_hass) == []

    await async_load_cards(http_hass, "first")
    assert len(_cards_urls(http_hass)) == 1
    assert register.await_count == 1  # static paths cannot be removed: registered once per process


async def test_file_is_served(http_hass: HomeAssistant, hass_client_no_auth) -> None:
    await async_load_cards(http_hass, "first")
    client = await hass_client_no_auth()

    response = await client.get(CARDS_PATH)

    assert response.status == 200
    assert await response.read() == CARD_JS


async def test_url_hash_follows_the_file_content(
    http_hass: HomeAssistant, card_file
) -> None:
    await async_load_cards(http_hass, "first")
    assert _cards_urls(http_hass) == [f"{CARDS_PATH}?v={hashlib.sha256(CARD_JS).hexdigest()[:12]}"]
    async_unload_cards(http_hass, "first")

    card_file.write_bytes(b"new release")
    await async_load_cards(http_hass, "first")

    assert _cards_urls(http_hass) == [f"{CARDS_PATH}?v={hashlib.sha256(b'new release').hexdigest()[:12]}"]


async def test_no_web_server_is_not_an_error(hass: HomeAssistant) -> None:
    """Without http there is nothing to serve: setup goes on and no URL is added."""
    await async_load_cards(hass, "first")
    assert hass.data["degree_dealer_cards"]["url"] is None
    assert hass.data["degree_dealer_cards"]["entries"] == {"first"}
    async_unload_cards(hass, "first")
    assert hass.data["degree_dealer_cards"]["entries"] == set()


async def test_missing_file_adds_no_url_and_does_not_break_the_next_load(
    http_hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """A missing card file is logged and does not break setup; the next load, with the file there, adds the URL."""
    card_file = tmp_path / "missing.js"
    monkeypatch.setattr(cards, "CARDS_FILE", card_file)
    register = AsyncMock(wraps=http_hass.http.async_register_static_paths)
    monkeypatch.setattr(http_hass.http, "async_register_static_paths", register)

    warnings: list[str] = []
    monkeypatch.setattr(cards._LOGGER, "warning", lambda msg, *args: warnings.append(msg % args))

    await async_load_cards(http_hass, "first")

    assert _cards_urls(http_hass) == []
    assert any("Could not read the Degree Dealer dashboard cards" in text for text in warnings)
    card_file.write_bytes(CARD_JS)
    await async_load_cards(http_hass, "second")
    assert len(_cards_urls(http_hass)) == 1
    assert register.await_count == 1  # the failed read did not make the static path register again


async def test_setup_loads_the_cards_and_unload_removes_them(
    http_hass: HomeAssistant, entry
) -> None:
    """The integration's setup loads the URL on every page; unloading the last entry removes it."""
    # the cards do not depend on the dashboard: its option is off so that only the cards' setup is tested here
    http_hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_DASHBOARD: False})
    set_plant(http_hass)
    assert await http_hass.config_entries.async_setup(entry.entry_id)
    await http_hass.async_block_till_done()
    assert len(_cards_urls(http_hass)) == 1

    assert await http_hass.config_entries.async_unload(entry.entry_id)
    await http_hass.async_block_till_done()
    assert _cards_urls(http_hass) == []


async def test_setup_with_missing_file_still_sets_up(
    http_hass: HomeAssistant, entry, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """The cards are optional: a missing file leaves the integration working without them."""
    monkeypatch.setattr(cards, "CARDS_FILE", tmp_path / "missing.js")
    http_hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_DASHBOARD: False})
    set_plant(http_hass)
    assert await http_hass.config_entries.async_setup(entry.entry_id)
    await http_hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert _cards_urls(http_hass) == []
