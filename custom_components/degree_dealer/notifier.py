"""Messages to a phone: what is wrong with the heating, a window left open, and a weekly report.

Nothing is sent until a receiver is chosen. A fault is sent once, and again only after it has been gone for a
while; what was sent is stored, so a restart does not send it again.
"""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import CONF_HEAT_PRICE, CONF_METER_LAG, CONF_NOTIFY, CONF_NOTIFY_PROBLEMS, CONF_WEEKLY_REPORT, DOMAIN, ROOM_AREA, SAVE_DELAY

if TYPE_CHECKING:
    from .coordinator import DegreeDealerCoordinator, DegreeDealerData, RoomReading

_LOGGER = logging.getLogger(__name__)

NOTIFY = "notify"
SEND = "send_message"
CALL_TIMEOUT = 30  # seconds
LASTING = timedelta(minutes=10)  # a fault must last this long
WINDOW_LONG = timedelta(minutes=30)
WINDOW_MILD = 15.0  # °C outdoors: an open window costs no heat
GONE = {"window": timedelta(hours=1)}  # a fault back after this long is a new one
GONE_DEFAULT = timedelta(days=1)
RETRY = timedelta(minutes=30)
REPORT_WEEKDAY, REPORT_HOUR = 6, 18  # Sunday evening
WEEK = 7


def notify_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    return Store(hass, 1, f"{DOMAIN}.{entry_id}.notify")


def notify_targets(hass: HomeAssistant) -> set[str]:
    """The notify entities, and the actions of integrations without them (notify.mobile_app_phone)."""
    actions = {f"{NOTIFY}.{name}" for name in hass.services.async_services_for_domain(NOTIFY) if name not in (SEND, NOTIFY)}
    return actions | set(hass.states.async_entity_ids(NOTIFY))


class Notices:
    """Which faults to tell about: each once, after it has lasted (pure)."""

    def __init__(self, stored: Any = None) -> None:
        # key -> [first seen, last seen, sent]
        self.known: dict[str, list[Any]] = {}
        for key, item in (stored.items() if isinstance(stored, dict) else ()):
            if isinstance(item, list) and len(item) == 3 and all(isinstance(at, str) and dt_util.parse_datetime(at) for at in item[:2]):
                self.known[key] = [*item[:2], bool(item[2])]

    def update(self, now: datetime, found: set[str]) -> list[str]:
        """The faults to send now. mark() them once they are sent."""
        for key in found:
            self.known.setdefault(key, [now.isoformat(), now.isoformat(), False])[1] = now.isoformat()
        for key, (_, seen, sent) in list(self.known.items()):
            wait = GONE.get(key.partition(":")[0], GONE_DEFAULT) if sent else timedelta(0)
            if key not in found and now - datetime.fromisoformat(seen) >= wait:
                del self.known[key]
        return sorted(key for key in found if not self.known[key][2] and now - datetime.fromisoformat(self.known[key][0]) >= LASTING)

    def mark(self, keys: list[str]) -> None:
        for key in keys:
            if key in self.known:
                self.known[key][2] = True


def week_of_heat(days: list[tuple[date, float, float]], end: date) -> tuple[int, float, float] | None:
    """The days with a measurement in the week before end, their kWh and degree days (K x days)."""
    week = [(kwh, max(difference, 0.0)) for day, difference, kwh in days if end - timedelta(days=WEEK) <= day < end]
    return (len(week), sum(item[0] for item in week), sum(item[1] for item in week)) if week else None


def week_of_nights(nights: list[dict[str, Any]], end: date) -> tuple[int, float]:
    """The nights of the week before end with a measured setback, and the kWh they saved by the house's model."""
    count, saved = 0, 0.0
    for night in nights:
        measured, predicted = night.get("measured"), night.get("predicted")
        try:
            day = date.fromisoformat(str(night.get("date")))
            kwh = float(predicted["ua"]) * float(measured["kelvin_hours"]) / 1000  # type: ignore[index]
        except (KeyError, TypeError, ValueError):
            continue
        if night.get("valid") and end - timedelta(days=WEEK) <= day < end:
            count, saved = count + 1, saved + max(kwh, 0.0)
    return count, saved


class Notifier:
    def __init__(self, hass: HomeAssistant, coordinator: DegreeDealerCoordinator) -> None:
        self.hass, self.coordinator = hass, coordinator
        self._store = notify_store(hass, coordinator.entry.entry_id)
        self.notices = Notices()
        self.reported: str | None = None  # the day of the last weekly report
        self._windows: dict[str, datetime] = {}
        self._failed_at: datetime | None = None
        self._lock = asyncio.Lock()
        self._texts: dict[str, str] | None = None
        self._language: str | None = None

    async def async_load(self) -> None:
        data = await self._store.async_load()
        if isinstance(data, dict):
            self.notices = Notices(data.get("notices"))
            self.reported = data.get("reported")

    async def async_save(self) -> None:
        await self._store.async_save(self._to_dict())

    def _to_dict(self) -> dict[str, Any]:
        return {"notices": self.notices.known, "reported": self.reported}

    async def _async_texts(self) -> dict[str, str]:
        from .dashboard import dashboard_language, load_texts

        language = dashboard_language(self.hass.config.language)
        if self._texts is None or language != self._language:
            self._texts = await self.hass.async_add_executor_job(load_texts, language)
            self._language = language
        return self._texts

    async def async_update(
        self, now: datetime, data: DegreeDealerData, readings: list[tuple[dict[str, Any], RoomReading]]
    ) -> None:
        """After each calculation, in the background: a phone service that hangs must not stop the control."""
        if self._lock.locked():
            return
        async with self._lock:
            options = self.coordinator.options
            target = options.get(CONF_NOTIFY)
            texts = await self._async_texts()
            faults = self._faults(now, data, readings, texts)
            due = self.notices.update(now, set(faults))
            wait = self._failed_at is not None and now - self._failed_at < RETRY
            if target and not wait:
                if due and options[CONF_NOTIFY_PROBLEMS]:
                    if await self._async_send(target, texts["message_title"], "\n".join(faults[key] for key in due), now):
                        self.notices.mark(due)
                        await self.async_save()
                if self._report_due(now) and options[CONF_WEEKLY_REPORT] and self._failed_at is None:
                    if await self._async_send(target, texts["report_title"], self._report(now, data, texts, len(faults)), now):
                        self.reported = now.date().isoformat()
                        await self.async_save()
            self._store.async_delay_save(self._to_dict, SAVE_DELAY)

    def _faults(
        self, now: datetime, data: DegreeDealerData, readings: list[tuple[dict[str, Any], RoomReading]], texts: dict[str, str]
    ) -> dict[str, str]:
        faults = {}
        for item in data.problems:
            text = texts[f"problem_{item['kind']}"]
            if item.get("percent") is not None:
                text = f"{text} ({item['percent']} %)"
            faults[f"{item['kind']}:{item['area_id']}:{item['entity_id'] or ''}"] = f"{item['room']}: {text}"
        for entity_id in self.coordinator.control.rejecting():
            state = self.hass.states.get(entity_id)
            faults[f"rejecting::{entity_id}"] = f"{state.name if state is not None else entity_id}: {texts['problem_rejecting']}"
        for room, reading in readings:
            area_id = room[ROOM_AREA]
            if not reading.window_open:
                self._windows.pop(area_id, None)
                continue
            since = self._windows.setdefault(area_id, now)
            if now - since >= WINDOW_LONG and (data.outdoor is None or data.outdoor < WINDOW_MILD):
                faults[f"window:{area_id}"] = f"{reading.name}: {texts['message_window']}"
        return faults

    def _report_due(self, now: datetime) -> bool:
        return now.weekday() == REPORT_WEEKDAY and now.hour >= REPORT_HOUR and self.reported != now.date().isoformat()

    def _report(self, now: datetime, data: DegreeDealerData, texts: dict[str, str], faults: int) -> str:
        options, learner = self.coordinator.options, self.coordinator.learner
        lag = int(options[CONF_METER_LAG])
        days = learner.heat_loss_days(lag)
        # up to and with yesterday, or the last day a late meter has
        end = now.date() - timedelta(days=lag)
        lines = []
        this, before = week_of_heat(days, end), week_of_heat(days, end - timedelta(days=WEEK))
        if this is None:
            lines.append(texts["report_no_heat"])
        else:
            lines.append(texts["report_heat"].format(kwh=round(this[1]), days=this[0]))
            if before is not None and min(this[2], before[2]) > 0 and before[1] > 0:
                change = round(100 * ((this[1] / this[2]) / (before[1] / before[2]) - 1))
                lines.append(texts["report_change"].format(percent=f"{change:+d}"))
        nights, saved = week_of_nights(learner.nights, now.date() + timedelta(days=1))
        if nights:
            money = round(saved * float(options[CONF_HEAT_PRICE]), 2)
            lines.append(texts["report_saved"].format(kwh=round(saved, 1), money=f"{money:g} {self.hass.config.currency}", nights=nights))
        lines.append(texts["report_faults"].format(count=faults) if faults else texts["report_no_faults"])
        if data.suggestions:
            lines.append(texts["report_suggestions"].format(count=len(data.suggestions)))
        return "\n".join(lines)

    async def _async_send(self, target: str, title: str, message: str, now: datetime) -> bool:
        domain, _, name = target.partition(".")
        call: dict[str, Any] = {"title": title, "message": message}
        if self.hass.states.get(target) is not None:
            name, call[ATTR_ENTITY_ID] = SEND, target
        try:
            if domain != NOTIFY:
                raise ValueError("not a notify entity or action")
            async with asyncio.timeout(CALL_TIMEOUT):
                await self.hass.services.async_call(NOTIFY, name, call, blocking=True)
        except Exception as err:  # noqa: BLE001 - a phone that cannot be reached must not stop anything else
            # without the receiver and the text: they name people and rooms
            _LOGGER.warning("Could not send a message to the chosen receiver: %s", type(err).__name__)
            self._failed_at = now
            return False
        self._failed_at = None
        return True
