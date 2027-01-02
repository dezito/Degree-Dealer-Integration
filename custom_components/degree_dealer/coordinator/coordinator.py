"""The coordinator: storage, the update every 5 minutes, the replay of the history and the calculation."""
from __future__ import annotations

from datetime import date, datetime, timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from ..const import (
    CONF_CONTROL_MODE,
    CONF_EXPECTED_RETURN,
    CONF_HEAT_ENERGY,
    CONF_HEAT_SOURCE,
    CONF_MANUAL_UA,
    CONF_METER_LAG,
    CONF_SURFACE_FACTOR,
    CONF_RECOVERY_RETURN_RISE,
    CONF_RETURN_LIMIT,
    CONF_RETURN_LIMIT_MAX,
    CONF_RETURN_LIMIT_MIN,
    CONF_RETURN_PENALTY,
    CONF_ROOMS,
    CONF_SETPOINT_MARGIN,
    CONF_SUPPLY_MAX,
    CONF_SUPPLY_MIN,
    CONF_SUPPLY_REFERENCE,
    CONF_TARGET_RETURN,
    CONF_RETURN_TARIFF,
    CONF_SUMMER_STOP,
    CONF_SUMMER_TEMPERATURE,
    CONTROL_RETURN,
    CONTROL_SUPPLY,
    SOURCE_DISTRICT,
    SOURCE_SETTINGS,
    CONF_HEAT_PER_UNIT,
    heat_per_unit,
    heat_price,
    source_options,
    DEFAULT_HEAT_UP_RATE,
    DOMAIN,
    OCCUPIED_MINUTES,
    REPLAY_AGAIN_MAX_DAYS,
    ROOM_AREA,
    ROOM_CLIMATES,
    ROOM_EXCLUDE,
    ROOM_MOTION,
    ROOM_TEMPERATURES,
    SAVE_DELAY,
    STORAGE_VERSION,
    UPDATE_INTERVAL,
    default_options,
    night_times,
)
from .. import comfort as comfort_measure
from ..health import airing, learning_state, parse, uses_more
from ..open_window import OpenWindow
from ..controller import ThermostatController, controlled_rooms
from ..control import ARRIVAL_GRACE, MODE_HOLIDAY
from ..llm_state import ChangeState
try:  # the AI tools never stop the coordinator: a failed import is logged, and no snapshot is published
    from ..llm_tools import build_snapshot as _build_llm_snapshot
except Exception:  # noqa: BLE001
    logging.getLogger(__name__).exception("Could not import the Degree Dealer AI tools")
    _build_llm_snapshot = None
from ..notifier import Notifier
from ..weekly import house_plan
from ..learning import HouseLearner
from ..mould import MEAN_HOURS as HUMIDITY_MEAN_HOURS, room_mould
from ..savings import FROST_MAX, Day
from ..suggestions import build as build_suggestions, heating_needed as suggestion_heating
from ..meters import plausible_temperature
from ..model import (
    ReturnTariff,
    RoomDemand,
    advise_return_limit,
    advise_supply,
    energy_check,
    fit_heat_loss,
    fit_heat_loss_sun,
    heat_by_month,
    in_window,
    next_window,
)
from ..nights import PLAN_FIELDS, two_stage_in_use, learnt_heat_up, learnt_return_rise, merge_nights, model_check
from .models import DegreeDealerData, HumidRoom, RoomStatus, Snapshot, _round
from .night_plan import CoordinatorNightPlan, _heats_after
from .data import CoordinatorData, _celsius, _mean, _sun_source
from .savings import CoordinatorSavings
from .problems import CoordinatorProblems

_LOGGER = logging.getLogger(__name__)

# the sun's check must reach the newest days the heat loss fit has: a weather entity without cloud
# cover for longer leaves the heat loss coefficient to the fit without the sun
SUN_CHECK_MAX_LAG = timedelta(days=7)


def _sun_proven(check: dict[str, Any] | None) -> bool:
    """The energy check found the fit with the sun better on recent days (model.energy_check)."""
    sun = check.get("sun") if check else None
    if not sun or sun.get("better") is not True:
        return False
    try:
        return date.fromisoformat(sun["last_day"]) >= date.fromisoformat(check["last_day"]) - SUN_CHECK_MAX_LAG
    except (KeyError, TypeError, ValueError):
        return False


class DegreeDealerCoordinator(
    CoordinatorData, CoordinatorNightPlan, CoordinatorSavings, CoordinatorProblems,
    DataUpdateCoordinator[DegreeDealerData],
):
    """One Degree Dealer instance (one heating plant)."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, _LOGGER, name=DOMAIN, update_interval=UPDATE_INTERVAL, config_entry=entry)
        self.entry = entry
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}")
        self.learner = HouseLearner()
        self.control = ThermostatController(hass, self)
        self.notifier = Notifier(hass, self)
        # the options the entry was set up with (__init__._async_options_changed)
        self.loaded_options = self.options
        self._snapshot: Snapshot | None = None
        # since when each thermostat has not answered
        self._offline_since: dict[str, datetime] = {}
        # the rooms with an open window (open_window.py)
        self._open_windows: dict[str, OpenWindow] = {}
        self._usual_known: Any = None  # what _usual_days was worked out from
        self._usual_days: dict[tuple[date, float], dict[str, float] | None] = {}
        # the heat price and every metered day data.savings is made from, unrounded (history_export.py); not in the
        # data: up to three years of days, which the diagnostics would copy
        self.saving_days: tuple[float, list[Day]] = (0.0, [])
        # while history is replayed into a new learner, the live samples are not learnt
        self.history_running = False
        # house sensor repairs (_update_house_sensor_issues), memory only: a temperature's wait (kind -> entity, UTC start)
        self._house_sensor_waits: dict[str, tuple[str, datetime]] = {}
        # the room temperature sensors' waits (room:entity -> UTC start), memory only
        self._room_sensor_waits: dict[str, datetime] = {}
        # the previous house sensor update of this run, and the seconds a fault was seen in this run (kind -> seconds)
        self._house_sensor_last: datetime | None = None
        self._house_sensor_seen: dict[str, float] = {}
        # the meter's daily energy statistic was read (when it was, and whether it exists)
        self._statistic_read_at: datetime | None = None
        self.statistic_available = False
        # the weather entity's hourly forecast: which entity, when it was asked and when it answered
        self._forecast_entity: str | None = None
        self._forecast: list[tuple[datetime, float]] = []
        self._forecast_read_at: datetime | None = None
        self._forecast_at: datetime | None = None
        # the energy check is worked out again only when the days it is made from change
        self._energy_check_days: tuple[tuple[Any, ...], tuple[Any, ...]] | None = None
        self._energy_check_wanted: tuple[tuple[Any, ...], tuple[Any, ...]] | None = None
        self._energy_check: dict[str, Any] | None = None
        self._clear_days: dict[tuple[date, float, float], float] = {}
        self._sun_kinds: dict[str, str] = {}
        # whether a cold spell is on (cold.py); in memory, so a restart starts without it
        self._cold_on = False
        # the AI lookup tools' snapshot (llm_tools.build_snapshot), published with each listener update, and when
        # the data it is made from was calculated
        self.llm_snapshot: dict[str, Any] | None = None
        self.llm_calculated_at: datetime | None = None  # when the data was worked out
        self.llm_control_at: datetime | None = None  # when the thermostat control last finished its update
        self._llm_warned = False
        # the AI change tools' pending codes, rate limit and change log (in memory: a reload drops them)
        self.llm_control = ChangeState()

    @property
    def options(self) -> dict[str, Any]:
        return source_options({**default_options(), **self.entry.data, **self.entry.options})

    @property
    def per_unit(self) -> float | None:
        """The kWh of heat from a unit on the meter (meters.energy_factor), None for district heating and until entered."""
        options = self.options
        return None if options[CONF_HEAT_SOURCE] == SOURCE_DISTRICT or not options.get(CONF_HEAT_PER_UNIT) else heat_per_unit(options)

    async def async_load(self) -> None:
        if data := await self._store.async_load():
            self.learner = HouseLearner.from_dict(data)
        self.learner.use_meter_factor(heat_per_unit(self.options), self.options.get(CONF_HEAT_ENERGY))
        await self.control.async_load()
        await self.notifier.async_load()

    async def async_save(self) -> None:
        await self._store.async_save(self.learner.to_dict())

    async def async_remove_store(self) -> None:
        await self._store.async_remove()

    async def _async_update_data(self) -> DegreeDealerData:
        try:
            return await self._async_update_all()
        except Exception:
            await self.control.async_fail_safe()
            raise

    async def _async_update_all(self) -> DegreeDealerData:
        now = dt_util.now()
        options = self.options
        self.note_unit()
        await self._async_read_statistic(now)
        await self._async_read_forecast(now)
        # before the calculation, so the heat loss coefficient is chosen on a check of its own days
        await self._async_energy_check(self._heat_loss_input(self.learner))
        recorded = self._last_night_start()
        data = self.calculate(now)
        if self.learner.exploring and self._last_night_start() != recorded and self._tests_done(data, now):
            self._end_tests(data)
        # a day closed by this update's sample: shown now, chosen on at the next update
        if self._energy_check_wanted is not None and await self._async_energy_check(self._energy_check_wanted):
            data.energy_check = self._energy_check
        if self._snapshot is not None:
            try:
                await self.control.async_update(now, data, self._snapshot.rooms)
                self.llm_control_at = now
            except Exception:  # noqa: BLE001 - a failing control must not stop the measuring and the advice
                _LOGGER.exception("Controlling the thermostats failed")
                await self.control.async_fail_safe()
        self._store.async_delay_save(self.learner.to_dict, SAVE_DELAY)
        self._update_issues(data)
        try:
            self._update_house_sensor_issues(now)
        except Exception:  # noqa: BLE001 - an information-only repair must not stop the update or the control
            _LOGGER.exception("Checking the house sensors failed")
        if self.options != options:
            # a setting changed while the thermostats were written
            data = self.calculate(dt_util.now(), learn=False)
        if self._snapshot is not None and self.control.ready:
            self.entry.async_create_background_task(
                self.hass, self.notifier.async_update(now, data), "degree_dealer messages"
            )
        self.llm_calculated_at = now
        return data

    @callback
    def async_update_listeners(self) -> None:
        """Publish the AI tools' snapshot before the listeners are told (no I/O: only what is already worked out)."""
        self._publish_llm_snapshot()
        super().async_update_listeners()

    def _publish_llm_snapshot(self) -> None:
        now = dt_util.now()
        if _build_llm_snapshot is None:
            self.llm_snapshot = None
            return
        try:
            self.llm_snapshot = _build_llm_snapshot(
                self, self.data, now, self.llm_calculated_at, self.llm_control_at, self._llm_holiday_ending(now)
            )
        except Exception:  # noqa: BLE001 - the coordinator carries on without the AI tools' snapshot
            self.llm_snapshot = None
            if not self._llm_warned:
                self._llm_warned = True
                _LOGGER.warning("Could not publish the Degree Dealer AI tools' snapshot", exc_info=True)
            else:
                _LOGGER.debug("Could not publish the Degree Dealer AI tools' snapshot", exc_info=True)

    def _llm_holiday_ending(self, now: datetime) -> datetime | None:
        """The holiday's real end while the controller has ended the holiday early. It sets home_until to the end plus
        ARRIVAL_GRACE (controller._update_holiday), so the end is home_until less that grace. None when there is no
        such end any more: it has passed, or the holiday was cancelled by hand (that clears home_until)."""
        control = self.control
        if control.mode == MODE_HOLIDAY or control.home_until is None:
            return None
        end = control.home_until - ARRIVAL_GRACE
        return end if now < end else None

    def _heat_loss_input(self, learner: HouseLearner) -> tuple[tuple[Any, ...], tuple[Any, ...]]:
        """The days of the heat loss fit, without and with the sun (of the source chosen now)."""
        lag = int(self.options[CONF_METER_LAG])
        return tuple(learner.heat_loss_days(lag)), tuple(learner.heat_loss_sun_days(lag, _sun_source(self.options)))

    async def _async_energy_check(self, wanted: tuple[tuple[Any, ...], tuple[Any, ...]]) -> bool:
        """Check the heat loss fits against the meter (model.energy_check) when their days changed."""
        if wanted == self._energy_check_days:
            return False
        # up to 30 fits of up to three years of days, with and without the sun: not in the event loop
        self._energy_check_days = wanted
        days, sun_days = wanted
        try:
            self._energy_check = await self.hass.async_add_executor_job(energy_check, list(days), list(sun_days))
        except Exception:  # noqa: BLE001 - a check in shadow mode must not stop the advice
            _LOGGER.warning("Could not check the heat loss fit against the meter", exc_info=True)
            self._energy_check = None
        return True

    def history_replay_pending(self) -> bool:
        """Whether this start has to learn from the recorder: the first one, or one after a replay that did not finish.

        "running" is saved while the replay runs (with the delay of the store, and when the entry unloads), so one found at
        start was cut short by a restart or a reload; "failed" and "no_recorder" (the recorder was not ready yet) can pass on the next start. Only a
        finished replay ("done") is never repeated by itself, and an unfinished one only while little has been learnt
        in total (fewer than REPLAY_AGAIN_MAX_DAYS days): the replay replaces what was learnt. The button starts it by hand at any time.
        """
        history = self.learner.history
        if isinstance(history, dict) and history.get("status") == "done":
            return False
        # a first start has learnt no days; a status that is damaged or missing with days learnt is not replayed over them
        return len(self.learner.days) < REPLAY_AGAIN_MAX_DAYS

    def settle_interrupted_history(self) -> None:
        """A stored "running" at start, with no replay that will run: it was cut short and would show "learning" for ever."""
        history = self.learner.history
        if isinstance(history, dict) and history.get("status") == "running" and not self.history_running:
            _LOGGER.warning("The last replay of the history did not finish and is not started again by itself: press Learn from history to run it")
            self.learner.history = {"status": "failed", "learnt_at": dt_util.now().isoformat()}

    async def async_learn_from_history(self) -> None:
        """Start over from everything the recorder has (runs in the background)."""
        from ..history import async_learn_from_history  # recorder is only imported when used

        if self.history_running:
            return
        self.history_running = True
        self.learner.history = {"status": "running", "started_at": dt_util.now().isoformat()}
        self.async_update_listeners()
        try:
            learner = await async_learn_from_history(self.hass, self)
            if (learner.history or {}).get("status") == "no_recorder":
                # nothing was replayed (the learner is empty): what the live learner has learnt stays
                self.learner.history = learner.history
            else:
                # not learnt: the switch and tonight's plan as they are now (they can change meanwhile)
                learner.exploring, learner.night_plan = self.learner.exploring, self.learner.night_plan
                learner.heat_after_plan = self.learner.heat_after_plan
                # the units are noted live only (the replay read the states with them)
                learner.unit_changes, learner.unit_seen_at = self.learner.unit_changes, self.learner.unit_seen_at
                # a level held over a holiday longer than the recorder keeps is not in the history
                now = dt_util.now()
                levelled = {
                    room[ROOM_AREA]
                    for room in self.options[CONF_ROOMS]
                    if not room.get(ROOM_CLIMATES)
                    or ((known := self.learner.rooms.get(room[ROOM_AREA])) is not None and known.kept_unheated(now))
                }
                learner.keep_levels(self.learner, now, levelled)
                # a contact that does not answer now: its last state is the live one's
                learner.openings = self.learner.openings
                # heat-ups older than the recorder's history
                for area_id, known in self.learner.rooms.items():
                    # which thermostats sit at a radiator; what they usually read above the room is learnt again
                    learner.room(area_id).valve = {"near": list(known.valve.get("near") or [])}
                    replayed = learner.room(area_id).heat_ups
                    first = replayed[0][0] if replayed else None
                    learner.room(area_id).heat_ups = [
                        entry for entry in known.heat_ups if first is None or parse(entry[0]) < parse(first)  # type: ignore[operator]
                    ] + replayed
                # nights the live learner finished meanwhile keep their verdict
                learner.nights = merge_nights(self.learner.nights, learner.nights)
                # the night being recorded keeps the plan it had (the plan is gone after the night)
                live = self.learner.night
                if learner.night and any(night.get("start") == learner.night.get("start") for night in learner.nights):
                    learner.night = None  # finished live while the replay ran
                elif live and learner.night is None:
                    learner.night = live  # the replay could not start a record of it
                elif live and learner.night and live.get("start") == learner.night.get("start"):
                    for key in PLAN_FIELDS:
                        learner.night[key] = live.get(key)
                # the long-term statistics have no sun: a day the recorder no longer has keeps the sun
                # the live learner measured (a replayed day judges its own sun)
                live_sun = {day["date"]: day for day in self.learner.days if "sun" in day and day.get("sun_source")}
                for day in learner.days:
                    if day.get("source") == "statistics" and "sun" not in day and (measured := live_sun.get(day["date"])):
                        day["sun"], day["sun_source"] = measured["sun"], measured["sun_source"]
                # nor do they say when an extra heat source ran
                heated = {day["date"]: day["heater"] for day in self.learner.days if day.get("heater") is not None}
                for day in learner.days:
                    if day["date"] in heated:
                        day["heater"] = max(day.get("heater") or 0.0, heated[day["date"]])
                learner.keep_lowering(self.learner)
                learner.keep_comfort(self.learner)
                # the meter's observed fault time is not in the history
                learner.house_sensor_gone = self.learner.house_sensor_gone
                self.learner = learner
        except Exception:  # noqa: BLE001 - a failing history must not break live learning
            _LOGGER.exception("Learning from the history failed")
            self.learner.history = {"status": "failed", "learnt_at": dt_util.now().isoformat()}
        finally:
            self.history_running = False
        await self.async_save()
        await self.async_refresh()

    async def async_apply_settings(self) -> None:
        """Work everything out again with a setting changed on the dashboard, without a learning sample.
        A night already fixed keeps its plan; new times of the night move its heat-up (_plan_night)."""
        if self.data is None:
            return
        now = dt_util.now()
        self.data = self.calculate(now, learn=False)
        self.llm_calculated_at = now
        self.async_update_listeners()  # the new value at once: the thermostats can take a while
        if self._snapshot is not None:
            await self.control.async_update(now, self.data, self._snapshot.rooms)
            self.llm_control_at = now
        self.async_update_listeners()

    # -- calculation ------------------------------------------------------------------

    def calculate(self, now: datetime, learn: bool = True) -> DegreeDealerData:
        options = self.options
        learner = self.learner
        snapshot = self._snapshot = self.snapshot(self.hass.states.get, now, live=True)
        if learn and not self.history_running:
            self.learn(learner, now, snapshot)

        data = DegreeDealerData(
            outdoor=snapshot.outdoor,
            supply=snapshot.supply,
            return_temperature=snapshot.return_temperature,
            learning_days=len(learner.days),
            history=dict(learner.history or {}),
            nights=list(learner.nights),
        )
        temperatures: list[float] = []
        setpoints: list[float] = []
        day_values: list[float | None] = []
        factor = float(options[CONF_SURFACE_FACTOR])
        night = in_window(now, *night_times(options)) or _heats_after(learner, now)
        outdoor_water = self._outdoor_water(now)
        # the rooms the mould limit of the night is worked out with
        humid: list[HumidRoom] = []
        for room, reading in snapshot.rooms:
            area_id = room[ROOM_AREA]
            room_learner = learner.room(area_id)
            # open by a fall of the room temperature: worked out by learn (RoomLearner.detect_drop)
            dropped = room_learner.drop_open(now) and not reading.window_open
            window_open = reading.window_open or dropped
            mould = room_mould(
                reading.temperature,
                reading.humidity,
                snapshot.outdoor,
                window_open,
                room_learner.humidity_mean(now),
                factor,
                room_learner.humidity_mean(now, HUMIDITY_MEAN_HOURS),
            )
            if reading.temperature is not None:
                temperatures.append(reading.temperature)
            # a frost setpoint (a window, a stopped heating) is no temperature wished for: left out of the mean setpoint
            if reading.setpoint is not None and reading.setpoint >= FROST_MAX:
                setpoints.append(reading.setpoint)
            day_value = room_learner.day_value(now, reading.setpoint, window_open)
            if self.control.room_is_away(room[ROOM_AREA]):
                day_value = self.control.room(room[ROOM_AREA]).comfort  # as in learn()
            day_values.append(day_value)
            levelled = not room.get(ROOM_CLIMATES) or room_learner.kept_unheated(now)
            occupied = reading.last_motion is not None and (now - reading.last_motion).total_seconds() < OCCUPIED_MINUTES * 60
            data.rooms.append(
                RoomStatus(
                    area_id=area_id,
                    name=reading.name,
                    temperature=reading.temperature,
                    setpoint=reading.setpoint,
                    demand=room_learner.demand,
                    cold_minutes=room_learner.cold_minutes(now),
                    # an open window makes the valve open fully: it must not raise the supply
                    exclude=bool(room.get(ROOM_EXCLUDE)) or window_open,
                    time_constant=room_learner.time_constant,
                    heat_up_rate=room_learner.heat_up_rate,
                    window_open=window_open,
                    window_drop=dropped,
                    setpoint_offset=room_learner.setpoint_offset(now),
                    # a room without a thermostat or kept unheated: how warm it usually is (the
                    # window-drop's reference)
                    typical_level=room_learner.typical_level(now) if levelled else None,
                    level_samples=room_learner.level_count(now) if levelled else None,
                    occupied=occupied if room.get(ROOM_MOTION) else None,
                    last_motion=reading.last_motion,
                    humidity=reading.humidity,
                    fast_drop=room_learner.fast_drop,
                    fast_time_constant=room_learner.fast_time_constant,
                    slow_time_constant=room_learner.slow_time_constant,
                    surface_humidity=mould.surface_now,
                    surface_humidity_mean=mould.surface_mean,
                    mould_risk=mould.level,
                    learning=learning_state(
                        reading.temperature,
                        reading.setpoint,
                        reading.demand,
                        snapshot.outdoor,
                        night,
                        float(options[CONF_SETPOINT_MARGIN]),
                        window_open,
                        room_learner.extra_heated or reading.heater_on,
                        room_learner.cooling,
                        room_learner.heating,
                    ),
                    extra_heat=room_learner.extra_heated,
                    aired=self._aired(room, reading, now, snapshot.outdoor),
                    airing=None
                    if window_open
                    else airing(reading.temperature, reading.humidity, mould.level in ("elevated", "high"), outdoor_water),
                )
            )
            # a room without a thermostat, or with every one off, is not set back
            heated = bool(room.get(ROOM_CLIMATES)) and not reading.heating_off
            if heated and mould.vapour is not None and mould.day_temperature is not None:
                humid.append(HumidRoom(data.rooms[-1], mould.vapour, mould.day_temperature, mould.day_outdoor, reading.setpoint))
        data.room_comfort = comfort_measure.summary([(room.area_id, room.name, learner.room(room.area_id).comfort) for room in data.rooms], now)
        data.indoor = _round(_mean(temperatures), 2)
        data.setpoint = _round(_mean(setpoints), 2)
        worst = max((room for room in data.rooms if room.surface_humidity_mean is not None), key=lambda room: room.surface_humidity_mean, default=None)
        if worst is not None:
            data.mould_risk, data.mould_surface, data.mould_room = worst.mould_risk, worst.surface_humidity_mean, worst.name

        # return temperature target
        # 0.0 is how utilities show a missing value: it must not become the target
        expected = plausible_temperature(_celsius(self.hass.states.get, options.get(CONF_EXPECTED_RETURN)))
        if expected is not None:
            data.return_target, data.return_target_source = expected, "expected_return"
        elif options[CONF_HEAT_SOURCE] in SOURCE_SETTINGS[CONF_TARGET_RETURN]:
            data.return_target, data.return_target_source = float(options[CONF_TARGET_RETURN]), "configured"
        self._return_excess(data, now)

        # advice for what the controller can control, from the valves
        data.control_mode = options[CONF_CONTROL_MODE]
        self._problems(data, snapshot, now)
        faulty = {item["area_id"] for item in data.problems if item["kind"] == "cold_radiator"}
        if len(faulty) * 2 > sum(bool(room.get(ROOM_CLIMATES)) for room, _ in snapshot.rooms):
            faulty = set()  # most of the house: not the radiators, the water does not reach them
        # hotter water or a higher return limit does not help a radiator that stays cold with its valve open
        for status in data.rooms:
            status.exclude = status.exclude or status.area_id in faulty
        demands = [RoomDemand(room.name, room.demand, room.cold_minutes, room.exclude) for room in data.rooms]
        if data.control_mode == CONTROL_SUPPLY:
            reference = _celsius(self.hass.states.get, options.get(CONF_SUPPLY_REFERENCE))
            data.advice_base = reference if reference is not None else data.supply
            data.advice = advise_supply(
                data.advice_base, demands, float(options[CONF_SUPPLY_MIN]), float(options[CONF_SUPPLY_MAX])
            )
        elif data.control_mode == CONTROL_RETURN:
            limit = _celsius(self.hass.states.get, options.get(CONF_RETURN_LIMIT))
            data.advice_base = limit if limit is not None else data.return_temperature
            data.advice = advise_return_limit(
                data.advice_base,
                data.return_temperature,
                demands,
                data.return_target,
                float(options[CONF_RETURN_LIMIT_MIN]),
                float(options[CONF_RETURN_LIMIT_MAX]),
            )

        # house model
        wanted = self._heat_loss_input(learner)
        days, sun_days = wanted
        data.sun_kind = self._sun_kind()
        data.heat_loss = fit_heat_loss([(difference, energy) for _, difference, energy in days])
        data.heat_loss_sun = fit_heat_loss_sun([(difference, sun, energy) for _, difference, sun, energy in sun_days])
        # worked out in _async_update_data, outside the event loop, when the days have changed
        self._energy_check_wanted = wanted
        data.energy_check = self._energy_check
        # only a check of these very days proves the fit with the sun (not one of another learner,
        # e.g. before Learn from history, or of the days before a day closed)
        data.sun_in_use = (
            data.heat_loss_sun is not None and self._energy_check_days == wanted and _sun_proven(data.energy_check)
        )
        more = uses_more(list(sun_days) if data.sun_in_use else [(day, difference, None, energy) for day, difference, energy in days], now.date())
        if more is not None:
            data.problems.append(self._house_problem("uses_more", more))
        data.degree_months = heat_by_month(learner.heat_loss_days(int(options[CONF_METER_LAG])), max(data.heat_loss.base_kwh_per_day, 0.0) if data.heat_loss else 0.0)
        manual_ua = float(options[CONF_MANUAL_UA])
        if manual_ua > 0:
            data.ua, data.ua_source = manual_ua, "manual"
        elif data.heat_loss_sun and data.sun_in_use:
            data.ua, data.ua_source = data.heat_loss_sun.ua, "learnt_sun"
        elif data.heat_loss:
            data.ua, data.ua_source = data.heat_loss.ua, "learnt"
        data.time_constant = learner.time_constant()
        thermostat_rooms = [room for room in options[CONF_ROOMS] if room.get(ROOM_CLIMATES)]
        data.improvements = build_suggestions(
            data.ua,
            house_plan(options),
            heat_price(options),
            bool(options[CONF_SUMMER_STOP]) and self.control.summer.active,
            # the weekly plan's temperatures are what the rooms get only while the control sends them to every room
            self.control.enabled and bool(thermostat_rooms) and len(controlled_rooms(options)) == len(thermostat_rooms),
            # the heating season: the last week's outdoor mean below the summer stop's temperature (with the switch off too)
            suggestion_heating(learner.days, now.date(), options.get(CONF_SUMMER_TEMPERATURE)),
            [
                (room[ROOM_AREA], status.name, learner.room(room[ROOM_AREA]).comfort["days"], list(room.get(ROOM_TEMPERATURES) or []))
                for (room, _), status in zip(snapshot.rooms, data.rooms, strict=True)
            ],
            now.date(),
        )
        # a heat-up after the night ran in the morning (the sun, people up): not for one that must be warm by the night's end
        rated = learner.nights if self._heat_after() else [night for night in learner.nights if not night.get("heat_after")]
        heat_up = learnt_heat_up(rated, now)
        data.heat_up_rate_learnt = heat_up is not None
        data.heat_up_rate = DEFAULT_HEAT_UP_RATE
        data.fast_drop = learner.fast_drop()
        data.fast_time_constant = learner.fast_time_constant()
        data.slow_time_constant = learner.slow_time_constant()
        self._year_costs(data, now)

        # night setback economics
        self._night_inputs(data, next_window(now, *night_times(options)), now, day_values, heat_up, rated, humid, factor)
        # without a usable tariff the whole rise is charged, at the higher of the configured rate and
        # the last tariff (its rates and volume factor): the last tariff goes in without the year's
        # heat. A chosen but unusable tariff with neither is missing data
        return_penalty = float(options[CONF_RETURN_PENALTY])
        tariff, year_kwh = data.tariff, data.year_kwh
        if tariff is None and learner.last_tariff:
            try:
                tariff, year_kwh = ReturnTariff(**learner.last_tariff), None
            except TypeError:
                # stored by another version: no tariff rather than a failing update
                learner.last_tariff = None
        if options.get(CONF_RETURN_TARIFF) and tariff is None and return_penalty <= 0:
            data.setback_missing.append("return_tariff")
        # the return rise measured in recoveries replaces the configured one once enough nights had one
        configured_rise = float(options[CONF_RECOVERY_RETURN_RISE])
        learnt_rise = learnt_return_rise(learner.nights, configured_rise)
        data.return_rise_learnt = learnt_rise is not None
        data.return_rise = learnt_rise if learnt_rise is not None else configured_rise
        data.model_check = model_check(learner.nights)
        fast_drop_ratio = learner.fast_drop_ratio()
        data.two_stage_learnt = None not in (fast_drop_ratio, data.fast_time_constant, data.slow_time_constant)
        data.cooling_model = (
            "two_stage" if data.two_stage_learnt and two_stage_in_use(data.model_check.get("two_stage"), now) else "single"
        )
        self._night_economics(data, tariff, year_kwh, return_penalty, fast_drop_ratio)
        self._savings(data, now, tariff, year_kwh)
        self._cold_snap(data, now)
        self._plan_night(data, now)
        data.later_nights = self._later_nights(data, now, (day_values, heat_up, rated, humid, factor), (tariff, year_kwh, return_penalty, fast_drop_ratio))
        return data
