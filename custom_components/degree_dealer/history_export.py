"""The history as CSV files for a spreadsheet: one row per day and one per night.

The Export history button writes <config>/degree_dealer_history/degree_dealer_<entry>_<time>_days.csv and _nights.csv and
creates a notification with a download link to each, when a person pressed the button (download.py, as the debug file).

The days are those of the learning (learning.HouseLearner: the daily means and the meter's heat, about three years) with
the cost and the saving of the dashboard's history, unrounded, from the coordinator's latest calculation
(coordinator.saving_days); the nights are the recorded ones (nights.trim_nights). Only what is stored is exported: nothing
is read from the recorder and nothing is worked out again. Months are not stored, the days add up to the dashboard's.

What is not known is an empty cell, never 0, and an estimate says so in its header or in a column beside it. The numbers
and the separator follow the language of the dashboard's texts, which are also the headers. No room names: the days and
nights are the house's.
"""
from __future__ import annotations

import asyncio
import contextlib
import csv
import io
import logging
import math
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.components import persistent_notification
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .download import KEEP_FILES, FileDownloadView, async_remove_exports, exporting, file_prefix, signed_link
from .savings import Day

if TYPE_CHECKING:
    from .coordinator import DegreeDealerCoordinator

_LOGGER = logging.getLogger(__name__)

HISTORY_DIR = f"{DOMAIN}_history"
VIEW_URL = f"/api/{DOMAIN}/history"
DAYS, NIGHTS = "days", "nights"
# one export of an entry at a time: two writes would prune each other's temporary files
_LOCKS: dict[str, asyncio.Lock] = {}
_NAME_RE = re.compile(rf"^degree_dealer_[0-9a-z]+_(\d{{8}}_\d{{6}})_(?:{DAYS}|{NIGHTS})\.csv$")
# a spreadsheet takes a text that starts with one of these for a formula
FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r")

NIGHT_REASONS = ("window", "missing")  # nights.finish_night

DAY_COLUMNS = (
    "day", "kwh", "cost", "cost_without", "saved_kwh", "saved_cost", "saving_source", "heat_price", "outdoor", "indoor",
    "setpoint_mean", "setpoint_drop", "setpoint_assumed", "lowered", "lowered_estimated",
)
NIGHT_COLUMNS = (
    "night", "start", "start_offset", "end", "end_offset", "planned", "depth", "lowest", "drop", "outdoor", "recovery_start",
    "recovery_start_offset", "comfort_at", "comfort_at_offset", "comfort_reached", "return_rise", "used", "not_used",
)


def history_dir(hass: HomeAssistant) -> str:
    return hass.config.path(HISTORY_DIR)


@dataclass(frozen=True, slots=True)
class HistoryFile:
    """One file of an export."""

    kind: str  # DAYS or NIGHTS
    name: str
    rows: int  # without the header


@dataclass(frozen=True, slots=True)
class Style:
    """How the texts, numbers and temperatures are written."""

    texts: Mapping[str, str]
    english: bool
    currency: str
    fahrenheit: bool

    @property
    def separator(self) -> str:
        return "," if self.english else ";"

    def number(self, value: Any, decimals: int) -> str:
        """The number with the language's decimal sign and no thousands separator; empty when it is not known."""
        if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
            return ""
        text = f"{value:.{decimals}f}"
        if float(text) == 0:
            text = text.lstrip("-")
        return text if self.english else text.replace(".", ",")

    def temperature(self, value: Any, decimals: int = 2) -> str:
        """A temperature stored in °C, in Home Assistant's unit."""
        return self.number(_finite(value, lambda number: number * 1.8 + 32 if self.fahrenheit else number), decimals)

    def difference(self, value: Any, decimals: int = 2) -> str:
        return self.number(_finite(value, lambda number: number * 1.8 if self.fahrenheit else number), decimals)

    def flag(self, value: Any) -> str:
        """Yes or no; empty when it is not known (or stored by another version)."""
        return self.texts["yes" if value else "no"] if isinstance(value, bool) else ""

    def header(self, kind: str, column: str) -> str:
        units = {
            "currency": self.currency,
            "temperature": "°F" if self.fahrenheit else "°C",
            "difference": "°F" if self.fahrenheit else "K",
        }
        return self.texts[f"csv_{kind}_{column}"].format(**units)


def _finite(value: Any, convert: Callable[[float], float]) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return None
    return convert(value)


def safe_text(value: str) -> str:
    """A text a spreadsheet would take for a formula gets a ' in front."""
    return f"'{value}" if value.startswith(FORMULA_STARTS) else value


def local_time(value: Any) -> tuple[str, str]:
    """A stored time as local time and its UTC offset (the hour that is repeated when daylight saving ends has two).
    The offset starts with UTC: a spreadsheet would take +01:00 for a sum or a time."""
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return "", ""
    if moment.tzinfo is None:
        return "", ""  # which hour it was is not known
    local = dt_util.as_local(moment)
    offset = local.strftime("%z")
    return local.strftime("%Y-%m-%d %H:%M"), f"UTC{offset[:3]}:{offset[3:5]}"


def day_rows(price: float, days: list[Day], records: list[dict[str, Any]], today: date, style: Style) -> list[list[str]]:
    """A row per day, oldest first: the metered days (savings.py) and the days only the temperatures are recorded of.

    price: the heat price the costs are worked out with (today's)."""
    metered = {day.day: day for day in days if day.day <= today}
    recorded: dict[date, dict[str, Any]] = {}
    for record in records:
        try:
            day = date.fromisoformat(record["date"])
        except (KeyError, TypeError, ValueError):
            continue  # stored by another version
        if day <= today:
            recorded[day] = record
    number, rows = style.number, []
    for day in sorted({*metered, *recorded}):
        item, record = metered.get(day), recorded.get(day, {})
        if item is not None:
            outdoor, setpoint, drop, assumed = item.outdoor, item.setpoint_mean, item.setpoint_drop, item.setpoint_assumed
            cost = item.kwh * price
            money = [item.kwh, cost, None if item.saved_cost is None else cost + item.saved_cost, item.saved_kwh, item.saved_cost]
        else:
            # not on the meter (yet): no heat and no cost is known, the temperatures are
            outdoor, setpoint, drop, assumed = record.get("outdoor"), record.get("setpoint_mean"), record.get("setpoint_drop"), False
            money = [None] * 5
        if setpoint is not None:
            drop = drop or 0.0  # the thermostats were read and none was lowered
        source = ""
        if item is not None and item.saved_kwh is not None:
            source = style.texts["csv_saving_" + ("rough" if item.assumed else "hourly" if item.estimated else "measured")]
        values = [
            *(number(value, decimals) for value, decimals in zip(money, (3, 2, 2, 3, 2), strict=True)),
            source,
            number(price, 4) if item is not None else "",
            style.temperature(outdoor),
            style.temperature(record.get("indoor")),
            style.temperature(setpoint),
            style.difference(drop),
            style.flag(assumed) if setpoint is not None else "",
            style.difference(record.get("lowered")),
            # the mark is stored with the value (history.py, earlier.py): it is known on a day without a saving too
            style.flag(bool(record.get("estimated"))) if _finite(record.get("lowered"), float) is not None else "",
        ]
        if any(values):
            rows.append([day.isoformat(), *values])
    return rows


def night_rows(nights: list[dict[str, Any]], style: Style) -> list[list[str]]:
    """A row per recorded night, oldest first (nights.finish_night)."""
    rows = []
    for night in nights:
        predicted, valid = night.get("predicted"), night.get("valid")
        reason = night.get("reason")
        rows.append([
            str(night.get("date") or ""),
            *local_time(night.get("start")),
            *local_time(night.get("end")),
            # what the model foresaw for the plan: also empty without a setback in the plan, at a depth the model has not
            # worked out (it does in half degrees), and for a night whose times were changed while it ran
            style.difference(predicted.get("depth") if isinstance(predicted, dict) else None, 1),
            style.difference(night.get("depth"), 1),
            style.temperature(night.get("lowest")),
            style.difference(night.get("drop")),
            style.temperature(night.get("outdoor"), 1),
            *local_time(night.get("recovery_start")),
            *local_time(night.get("comfort_at")),
            style.flag(night.get("comfort_reached")),
            style.difference(night.get("return_rise"), 1),
            style.flag(valid),
            style.texts[f"csv_reason_{reason}"] if reason in NIGHT_REASONS else "",
        ])
    return rows


def csv_bytes(header: list[str], rows: list[list[str]], style: Style, texts: tuple[int, ...] = ()) -> bytes:
    """The file: UTF-8 with a byte order mark (a spreadsheet then reads the letters right), CRLF, one header row.

    texts: the columns that hold texts; the others are numbers, whose minus stays."""
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, delimiter=style.separator, lineterminator="\r\n")
    writer.writerow([safe_text(cell) for cell in header])
    writer.writerows([safe_text(cell) if index in texts else cell for index, cell in enumerate(row)] for row in rows)
    return buffer.getvalue().encode("utf-8-sig")


_DAY_TEXTS = tuple(DAY_COLUMNS.index(key) for key in ("day", "saving_source", "setpoint_assumed", "lowered_estimated"))
_NIGHT_TEXTS = tuple(
    index for index, key in enumerate(NIGHT_COLUMNS) if key not in ("planned", "depth", "lowest", "drop", "outdoor", "return_rise")
)


def _free_stamp(folder: str, prefix: str, now: datetime) -> str:
    """The time in the names of a new export; a second later while there is one with that time (blocking)."""
    while True:
        stamp = now.strftime("%Y%m%d_%H%M%S")
        if not any(os.path.exists(os.path.join(folder, f"{prefix}{stamp}_{kind}.csv")) for kind in (DAYS, NIGHTS)):
            return stamp
        now += timedelta(seconds=1)


def _write(folder: str, prefix: str, stamp: str, contents: dict[str, bytes]) -> None:
    """Write the files of one export, all or none, and remove the entry's oldest exports (blocking)."""
    paths = {os.path.join(folder, f"{prefix}{stamp}_{kind}.csv"): content for kind, content in contents.items()}
    written: list[str] = []  # by this call: a failure removes nothing else
    try:
        os.makedirs(folder, exist_ok=True)
        for path, content in paths.items():
            written.append(f"{path}.tmp")
            with open(f"{path}.tmp", "wb") as file:
                file.write(content)
        for path in paths:
            os.replace(f"{path}.tmp", path)
            written.append(path)
    except OSError:
        for left in written:
            with contextlib.suppress(OSError):
                os.remove(left)
        raise
    try:
        _prune(folder, prefix, stamp)
    except OSError as err:  # the new files are there: the old ones go at the next export
        _LOGGER.warning("Old Degree Dealer history files could not be removed from %s (%s)", HISTORY_DIR, type(err).__name__)


def _prune(folder: str, prefix: str, stamp: str) -> None:
    """Keep the newest exports of the entry (KEEP_FILES, with the one just written: stamp), and nothing half written."""
    own = [file for file in os.listdir(folder) if file.startswith(prefix)]
    stamps = {match.group(1) for file in own if (match := _NAME_RE.match(file))} - {stamp}
    kept = {stamp, *sorted(stamps, reverse=True)[: KEEP_FILES - 1]}
    for file in own:
        match = _NAME_RE.match(file.removesuffix(".tmp"))
        if match and (file.endswith(".tmp") or match.group(1) not in kept):
            os.remove(os.path.join(folder, file))


def _build(
    folder: str, prefix: str, now: datetime, language: str, currency: str, fahrenheit: bool,
    price: float, days: list[Day], records: list[dict[str, Any]], nights: list[dict[str, Any]],
) -> list[HistoryFile]:
    """Format and write the files of what there is; [] when there is nothing (blocking)."""
    from .dashboard import load_texts

    style, stamp = Style(load_texts(language), language == "en", currency, fahrenheit), _free_stamp(folder, prefix, now)
    contents, files = {}, []
    for kind, columns, rows, texts in (
        (DAYS, DAY_COLUMNS, day_rows(price, days, records, now.date(), style), _DAY_TEXTS),
        (NIGHTS, NIGHT_COLUMNS, night_rows(nights, style), _NIGHT_TEXTS),
    ):
        if rows:
            contents[kind] = csv_bytes([style.header(kind, column) for column in columns], rows, style, texts)
            files.append(HistoryFile(kind, f"{prefix}{stamp}_{kind}.csv", len(rows)))
    if contents:
        _write(folder, prefix, stamp, contents)
    return files


async def async_export_history(hass: HomeAssistant, coordinator: DegreeDealerCoordinator) -> list[HistoryFile]:
    """Write the CSV files; raises an error with a message when there is no history or it could not be written."""
    from .dashboard import dashboard_language

    entry_id = coordinator.entry.entry_id
    async with exporting(hass, _LOCKS, entry_id):
        now, (price, days) = dt_util.now(), coordinator.saving_days
        try:
            files = await hass.async_add_executor_job(
                _build,
                history_dir(hass),
                file_prefix(entry_id),
                now,
                dashboard_language(hass.config.language),
                hass.config.currency,
                hass.config.units.temperature_unit == UnitOfTemperature.FAHRENHEIT,
                price,
                list(days),
                # copies: the learning goes on in the event loop
                [dict(record) for record in coordinator.learner.days],
                [dict(night) for night in coordinator.learner.nights],
            )
        except OSError as err:
            _LOGGER.warning("The Degree Dealer history could not be written to %s (%s)", HISTORY_DIR, type(err).__name__)
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="export_failed") from err
    if not files:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="export_empty")
    _LOGGER.info("Degree Dealer history written to %s (%s files)", HISTORY_DIR, len(files))
    return files


async def async_notify_history(hass: HomeAssistant, coordinator: DegreeDealerCoordinator, files: list[HistoryFile]) -> None:
    """Notification with a download link per file (pressed without a session, by an automation, the files are named only)."""
    from .dashboard import dashboard_language, load_texts

    texts = await hass.async_add_executor_job(load_texts, dashboard_language(hass.config.language))
    links = [signed_link(hass, f"{VIEW_URL}/{file.name}") for file in files]
    lines = []
    for file, link in zip(files, links, strict=True):
        shown = f'<a href="{link}" target="_blank" download="{file.name}">⬇️ {file.name}</a>' if link else f"`{file.name}`"
        lines.append(f"- **{texts[f'export_{file.kind}']}** ({file.rows}): {shown}")
    # the texts say the links work for an hour (download.LINK_VALID)
    text = texts["export_ready" if all(links) else "export_ready_file"]
    persistent_notification.async_create(
        hass,
        text.format(files="\n".join(lines), folder=HISTORY_DIR),
        title=texts["export_title"],
        notification_id=f"{DOMAIN}_{coordinator.entry.entry_id}_history",
    )


async def async_remove_history_files(hass: HomeAssistant, entry_id: str) -> None:
    """The entry's exported history goes with the entry, as its debug files."""
    try:
        await async_remove_exports(hass, _LOCKS, entry_id, history_dir(hass), _NAME_RE)
    except OSError as err:
        _LOGGER.warning("The Degree Dealer history files could not all be removed from %s (%s)", HISTORY_DIR, type(err).__name__)


class HistoryDownloadView(FileDownloadView):
    """Download of a history file for an administrator (logged in, or the signed link of the notification)."""

    url = VIEW_URL + "/{name}"
    name = f"api:{DOMAIN}:history"
    pattern = _NAME_RE
    content_type = "text/csv; charset=utf-8"

    def folder(self, hass: HomeAssistant) -> str:
        return history_dir(hass)
