"""Messages: each fault once, only after it has lasted, and the weekly report."""
from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from custom_components.degree_dealer.dashboard import load_texts
from custom_components.degree_dealer.notifier import Notices, notify_targets, week_of_heat, week_of_nights

from .conftest import set_plant
from .test_controller import _setup

LANGUAGES = ("en", "da", "de", "pl", "uk", "nl", "sv", "nb", "fr", "fi", "es", "it")
NOW = datetime(2026, 1, 10, 12, 0, tzinfo=dt_util.UTC)


def test_a_fault_is_told_once_after_it_has_lasted() -> None:
    notices = Notices()
    assert notices.update(NOW, {"valve:a:"}) == []
    due = notices.update(NOW + timedelta(minutes=10), {"valve:a:"})
    assert due == ["valve:a:"]
    assert notices.update(NOW + timedelta(minutes=15), {"valve:a:"}) == due  # not sent yet
    notices.mark(due)
    notices = Notices(notices.known)  # a restart
    assert notices.update(NOW + timedelta(minutes=20), {"valve:a:"}) == []
    # gone for an hour and back is the same fault, gone for a day a new one
    notices.update(NOW + timedelta(hours=1), set())
    assert notices.update(NOW + timedelta(hours=2), {"valve:a:"}) == []
    notices.update(NOW + timedelta(hours=27), set())
    notices.update(NOW + timedelta(hours=28), {"valve:a:"})
    assert notices.update(NOW + timedelta(hours=29), {"valve:a:"}) == ["valve:a:"]


def test_a_short_fault_and_broken_stored_notices() -> None:
    notices = Notices()
    notices.update(NOW, {"a"})
    notices.update(NOW + timedelta(minutes=5), set())
    notices.update(NOW + timedelta(minutes=9), {"a"})
    assert notices.update(NOW + timedelta(minutes=12), {"a"}) == []
    for broken in (None, [], {"a": 1}, {"a": ["x", "y", True]}, {"a": [None, None, True]}):
        assert Notices(broken).known == {}


def test_the_weeks_figures() -> None:
    end = date(2026, 1, 11)
    days = [(end - timedelta(days=back), 15.0, 30.0) for back in range(15)]
    assert week_of_heat(days, end) == (7, 210.0, 105.0)
    assert week_of_heat([], end) is None
    good = {"valid": True, "date": "2026-01-10", "measured": {"kelvin_hours": 10}, "predicted": {"ua": 200}}
    assert week_of_nights([good, {**good, "valid": False}, {**good, "date": "2026-01-01"}, {"valid": True}, {**good, "measured": None}], end) == (1, 2.0)


@pytest.mark.parametrize("language", LANGUAGES)
def test_the_messages_can_be_written_in_every_language(language: str) -> None:
    texts = load_texts(language)
    texts["report_heat"].format(kwh=1, days=7)
    texts["report_change"].format(percent="+3")
    texts["report_saved"].format(kwh=1, money="2 DKK", nights=3)
    texts["report_faults"].format(count=1)
    texts["report_suggestions"].format(count=1)


class Phone:
    def __init__(self, hass: HomeAssistant) -> None:
        self.sent: list[dict[str, str]] = []
        self.fail = False
        hass.services.async_register("notify", "mobile_app_phone", self.send)

    async def send(self, call: ServiceCall) -> None:
        if self.fail:
            raise HomeAssistantError("Anna's phone is gone")
        self.sent.append(dict(call.data))


async def _tick(hass: HomeAssistant, entry, freezer, minutes: float = 5) -> None:  # type: ignore[no-untyped-def]
    freezer.tick(timedelta(minutes=minutes))
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)


async def _with_phone(hass: HomeAssistant, entry, freezer, at: str = "2026-01-10 11:00:00+00:00", **options) -> Phone:  # type: ignore[no-untyped-def]
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    freezer.move_to(at)
    phone = Phone(hass)
    hass.config_entries.async_update_entry(entry, options={**entry.options, "notify_target": "notify.mobile_app_phone", **options})
    await _setup(hass, entry)
    return phone


async def test_a_window_left_open(hass: HomeAssistant, entry, freezer) -> None:
    phone = await _with_phone(hass, entry, freezer)
    hass.states.async_set("binary_sensor.living_window", "on")
    for _ in range(6):
        await _tick(hass, entry, freezer)
    assert phone.sent == []
    for _ in range(20):
        await _tick(hass, entry, freezer)
    assert len(phone.sent) == 1 and phone.sent[0]["message"].startswith("Living room: ")


async def test_a_window_open_in_the_summer_is_no_fault(hass: HomeAssistant, entry, freezer) -> None:
    phone = await _with_phone(hass, entry, freezer)
    set_plant(hass, outdoor=20.0)
    hass.states.async_set("binary_sensor.living_window", "on")
    for _ in range(15):
        await _tick(hass, entry, freezer)
    assert phone.sent == []


async def test_a_phone_that_cannot_be_reached_is_tried_again(hass: HomeAssistant, entry, freezer, caplog) -> None:
    phone = await _with_phone(hass, entry, freezer)
    phone.fail = True
    hass.states.async_set("binary_sensor.living_window", "on")
    for _ in range(10):
        await _tick(hass, entry, freezer)
    assert "Could not send a message" in caplog.text and "Anna's phone" not in caplog.text and "Could not send a message to the chosen receiver" in caplog.text
    assert entry.runtime_data.last_update_success
    phone.fail = False
    for _ in range(7):
        await _tick(hass, entry, freezer)
    assert len(phone.sent) == 1


async def test_messages_that_are_not_wanted(hass: HomeAssistant, entry, freezer) -> None:
    phone = await _with_phone(hass, entry, freezer, "2026-01-11 17:30:00+00:00", notify_problems=False, weekly_report=False)
    hass.states.async_set("binary_sensor.living_window", "on")
    for _ in range(12):
        await _tick(hass, entry, freezer)
    assert phone.sent == []


async def test_the_weekly_report_comes_once_on_sunday_evening(hass: HomeAssistant, entry, freezer) -> None:
    phone = await _with_phone(hass, entry, freezer, "2026-01-11 16:30:00+00:00")
    await _tick(hass, entry, freezer)
    assert phone.sent == []
    for _ in range(3):
        await _tick(hass, entry, freezer, 30)
    assert len(phone.sent) == 1 and phone.sent[0]["title"] == load_texts("en")["report_title"]
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    await _tick(hass, entry, freezer)
    assert len(phone.sent) == 1


async def test_who_can_get_the_messages(hass: HomeAssistant) -> None:
    Phone(hass)
    hass.services.async_register("notify", "send_message", lambda call: None)
    hass.states.async_set("notify.kitchen", "unknown")
    assert notify_targets(hass) == {"notify.mobile_app_phone", "notify.kitchen"}
