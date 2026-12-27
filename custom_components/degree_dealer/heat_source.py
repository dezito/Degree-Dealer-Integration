"""Pure logic of a room's extra heat source (an electric heater, a heat pump): when it is cheaper than the house's
own heating, when it may run, and what it has saved. heater_control.py reads and writes in Home Assistant.

Power prices are money per kWh of power; a heat source that gives `efficiency` kWh of heat per kWh of power is cheaper
when power / efficiency is below the heat price. A price that is missing, old or only a forecast is no price: the
source does not run on it.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta, tzinfo
import math
from typing import Any

from .control import _load, _parse

START_ABOVE = 0.1  # K above the target the room may be when the source starts: the radiators keep it there
STOP_ABOVE = 0.5  # K above the target a switched source stops at
STOP_ABOVE_OWN = 1.0  # K, for one with its own thermostat: it holds the target itself
MIN_RUN = timedelta(minutes=15)  # a price that turns does not stop it before this
BACKUP = 1.0  # K the radiators are set below the target while the source heats the room
WEAK_AFTER = timedelta(minutes=45)  # it has not kept the room warm by then: the radiators help
WEAK_BELOW = 0.7  # K below the target
HAND_PAUSE = timedelta(hours=1)  # switched off by hand: left alone at least this long
ANSWER_TRIES = 3
RETRY_BATTERY = timedelta(minutes=15)
START_BELOW_MAX = 0.3  # K below the highest room temperature before it starts
SAMPLE_MAX = timedelta(minutes=15)  # a longer gap is not counted as running
MONTHS_KEEP = 24

RUNNING = ("cheaper", "finishing")
REASONS = (
    *RUNNING, "too_expensive", "no_price", "warm_enough", "too_warm", "pause", "window", "no_temperature", "other_heat", "nobody_home",
    "summer", "room_off", "control_off", "option_off", "unavailable", "not_answering", "by_hand", "manual", "battery", "stopping",
)

# -- prices -----------------------------------------------------------------------------------

# no list named forecast: a predicted price never starts anything
LISTS = ("raw_today", "raw_tomorrow", "prices", "prices_today", "prices_tomorrow", "today", "tomorrow")
STARTS = ("start", "start_time", "startsAt", "hour", "time", "from")
VALUES = ("price", "value", "total")
MINOR = ("øre", "öre", "ore", "ct", "cent", "cents", "c", "¢", "p", "gr", "gr.", "snt")
# the currencies a sign can stand for; a unit of three letters is a currency's own code
SIGNS = {
    **dict.fromkeys(("kr", "kr.", "ore"), ("DKK", "NOK", "SEK", "ISK")), "øre": ("DKK", "NOK"), "öre": ("SEK",), "€": ("EUR",), "£": ("GBP",),
    "p": ("GBP",), "zł": ("PLN",), "gr": ("PLN",), "gr.": ("PLN",), "snt": ("EUR",), "₴": ("UAH",),
}


@dataclass(frozen=True, slots=True)
class Slot:
    start: datetime  # UTC
    end: datetime
    price: float  # money per kWh


def unit_factor(unit: Any, currency: str | None = None) -> float | None:
    """What a price in this unit is multiplied by to get money per kWh; None for a unit that is no price of energy,
    or one in another currency than the heat price's (Home Assistant's)."""
    if not isinstance(unit, str) or "/" not in unit:
        return None
    money, _, energy = unit.strip().partition("/")
    per = {"kwh": 1.0, "mwh": 0.001}.get(energy.strip().lower())
    money = money.strip()
    sign = money.lower()
    if currency:
        code = (money.upper(),) if len(money) == 3 and money.isascii() and money.isalpha() and sign not in MINOR else None
        meant = SIGNS.get(sign, code)
        if meant is not None and currency.upper() not in meant:
            return None
    return None if per is None else per * (0.01 if sign in MINOR else 1.0)


def number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _start(value: Any, tz: tzinfo, after: datetime | None = None) -> datetime | None:
    """A row's start in UTC. after: the row before; a time without an offset that comes twice when the clock is
    turned back is the later one the second time."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is not None:
        return value.astimezone(UTC)
    start = value.replace(tzinfo=tz).astimezone(UTC)
    if after is not None and start <= after < (again := value.replace(tzinfo=tz, fold=1).astimezone(UTC)):
        return again
    return start


def slots(rows: Iterable[tuple[Any, Any]], tz: tzinfo) -> list[Slot]:
    """(start, price) pairs as slots, oldest first. Each lasts to the next one, but not longer than the slots next to
    it, and at most an hour: a hole is no price."""
    known: dict[datetime, float] = {}
    before = None
    for at, value in rows:
        if (start := _start(at, tz, before)) is None:
            continue
        before = start
        if (price := number(value)) is not None:
            known[start] = price
    starts = sorted(known)
    hour = timedelta(hours=1)
    gaps = [later - earlier for earlier, later in zip(starts, starts[1:])]
    result = []
    for index, start in enumerate(starts):
        beside = [gap for gap in (gaps[index - 1 : index] + gaps[index + 1 : index + 2]) if gap <= hour]
        length = max(beside, default=hour)
        if index < len(gaps):
            length = min(gaps[index], length)
        result.append(Slot(start, start + length, known[start]))
    return result


def sensor_slots(attributes: dict[str, Any], factor: float, tz: tzinfo) -> list[Slot]:
    """The prices ahead in the attributes of a price sensor (Energi Data Service, Nord Pool, Strømligning and alike)."""
    rows = []
    # Strømligning and Nord Pool say when tomorrow's prices are not the real ones yet
    guessed = attributes.get("tomorrow_valid") is False or attributes.get("forecast_data") is True
    for key in LISTS:
        items = attributes.get(key)
        if guessed and "tomorrow" in key:
            continue
        for item in items if isinstance(items, (list, tuple)) else ():
            if not isinstance(item, dict) or item.get("forecast") is True:
                continue
            start = next((item[name] for name in STARTS if item.get(name) is not None), None)
            value = number(next((item[name] for name in VALUES if item.get(name) is not None), None))
            if value is not None:
                rows.append((start, value * factor))
    return slots(rows, tz)


def battmind_slots(rows: Any, tz: tzinfo) -> list[Slot]:
    """BattMind's price list (attribute price_chart): only real prices, never its forecast."""
    return slots(
        [(row.get("time"), row.get("buy") if row.get("forecast") is False else None) for row in rows if isinstance(row, dict)]
        if isinstance(rows, (list, tuple)) else [],
        tz,
    )


def price_at(known: list[Slot], now: datetime) -> float | None:
    return next((slot.price for slot in reversed(known) if slot.start <= now < slot.end), None)


def next_cheap(known: list[Slot], now: datetime, highest: float) -> tuple[datetime, datetime, float] | None:
    """The cheap time going on or the next one: start, end and its mean price."""
    run: list[Slot] = []
    for slot in known:
        if slot.end <= now:
            continue
        if slot.price <= highest and (not run or run[-1].end == slot.start):
            run.append(slot)
        elif run:
            break
        elif slot.price <= highest:
            run = [slot]
    if not run:
        return None
    hours = [(slot.end - max(slot.start, now)).total_seconds() for slot in run]
    return run[0].start, run[-1].end, sum(slot.price * part for slot, part in zip(run, hours)) / sum(hours)


def highest_price(heat_price: float, efficiency: float, margin: float) -> float:
    """The power price up to which the source is cheaper by the margin (%)."""
    return heat_price * efficiency * (1 - margin / 100)


# -- running ----------------------------------------------------------------------------------


@dataclass
class HeaterState:
    """One room's extra heat source (stored)."""

    entity_id: str | None = None
    # Degree Dealer has switched it on, and has not seen it off since
    on: bool = False
    since: str | None = None
    seen: bool = False  # it has shown that it runs
    stopping: bool = False
    tries: int = 0
    rest_until: str | None = None
    rest_reason: str = "pause"
    weak: bool = False
    setpoint: float | None = None  # sent to one with its own thermostat
    reason: str = "control_off"
    # what it has used and saved: the last reading, and the price then
    price: float | None = None
    counted_at: str | None = None
    meter: float | None = None
    estimated: bool = False
    # month -> [kWh of power, kWh of heat, cost, saved]
    months: dict[str, list[float]] = field(default_factory=dict)
    total: list[float] = field(default_factory=lambda: [0.0, 0.0, 0.0, 0.0])

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Any) -> HeaterState:
        state: HeaterState = _load(cls, data)

        def row(value: Any) -> bool:
            return isinstance(value, list) and len(value) == 4 and all(number(item) is not None for item in value)

        state.months = {key: value for key, value in state.months.items() if row(value)} if isinstance(state.months, dict) else {}
        if not row(state.total):
            state.total = [0.0, 0.0, 0.0, 0.0]
        return state

    @property
    def heating(self) -> bool:
        return self.on and not self.stopping


@dataclass(frozen=True, slots=True)
class Conditions:
    """What a decision is made from."""

    running: bool | None  # what the source shows; None: it does not answer
    own_thermostat: bool
    blocked: str | None  # a reason from outside the room's temperature and the price (an open window, ...)
    temperature: float | None
    target: float
    max_temperature: float
    price: float | None
    highest: float
    run: timedelta  # the longest run, 0: no limit
    pause: timedelta


def note_state(state: HeaterState, now: datetime, running: bool | None, pause: timedelta) -> None:
    """What the source shows since the last decision: it took the command, or somebody switched it by hand."""
    if running and not state.on and state.rest_reason == "not_answering" and (until := _parse(state.rest_until)) is not None and now < until:
        state.on = state.stopping = True  # it took the command after all, long after it was given up
        state.rest_reason = "pause"  # once: the next time it is somebody else
    if running is None or not state.on:
        return
    if running:
        state.seen = True
        if not state.stopping:
            state.tries = 0
        return
    if state.stopping:
        _ended(state)
    elif state.seen:
        _ended(state)
        rest(state, now, max(pause, HAND_PAUSE), "by_hand")
    elif state.tries >= ANSWER_TRIES:
        _ended(state)
        rest(state, now, HAND_PAUSE, "not_answering")


def let_go(state: HeaterState) -> None:
    """It is no longer Degree Dealer's: it is off, or somebody has set it to something else."""
    _ended(state)


def _ended(state: HeaterState) -> None:
    state.on = state.seen = state.stopping = state.weak = False
    state.since = state.counted_at = state.setpoint = None
    state.meter, state.tries = None, 0


def rest(state: HeaterState, now: datetime, time: timedelta, reason: str) -> None:
    state.rest_until, state.rest_reason = (now + time).isoformat(), reason


def judge(state: HeaterState, now: datetime, is_: Conditions) -> str:
    """Why the source should run (RUNNING) or not."""
    if is_.running is None:
        return "unavailable"
    if is_.running and not state.on:
        return "manual"  # switched on by somebody: theirs
    if is_.blocked is not None:
        return is_.blocked
    if is_.temperature is None:
        return "no_temperature"
    if is_.temperature >= is_.max_temperature:
        return "too_warm"
    heating = state.heating
    above = (STOP_ABOVE_OWN if is_.own_thermostat else STOP_ABOVE) if heating else START_ABOVE
    if is_.temperature >= is_.target + above:
        return "warm_enough"
    if not heating and is_.temperature > is_.max_temperature - START_BELOW_MAX:
        return "too_warm"  # room to run in: not on and off at the limit
    since = _parse(state.since) if heating else None
    if since is not None and not is_.own_thermostat and is_.run > timedelta() and now - since >= is_.run:
        rest(state, now, is_.pause, "pause")
    until = _parse(state.rest_until)
    if until is not None and now < until:
        return state.rest_reason
    if is_.price is None:
        return "no_price"
    if is_.price <= is_.highest:
        return "cheaper"
    return "finishing" if since is not None and now - since < MIN_RUN else "too_expensive"


def decide(state: HeaterState, now: datetime, is_: Conditions) -> str | None:
    """Move the state on; "on" or "off" when that has to be sent now (again, until the source shows it)."""
    note_state(state, now, is_.running, is_.pause)
    state.reason = judge(state, now, is_)
    if state.reason in RUNNING:
        if state.stopping:
            state.stopping, state.tries = False, 0  # still on
        if not state.on:
            _ended(state)
            state.on, state.since, state.tries = True, now.isoformat(), 1
            return "on"
        if not is_.running:
            state.tries += 1
            return "on"
        since = _parse(state.since)
        if since is not None and now - since >= WEAK_AFTER and is_.temperature is not None and is_.temperature < is_.target - WEAK_BELOW:
            state.weak = True
        return None
    return stop(state, is_.running)


def stop(state: HeaterState, running: bool | None) -> str | None:
    """Stop what Degree Dealer has switched on; sent again until the source shows it is off."""
    if not state.on:
        return None
    if not state.stopping:
        state.stopping, state.tries = True, 0
    if running is None:
        return None  # when it answers again
    state.tries += 1
    return "off"


def stuck_on(state: HeaterState) -> bool:
    return state.stopping and state.tries > ANSWER_TRIES


def hold_back(state: HeaterState) -> float:
    """How far below the target the radiators are set: the source heats the room, they take over if it does not."""
    return BACKUP if state.heating and state.seen and not state.weak else 0.0


# -- what it has saved ------------------------------------------------------------------------


def count(
    state: HeaterState,
    now: datetime,
    running: bool | None,
    price: float | None,
    heat_price: float,
    efficiency: float,
    power: float,
    meter: float | None,
    meter_is_power: bool,
) -> None:
    """Add what the source used since the last time, while Degree Dealer had it on.

    price: now (the time since is counted at the price it began with). power: kW it is said to use, without a meter.
    meter: kWh (rising) or, with meter_is_power, kW. What is not known is not counted."""
    last, before = _parse(state.counted_at), state.meter
    if not state.on or not running:
        state.counted_at, state.meter = None, None
        return
    state.counted_at, state.meter = now.isoformat(), None if meter_is_power else meter
    paid, state.price = state.price, price
    if last is None or paid is None or not timedelta() < now - last <= SAMPLE_MAX:
        return
    hours = (now - last).total_seconds() / 3600
    estimated = False
    if meter_is_power and meter is not None:
        used = max(meter, 0.0) * hours
    elif meter is not None and before is not None:
        used = meter - before
        if not 0 <= used <= 20 * hours:
            return  # another meter, or one that started over
    elif meter is None and power > 0:
        used, estimated = power * hours, True
    else:
        return
    state.estimated = state.estimated or estimated
    heat = used * efficiency
    row = [used, heat, used * paid, heat * heat_price - used * paid]
    month = now.strftime("%Y-%m")
    state.total = [round(old + new, 5) for old, new in zip(state.total, row)]
    state.months[month] = [round(old + new, 5) for old, new in zip(state.months.get(month, [0.0] * 4), row)]
    state.months = dict(sorted(state.months.items())[-MONTHS_KEEP:])
