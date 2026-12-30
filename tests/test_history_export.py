"""The history as CSV files: the format per language, what is unknown, the times, the download and the totals."""
from __future__ import annotations

import asyncio
import csv
import io
import json
import os
import re
import threading
import time
from datetime import date, datetime, timedelta
from http import HTTPStatus
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from homeassistant.components import websocket_api
from homeassistant.components.http.auth import async_sign_path
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError, Unauthorized
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.degree_dealer import debug_export, download, history_export
from custom_components.degree_dealer.const import CONF_HEAT_PRICE, CONF_MANUAL_UA
from custom_components.degree_dealer.dashboard import LANGUAGES, load_texts
from custom_components.degree_dealer.download import KEEP_FILES, LINK_VALID, file_prefix
from custom_components.degree_dealer.history_export import (
    DAY_COLUMNS,
    NIGHT_COLUMNS,
    Style,
    _write,
    async_export_history,
    csv_bytes,
    day_rows,
    local_time,
    night_rows,
    safe_text,
)
from custom_components.degree_dealer.savings import Day

from .conftest import set_plant

TODAY = date(2026, 1, 20)
NIGHT = {
    "date": "2026-01-10",
    "start": "2026-01-10T22:00:00+01:00",
    "end": "2026-01-11T06:00:00+01:00",
    "predicted": {"depth": 2.0},
    "depth": 2.0,
    "lowest": 19.05,
    "drop": 1.85,
    "outdoor": -3.5,
    "recovery_start": "2026-01-11T04:15:00+01:00",
    "comfort_at": "2026-01-11T05:55:00+01:00",
    "comfort_reached": True,
    "return_rise": 4.5,
    "valid": True,
    "reason": None,
}


def _style(language: str = "en", currency: str = "DKK", fahrenheit: bool = False) -> Style:
    return Style(load_texts(language), language == "en", currency, fahrenheit)


def _day(rows: list[list[str]], index: int = 0) -> dict[str, str]:
    return dict(zip(DAY_COLUMNS, rows[index], strict=True))


def _night(rows: list[list[str]], index: int = 0) -> dict[str, str]:
    return dict(zip(NIGHT_COLUMNS, rows[index], strict=True))


def _read(path: Path, columns: tuple[str, ...], separator: str = ",") -> list[dict[str, str]]:
    """The rows of a file by the columns' keys."""
    [header, *rows] = csv.reader(io.StringIO(path.read_bytes().decode("utf-8-sig"), newline=""), delimiter=separator)
    assert len(header) == len(columns)
    return [dict(zip(columns, row, strict=True)) for row in rows]


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    target = tmp_path / "degree_dealer_history"
    monkeypatch.setattr(history_export, "history_dir", lambda hass: str(target))
    return target


@pytest.fixture
def notifications(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    shown: list[dict] = []
    monkeypatch.setattr(
        history_export.persistent_notification, "async_create",
        lambda hass, message, title=None, notification_id=None: shown.append({"message": message, "title": title, "id": notification_id}),
    )
    return shown


async def _setup(hass: HomeAssistant, entry, freezer=None, days: int = 0) -> None:  # type: ignore[no-untyped-def]
    """The entry with a history of days measured and metered before 20 January 2026."""
    if freezer is not None:
        freezer.move_to("2026-01-20 12:00:00+00:00")
    set_plant(hass)
    hass.config.currency = "DKK"
    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_HEAT_PRICE: 0.8537, "return_penalty": 0.0, CONF_MANUAL_UA: 150.0})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    if not days:
        return
    learner = entry.runtime_data.learner
    learner.days, learner.meter_days = [], {}
    for index in range(days):
        day = (TODAY - timedelta(days=days - index)).isoformat()
        learner.days.append({
            "date": day, "meter_kwh": None, "samples": 288, "outdoor_samples": 288, "indoor": 20.5 + index % 3 / 10,
            "outdoor": 1.0 + index % 7, "lowered": 0.4 + index % 5 / 10, "recovering": 0.05, "regained": 1.0,
            "setpoint_mean": 20.3, "setpoint_drop": 0.7,
        })
        learner.meter_days[day] = 61.237 + index % 11
    learner.nights = [dict(NIGHT)]
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()


def _button(hass: HomeAssistant, entry) -> dict[str, str]:  # type: ignore[no-untyped-def]
    entity_id = er.async_get(hass).async_get_entity_id("button", "degree_dealer", f"{entry.entry_id}_export_history")
    assert entity_id is not None
    return {"entity_id": entity_id}


# -- the format -----------------------------------------------------------------------------


@pytest.mark.parametrize("language", LANGUAGES)
def test_the_file_opens_in_a_spreadsheet_of_the_language(language: str) -> None:
    style = _style(language)
    days = day_rows(0.75, [Day(TODAY, 1234.5678, 2.5, 1.25, -1.5)], [], TODAY, style)
    nights = night_rows([NIGHT], style)
    english = language == "en"
    for kind, columns, rows in (("days", DAY_COLUMNS, days), ("nights", NIGHT_COLUMNS, nights)):
        content = csv_bytes([style.header(kind, column) for column in columns], rows, style)
        assert content.startswith(b"\xef\xbb\xbf") and content.count(b"\xef\xbb\xbf") == 1
        assert content.endswith(b"\r\n") and content.count(b"\n") == content.count(b"\r\n") == 2  # a header and a row
        [header, row] = csv.reader(io.StringIO(content.decode("utf-8-sig"), newline=""), delimiter="," if english else ";")
        assert len(header) == len(set(header)) == len(row) == len(columns), "two columns with one name"
        assert all(header) and not any("{" in name for name in header)
        assert row == rows[0]
    assert _day(days)["kwh"] == ("1234.568" if english else "1234,568")  # no thousands separator
    assert _day(days)["outdoor"] == ("-1.50" if english else "-1,50")
    assert _day(days)["cost"] == ("925.93" if english else "925,93")
    # an estimate says so in its header (the texts of the two costs differ)
    assert style.header("days", "cost") != style.header("days", "cost_without")


def test_units_are_in_the_header_and_follow_home_assistant() -> None:
    style = _style(fahrenheit=True)
    assert style.header("days", "outdoor") == "Outdoor temperature (°F)" and style.header("nights", "depth") == "Setback (°F)"
    assert _style().header("days", "cost") == "Cost at today's heat price (DKK)" and _style().header("nights", "depth") == "Setback (K)"
    row = _night(night_rows([NIGHT], style))
    assert (row["depth"], row["lowest"], row["outdoor"]) == ("3.6", "66.29", "25.7")


def test_unknown_is_empty_and_zero_is_zero() -> None:
    days = [
        Day(date(2026, 1, 1), 0.0, 0.0, 0.0, 0.0, setpoint_mean=20.0, setpoint_drop=0.0),
        Day(date(2026, 1, 2), 50.0),  # the meter's heat is all that is known
        Day(date(2026, 1, 3), 50.0, 3.0, None, 2.0),  # the return tariff is missing: no money
        Day(date(2026, 1, 4), float("inf"), float("nan"), None),
    ]
    records = [
        {"date": "2026-01-05", "samples": 12, "indoor": 20.0, "outdoor": None},  # not on the meter yet
        {"date": "2026-01-06"},  # nothing at all: no row
        {"date": "2026-01-21", "indoor": 20.0},  # the future
        {"date": "rubbish"}, {},
    ]
    rows = day_rows(0.5, days, records, TODAY, _style())
    assert [row[0] for row in rows] == ["2026-01-01", "2026-01-02", "2026-01-03", "2026-01-04", "2026-01-05"]
    zero, metered, no_tariff, damaged, recorded = (_day(rows, index) for index in range(5))
    assert [zero[key] for key in ("kwh", "cost", "cost_without", "saved_kwh", "saved_cost", "outdoor", "setpoint_drop")] == [
        "0.000", "0.00", "0.00", "0.000", "0.00", "0.00", "0.00"
    ]
    assert zero["saving_source"] == "measured room temperatures" and zero["setpoint_assumed"] == "No"
    assert metered["cost"] == "25.00" and metered["heat_price"] == "0.5000"
    unknown = ("cost_without", "saved_kwh", "saved_cost", "saving_source", "outdoor", "indoor", "setpoint_mean", "setpoint_drop", "setpoint_assumed", "lowered", "lowered_estimated")
    assert {metered[key] for key in unknown} == {""}
    assert no_tariff["saved_kwh"] == "3.000" and no_tariff["saved_cost"] == no_tariff["cost_without"] == ""
    assert damaged["kwh"] == damaged["cost"] == damaged["saved_kwh"] == ""
    assert recorded["indoor"] == "20.00" and recorded["kwh"] == recorded["cost"] == recorded["heat_price"] == recorded["outdoor"] == ""

    # a night stored by an older version
    night = _night(night_rows([{"date": "2026-01-01", "depth": 0.0}], _style()))
    assert night["night"] == "2026-01-01" and night["depth"] == "0.0"
    assert {value for key, value in night.items() if key not in ("night", "depth")} == {""}
    left_out = _night(night_rows([{**NIGHT, "valid": False, "reason": "window", "comfort_reached": None}], _style()))
    assert left_out["used"] == "No" and left_out["not_used"] == "window or door open" and left_out["comfort_reached"] == ""


def test_estimates_say_how_rough_they_are() -> None:
    days = [Day(TODAY, 50.0, 3.0, 2.0, 2.0, estimated, assumed) for estimated, assumed in ((False, False), (True, False), (True, True))]
    found = [_day(day_rows(0.5, [day], [], TODAY, _style()))["saving_source"] for day in days]
    assert found == ["measured room temperatures", "hourly room temperatures", "rough estimate"]
    guessed = Day(TODAY, 50.0, setpoint_mean=20.0, setpoint_drop=3.0, setpoint_assumed=True)
    assert _day(day_rows(0.5, [guessed], [], TODAY, _style()))["setpoint_assumed"] == "Yes"


def test_how_far_the_rooms_were_below_says_when_it_is_estimated() -> None:
    """Also on a day without a saving, which has no mark of its own."""
    records = [
        {"date": "2026-01-01", "indoor": 20.0, "outdoor": 13.0, "lowered": 0.5, "estimated": True},
        {"date": "2026-01-02", "indoor": 20.0, "outdoor": 13.0, "lowered": 0.5},
        {"date": "2026-01-03", "indoor": 20.0, "outdoor": 13.0},
    ]
    rows = day_rows(0.5, [Day(date(2026, 1, 1), 20.0)], records, TODAY, _style())
    found = [(_day(rows, index)["lowered"], _day(rows, index)["lowered_estimated"], _day(rows, index)["saving_source"]) for index in range(3)]
    assert found == [("0.50", "Yes", ""), ("0.50", "No", ""), ("", "", "")]


def test_a_text_is_never_a_formula_and_a_number_stays_a_number() -> None:
    for start in ("=", "+", "-", "@", "\t", "\r"):
        assert safe_text(f"{start}1+1") == f"'{start}1+1"
    assert safe_text("Heat (kWh)") == "Heat (kWh)" and safe_text("") == ""
    style = _style()
    rows = night_rows([{**NIGHT, "date": '=HYPERLINK("x")'}], style)
    content = csv_bytes(["=1+1", *NIGHT_COLUMNS[1:]], rows, style, history_export._NIGHT_TEXTS).decode("utf-8-sig")
    [header, row] = csv.reader(io.StringIO(content, newline=""))
    assert header[0] == "'=1+1" and row[0] == '\'=HYPERLINK("x")'
    assert row[NIGHT_COLUMNS.index("outdoor")] == "-3.5"
    # every column of text is one of those guarded
    texts = {DAY_COLUMNS[index] for index in history_export._DAY_TEXTS}
    assert texts == {"day", "saving_source", "setpoint_assumed", "lowered_estimated"}
    assert {NIGHT_COLUMNS[index] for index in history_export._NIGHT_TEXTS} >= {"night", "start", "start_offset", "not_used", "used"}


def test_the_hour_repeated_when_daylight_saving_ends_can_be_told_apart(hass: HomeAssistant) -> None:
    dt_util.set_default_time_zone(ZoneInfo("Europe/Copenhagen"))  # put back by the hass fixture
    night = {**NIGHT, "start": "2026-10-24T22:00:00+02:00", "recovery_start": "2026-10-25T02:30:00+02:00", "comfort_at": "2026-10-25T02:30:00+01:00"}
    row = _night(night_rows([night], _style()))
    assert row["recovery_start"] == row["comfort_at"] == "2026-10-25 02:30"
    assert (row["recovery_start_offset"], row["comfort_at_offset"]) == ("UTC+02:00", "UTC+01:00")
    assert row["start"] == "2026-10-24 22:00"
    # a time stored in another zone is shown as the house's
    assert local_time("2026-07-01T20:00:00+00:00") == ("2026-07-01 22:00", "UTC+02:00")
    # not known which hour it was: not guessed
    assert local_time("2026-10-25T02:30:00") == local_time(None) == local_time("rubbish") == ("", "")
    # a zone with half an hour, west of Greenwich
    dt_util.set_default_time_zone(ZoneInfo("America/St_Johns"))
    assert local_time("2026-01-10T12:00:00+00:00") == ("2026-01-10 08:30", "UTC-03:30")


# -- the export -----------------------------------------------------------------------------


async def test_the_days_agree_with_the_dashboard(hass: HomeAssistant, entry, folder: Path, freezer) -> None:
    await _setup(hass, entry, freezer, days=100)
    coordinator = entry.runtime_data
    files = await async_export_history(hass, coordinator)
    assert [(file.kind, file.rows) for file in files] == [("days", 100), ("nights", 1)]  # all that is stored, not only what is shown
    rows = _read(folder / files[0].name, DAY_COLUMNS)
    savings = coordinator.data.savings
    assert savings["total"]["saved_cost"] and len(savings["history"]) == 60 and savings["total"]["counted"] == 100

    def total(selected: list[dict[str, str]], key: str) -> float:
        return sum(float(row[key]) for row in selected)

    # a row per day, as the dashboard's history (which has one decimal of the kWh and the temperatures)
    by_day = {row["day"]: row for row in rows}
    for shown in savings["history"]:
        row = by_day[shown["date"]]
        for key in ("cost", "cost_without", "saved_cost"):
            assert float(row[key]) == shown[key], (shown["date"], key)
        for key in ("kwh", "saved_kwh", "outdoor", "setpoint_mean", "setpoint_drop"):
            assert float(row[key]) == pytest.approx(shown[key], abs=0.0501), (shown["date"], key)
    # and the days add up to its months and its total (within the rounding of each row)
    for block, selected in [(savings["total"], rows)] + [
        (month, [row for row in rows if row["day"].startswith(month["month"])]) for month in savings["months"]
    ]:
        assert len(selected) == block["days"]
        for key in ("cost", "cost_without", "saved_cost"):
            assert total(selected, key) == pytest.approx(block[key], abs=0.005 * len(selected) + 0.006), key
        for key in ("kwh", "saved_kwh"):
            assert total(selected, key) == pytest.approx(block[key], abs=0.0005 * len(selected) + 0.051), key


async def test_the_files_follow_the_language_and_hold_no_room(hass: HomeAssistant, entry, folder: Path, freezer) -> None:
    await _setup(hass, entry, freezer, days=3)
    hass.config.language = "da"
    days, nights = await async_export_history(hass, entry.runtime_data)
    text = (folder / days.name).read_bytes().decode("utf-8-sig")
    assert text.startswith("Dag;Varme (kWh);Udgift med varmeprisen i dag (DKK);") and ";0,8537;" in text
    row = _read(folder / nights.name, NIGHT_COLUMNS, ";")[0]
    assert row["lowest"] == "19,05" and row["comfort_reached"] == "Ja"
    both = (text + (folder / nights.name).read_bytes().decode("utf-8-sig")).lower()
    assert "living" not in both and "bath" not in both and entry.runtime_data.data.rooms[0].area_id not in both


async def test_a_kind_without_rows_gives_no_file(hass: HomeAssistant, entry, folder: Path, freezer) -> None:
    await _setup(hass, entry, freezer, days=3)
    entry.runtime_data.learner.nights = []
    assert [file.kind for file in await async_export_history(hass, entry.runtime_data)] == ["days"]
    assert len(list(folder.iterdir())) == 1


async def test_an_empty_history_says_so_and_writes_nothing(hass: HomeAssistant, entry, folder: Path, notifications: list[dict]) -> None:
    await _setup(hass, entry)
    with pytest.raises(ServiceValidationError) as error:
        await hass.services.async_call("button", "press", _button(hass, entry), blocking=True)
    assert error.value.translation_key == "export_empty"
    assert not folder.exists() and not notifications


async def test_the_files_are_made_outside_the_event_loop(hass: HomeAssistant, entry, folder: Path, freezer, monkeypatch) -> None:
    await _setup(hass, entry, freezer, days=2)
    threads, days = [], entry.runtime_data.learner.days
    build = history_export._build

    def watched(*args):  # type: ignore[no-untyped-def]
        threads.append(threading.get_ident())
        records = args[8]
        assert records == days and records is not days and records[0] is not days[0]  # a copy: the learning goes on
        return build(*args)

    monkeypatch.setattr(history_export, "_build", watched)
    await async_export_history(hass, entry.runtime_data)
    assert threads and threads[0] != threading.get_ident()


@pytest.mark.parametrize("broken", ["open", "replace"])
async def test_a_failed_write_says_so_and_leaves_nothing(hass: HomeAssistant, entry, folder: Path, freezer, monkeypatch, notifications: list[dict], broken: str) -> None:
    """The disk is full at the second of the two files: the first one goes too."""
    await _setup(hass, entry, freezer, days=2)
    calls = []

    def fails_at_the_second(real):  # type: ignore[no-untyped-def]
        def call(path, *args, **kwargs):  # type: ignore[no-untyped-def]
            if "degree_dealer_history" in str(path):
                calls.append(path)
                if len(calls) == 2:
                    raise OSError(28, "No space left on device")
            return real(path, *args, **kwargs)

        return call

    if broken == "open":
        monkeypatch.setattr(history_export, "open", fails_at_the_second(open), raising=False)
    else:
        monkeypatch.setattr(history_export.os, "replace", fails_at_the_second(os.replace))
    with pytest.raises(HomeAssistantError) as error:
        await hass.services.async_call("button", "press", _button(hass, entry), blocking=True)
    assert error.value.translation_key == "export_failed" and len(calls) == 2
    assert not list(folder.iterdir()) and not notifications


async def test_two_presses_in_the_same_second_are_two_exports(hass: HomeAssistant, entry, folder: Path, freezer) -> None:
    await _setup(hass, entry, freezer, days=2)
    first, second = await asyncio.gather(*(async_export_history(hass, entry.runtime_data) for _ in range(2)))
    names = [file.name for file in (*first, *second)]
    assert len(set(names)) == 4 and sorted(names) == sorted(path.name for path in folder.iterdir())
    assert all(history_export._NAME_RE.match(name) for name in names)  # the view serves both


@pytest.mark.parametrize("fails_at", [1, 2])
async def test_a_failed_press_leaves_the_files_of_the_one_before(hass: HomeAssistant, entry, folder: Path, freezer, monkeypatch, fails_at: int) -> None:
    """In the same second as an export that went well: only what the failed one wrote is removed."""
    await _setup(hass, entry, freezer, days=2)
    files = await async_export_history(hass, entry.runtime_data)
    before = {file.name: (folder / file.name).read_bytes() for file in files}
    calls, replace = [], os.replace

    def full(source, target):  # type: ignore[no-untyped-def]
        calls.append(target)
        if len(calls) == fails_at:
            raise OSError(28, "No space left on device")
        return replace(source, target)

    monkeypatch.setattr(history_export.os, "replace", full)
    with pytest.raises(HomeAssistantError):
        await async_export_history(hass, entry.runtime_data)
    assert len(calls) == fails_at
    assert {path.name: path.read_bytes() for path in folder.iterdir()} == before


async def _real_wait(*tasks, seconds: float) -> bool:
    """Whether the tasks got done within the seconds, in real time: the loop's own clock stands still (freezer)."""
    for _ in range(round(seconds / 0.05)):
        if all(task.done() for task in tasks):
            return True
        await asyncio.to_thread(time.sleep, 0.05)
    return all(task.done() for task in tasks)


EXPORTS = [(history_export, "history_dir", async_export_history), (debug_export, "debug_dir", debug_export.async_export_debug)]


@pytest.mark.parametrize(("module", "folder_of", "export"), EXPORTS, ids=["history", "debug"])
async def test_removing_the_entry_waits_for_an_export(hass: HomeAssistant, entry, tmp_path: Path, freezer, monkeypatch, module, folder_of: str, export) -> None:
    """An export going on as the entry is removed: its files go too, and so does its lock."""
    target = tmp_path / "exports"
    monkeypatch.setattr(module, folder_of, lambda hass: str(target))
    await _setup(hass, entry, freezer, days=2)
    writing, go_on, write = threading.Event(), threading.Event(), module._write

    def slow(*args):  # type: ignore[no-untyped-def]
        writing.set()
        assert go_on.wait(10)
        return write(*args)

    monkeypatch.setattr(module, "_write", slow)
    task = hass.async_create_task(export(hass, entry.runtime_data))
    assert await asyncio.to_thread(writing.wait, 10)
    queued = hass.async_create_task(export(hass, entry.runtime_data))
    await asyncio.sleep(0)  # the second press waits for the first
    removal = hass.async_create_task(hass.config_entries.async_remove(entry.entry_id))
    done = await _real_wait(removal, seconds=0.5)
    go_on.set()
    assert await _real_wait(task, queued, removal, seconds=10), "deadlock"
    assert not done, "removed while the export was writing"
    assert task.result() and removal.result()
    error = queued.exception()  # its turn came after the entry was gone
    assert isinstance(error, HomeAssistantError) and error.translation_key == "export_stopped"
    assert not target.exists() or not list(target.iterdir())
    assert entry.entry_id not in module._LOCKS


@pytest.mark.parametrize(("module", "folder_of", "export"), EXPORTS, ids=["history", "debug"])
async def test_no_export_once_the_entry_is_being_removed(hass: HomeAssistant, entry, tmp_path: Path, freezer, monkeypatch, module, folder_of: str, export) -> None:
    """A press that comes while the files are removed, or after: nothing is written and no lock is left."""
    target = tmp_path / "exports"
    monkeypatch.setattr(module, folder_of, lambda hass: str(target))
    await _setup(hass, entry, freezer, days=2)
    coordinator = entry.runtime_data
    removing, go_on, remove = threading.Event(), threading.Event(), download.remove_files

    def slow(folder, *args):  # type: ignore[no-untyped-def]
        if folder == str(target):
            removing.set()
            assert go_on.wait(10)
        return remove(folder, *args)

    for place in (download, history_export, debug_export):
        monkeypatch.setattr(place, "remove_files", slow, raising=False)
    removal = hass.async_create_task(hass.config_entries.async_remove(entry.entry_id))
    assert await asyncio.to_thread(removing.wait, 10)
    task = hass.async_create_task(export(hass, coordinator))
    await _real_wait(task, seconds=0.5)
    go_on.set()
    assert await _real_wait(task, removal, seconds=10), "deadlock"
    results = await asyncio.gather(task, removal, return_exceptions=True)
    late = (await asyncio.gather(export(hass, coordinator), return_exceptions=True))[0]
    for error in (results[0], late):
        assert isinstance(error, HomeAssistantError) and error.translation_key == "export_stopped"
    assert not isinstance(results[1], BaseException)
    assert not target.exists() and entry.entry_id not in module._LOCKS


def test_only_the_newest_exports_of_the_entry_are_kept(tmp_path: Path) -> None:
    prefix, other = file_prefix("01ABCDEFGHJ"), file_prefix("02ZZZZZZZZ")
    keep = [f"{other}20270101_000000_days.csv", "notes.csv"]
    for name in (*keep, f"{prefix}20260101_000000_nights.csv.tmp"):
        (tmp_path / name).write_bytes(b"")
    for day in range(1, KEEP_FILES + 3):
        _write(str(tmp_path), prefix, f"202701{day:02d}_120000", {"days": b"d", "nights": b"n"})
    own = sorted(path.name for path in tmp_path.iterdir() if path.name.startswith(prefix))
    assert KEEP_FILES == 5
    # five exports of two files each, the newest ones; what a failed write left behind is gone
    assert own == [f"{prefix}202701{day:02d}_120000_{kind}.csv" for day in range(3, 8) for kind in ("days", "nights")]
    assert all((tmp_path / name).exists() for name in keep)
    # an export whose name is older (the clock was set back) is not the one removed
    _write(str(tmp_path), prefix, "20260601_120000", {"days": b"d"})
    assert (tmp_path / f"{prefix}20260601_120000_days.csv").exists()
    assert len({path.name.split("_days")[0] for path in tmp_path.glob(f"{prefix}*_days.csv")}) == KEEP_FILES


async def test_the_files_go_with_the_entry(hass: HomeAssistant, entry, folder: Path, freezer) -> None:
    await _setup(hass, entry, freezer, days=2)
    await async_export_history(hass, entry.runtime_data)
    other = folder / f"{file_prefix('someotherentry')}20270101_000000_days.csv"
    other.write_bytes(b"")
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert [path.name for path in folder.iterdir()] == [other.name]


# -- the button and the download --------------------------------------------------------------


async def test_the_button_gives_an_administrator_a_link_per_file(
    hass: HomeAssistant, entry, folder: Path, freezer, notifications: list[dict], hass_access_token, hass_read_only_access_token, hass_client_no_auth
) -> None:
    await _setup(hass, entry, days=2)  # the real time: the link is valid from now
    button = _button(hass, entry)
    assert er.async_get(hass).async_get(button["entity_id"]).entity_category == "diagnostic"
    user = await hass.auth.async_create_user("Test user", group_ids=["system-users"])
    with pytest.raises(Unauthorized):
        await hass.services.async_call("button", "press", button, blocking=True, context=Context(user_id=user.id))
    assert not folder.exists() and not notifications

    async def press(access_token: str) -> str:
        token = hass.auth.async_validate_access_token(access_token)
        reset = websocket_api.current_connection.set(SimpleNamespace(refresh_token_id=token.id))  # type: ignore[arg-type]
        try:
            context = Context(user_id=token.user.id) if token.user.is_admin else Context()
            await hass.services.async_call("button", "press", button, blocking=True, context=context)
        finally:
            websocket_api.current_connection.reset(reset)
        return notifications[-1]["message"]

    message = await press(hass_access_token)
    assert notifications[-1]["id"] == f"degree_dealer_{entry.entry_id}_history" and notifications[-1]["title"] == "Degree Dealer history"
    assert "for an hour, for anyone who can see this notification" in message and "{" not in message
    links = re.findall(r'<a href="([^"]+)"', message)
    names = sorted(path.name for path in folder.iterdir())
    assert len(links) == len(names) == 2 and all(name in message for name in names)
    browser = await hass_client_no_auth()
    for name, link in zip(names, links, strict=True):
        response = await browser.get(link.replace("&amp;", "&"))
        assert response.status == HTTPStatus.OK
        assert await response.read() == (folder / name).read_bytes()
        assert response.headers["Content-Type"] == "text/csv; charset=utf-8"
        assert response.headers["Content-Disposition"] == f'attachment; filename="{name}"'
        assert response.headers["Cache-Control"] == "no-store"

    # set off by a user who is not an administrator, and by an automation: the files are named only
    message = await press(hass_read_only_access_token)
    assert "/api/" not in message and "`degree_dealer_history`" in message
    await hass.services.async_call("button", "press", button, blocking=True, context=Context())
    assert "/api/" not in notifications[-1]["message"] and "_days.csv`" in notifications[-1]["message"]


async def test_the_download_is_for_administrators_and_only_these_files(
    hass: HomeAssistant, entry, folder: Path, hass_client, hass_client_no_auth, hass_access_token, hass_read_only_access_token
) -> None:
    await _setup(hass, entry, days=2)
    name = (await async_export_history(hass, entry.runtime_data))[0].name
    path = f"/api/degree_dealer/history/{name}"
    for stranger in ("secrets.yaml", "notes.csv", f"{name}.tmp", f"x{name}"):
        (folder / stranger).write_bytes(b"secret")
    (folder.parent / name).write_bytes(b"secret")
    admin = await hass_client()
    assert (await admin.get(path)).status == HTTPStatus.OK
    for wrong in ("secrets.yaml", "notes.csv", f"{name}.tmp", f"x{name}", f"{name}%0A", f"..%2F{name}", f"..%5C{name}", "degree_dealer_x_20270101_000000_days.csv"):
        response = await admin.get(f"/api/degree_dealer/history/{wrong}")
        assert response.status in (HTTPStatus.NOT_FOUND, HTTPStatus.BAD_REQUEST), wrong
    # neither view serves the other's files
    assert (await admin.get(f"/api/degree_dealer/debug/{name}")).status == HTTPStatus.NOT_FOUND
    reader = await hass_client(hass_read_only_access_token)
    assert (await reader.get(path)).status == HTTPStatus.UNAUTHORIZED
    browser = await hass_client_no_auth()
    tokens = [hass.auth.async_validate_access_token(token).id for token in (hass_access_token, hass_read_only_access_token)]
    assert (await browser.get(async_sign_path(hass, path, LINK_VALID, refresh_token_id=tokens[0]))).status == HTTPStatus.OK
    assert (await browser.get(async_sign_path(hass, path, LINK_VALID, refresh_token_id=tokens[1]))).status == HTTPStatus.UNAUTHORIZED
    assert (await browser.get(async_sign_path(hass, path, LINK_VALID))).status == HTTPStatus.UNAUTHORIZED
    assert (await browser.get(path)).status == HTTPStatus.UNAUTHORIZED


async def test_the_diagnostics_do_not_grow_with_the_days(hass: HomeAssistant, entry, folder: Path, freezer) -> None:
    from custom_components.degree_dealer.diagnostics import async_get_config_entry_diagnostics

    await _setup(hass, entry, freezer, days=100)
    assert len(entry.runtime_data.saving_days[1]) == 100
    data = (await async_get_config_entry_diagnostics(hass, entry))["data"]
    assert "saving_days" not in json.dumps(data) and len(data["savings"]["history"]) == 60


@pytest.mark.parametrize("language", LANGUAGES)
def test_every_language_names_the_files_and_the_errors(language: str) -> None:
    texts = load_texts(language)
    for key in ("export_ready", "export_ready_file"):
        message = texts[key].format(files="FILES", folder="FOLDER")
        assert message.count("FILES") == 1 and "`FOLDER`" in message and "{" not in message
    translations = Path(history_export.__file__).parent / "translations" / f"{language}.json"
    strings = json.loads(translations.read_text(encoding="utf-8"))
    assert strings["entity"]["button"]["export_history"]["name"] in texts["easy_export"]
    assert strings["exceptions"]["export_stopped"]["message"] and strings["exceptions"]["export_empty"]["message"] and strings["exceptions"]["export_failed"]["message"]


def test_a_time_with_seconds_is_shown_to_the_minute() -> None:
    moment = datetime(2026, 1, 10, 12, 34, 56, tzinfo=dt_util.UTC)
    assert local_time(moment.isoformat())[0].endswith(":34")
