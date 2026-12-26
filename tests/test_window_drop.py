"""An open window seen from a fall of the room temperature (also a window without a contact)."""
from __future__ import annotations

from datetime import datetime, timedelta
import math
from zoneinfo import ZoneInfo

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.helpers.template import Template

from custom_components.degree_dealer import dashboard as dd
from custom_components.degree_dealer.const import ROOM_CLIMATES
from custom_components.degree_dealer.learning import (
    COMFORT_STEADY,
    DROP_HOLD,
    DROP_OUTDOOR_KEEP,
    LEVEL_HOLD_GAP,
    OFFSET_MIN_SAMPLES,
    HouseLearner,
    RoomLearner,
)

from .conftest import OUTDOOR, set_climate, set_plant
from .test_night_plan import _at

TZ = ZoneInfo("Europe/Copenhagen")
START = datetime(2026, 1, 10, 22, 0, tzinfo=TZ)
STEP = timedelta(minutes=5)
SENSORS = ["sensor.room_temperature"]
INDOOR = "sensor.degree_dealer_indoor_temperature"
ADVICE = "sensor.degree_dealer_recommended_supply_temperature"
WINDOW = "binary_sensor.living_window"


def _run(  # type: ignore[no-untyped-def]
    room: RoomLearner,
    temperatures: list[float | None],
    *,
    outdoor: float | None = 0.0,
    sources=None,
    setpoint: float | None = 21.0,
) -> list[bool]:
    return [
        room.detect_drop(START + index * STEP, temperature, (sources or (lambda index: SENSORS))(index), outdoor, setpoint)
        for index, temperature in enumerate(temperatures)
    ]


# the room at its level for 20 minutes: a fall is measured against the 15 minutes before it
LEVEL = [21.0] * 4


def test_a_window_is_seen_from_a_fall_of_the_room() -> None:
    room = RoomLearner()
    # 1.1 K within 10 minutes: open, and for 30 minutes after the last such fall
    seen = _run(room, LEVEL + [20.4, 19.9, 19.6, 19.5, 19.6, 19.8, 20.0, 20.2, 20.4, 20.5, 20.6])
    assert seen == [False] * 5 + [True] * 7 + [False] * 3
    assert room.drop_until == (START + 6 * STEP + DROP_HOLD).isoformat()
    # without the readings of the 15 minutes before (just started) nothing is seen yet
    assert not any(_run(RoomLearner(), [21.0, 21.0, 20.4, 19.9]))


def test_a_room_cooling_by_itself_is_no_window() -> None:
    # a setback: the heating off, the room falls about 0.15 K in 15 minutes; a sensor that
    # jitters by 0.3 K
    assert not any(_run(RoomLearner(), [21.0 - 0.05 * index for index in range(36)]))
    assert not any(_run(RoomLearner(), [23.8, 23.9, 23.6, 23.8, 23.6, 23.9, 23.6] * 4))
    # slower than 1 K in 15 minutes (1 K in 20 minutes)
    assert not any(_run(RoomLearner(), LEVEL + [21.0 - 0.25 * index for index in range(5)]))


def test_the_start_of_a_setback_is_no_window() -> None:
    # the setpoint goes from 21 to 18 °C: the fast stage (2 K with a time constant of a quarter of
    # an hour, the fastest the cooling fit takes) falls 1.3 K in 15 minutes, as fast as a window
    hours = [index / 12 for index in range(36)]
    cooling = LEVEL + [21.0 - 2.0 * (1 - math.exp(-hour / 0.25)) - 0.3 * hour for hour in hours]
    assert cooling[4] - cooling[7] > 1.0
    assert any(_run(RoomLearner(), cooling, setpoint=21.0))
    # but it stays above the setpoint it falls to
    assert not any(_run(RoomLearner(), cooling, setpoint=18.0))


def test_a_fall_back_from_a_short_peak_is_no_window() -> None:
    # a shower: the bathroom rises 1.7 K above its temperature and falls back within 15 minutes
    assert not any(_run(RoomLearner(), [23.8] * 4 + [25.5, 25.0, 24.2, 23.9, 23.8], setpoint=24.0))
    # also in the morning, while the room heats up 2 K below its raised setpoint: the room ends
    # above where it was before the peak
    rising = [19.0, 19.1, 19.2, 19.3, 21.5, 21.0, 20.2, 19.8, 19.6]
    assert not any(_run(RoomLearner(), rising, setpoint=21.0))
    # a window opened then is seen once the room is below where it was
    assert any(_run(RoomLearner(), rising + [18.6, 18.2], setpoint=21.0))
    # without the setpoint nothing is detected
    assert not any(_run(RoomLearner(), LEVEL + [20.4, 19.9, 19.6], setpoint=None))


def test_a_thermostat_seeing_the_window_itself_does_not_hide_it() -> None:
    # the thermostat goes to a frost setpoint (or off) as the room falls: the setpoint before counts
    for frost in (5.0, None):
        room = RoomLearner()
        seen = [
            room.detect_drop(START + index * STEP, temperature, SENSORS, 0.0, 21.0 if index < 5 else frost)
            for index, temperature in enumerate(LEVEL + [20.4, 19.9, 19.6, 19.4, 19.3, 19.2, 19.1, 19.0])
        ]
        assert seen[5] is True
        # but only for DROP_WINDOW: the frost setpoint is not stored as the room's
        assert room.drop_samples[-1][2] is None
        assert room.drop_until == (START + 7 * STEP + DROP_HOLD).isoformat()


def test_no_window_is_seen_without_the_cold_outside() -> None:
    falling = LEVEL + [20.4, 19.9, 19.6]
    # a mild day: an open window hardly cools, a fall is something else
    assert not any(_run(RoomLearner(), falling, outdoor=16.0))
    # without the outdoor temperature nothing is detected
    assert not any(_run(RoomLearner(), falling, outdoor=None))
    assert any(_run(RoomLearner(), falling, outdoor=14.0))


def test_another_sensor_moving_the_mean_is_no_window() -> None:
    # the warm sensor at the radiator goes away: the mean of the room falls 1.5 K at once
    sources = lambda index: ["sensor.air", "sensor.trv"] if index < 6 else ["sensor.air"]  # noqa: E731
    assert not any(_run(RoomLearner(), [21.5] * 6 + [20.0] * 6, sources=sources))


def test_a_gap_keeps_what_was_seen_and_old_readings_count_no_more() -> None:
    room = RoomLearner()
    assert _run(room, LEVEL + [19.8, None, None]) == [False] * 4 + [True] * 3
    # an hour without readings, then lower: the readings before are too old to compare with
    later = RoomLearner()
    assert later.detect_drop(START, 21.0, SENSORS, 0.0, 21.0) is False
    assert later.detect_drop(START + timedelta(hours=1), 19.5, SENSORS, 0.0, 21.0) is False
    # stored by another version
    for samples in ([["yesterday", 21.0, 21.0]], [[START.isoformat(), 21.0]], None):
        broken = RoomLearner(drop_samples=samples, drop_sources=SENSORS, drop_until="soon")  # type: ignore[arg-type]
        assert broken.detect_drop(START + STEP, 20.0, SENSORS, 0.0, 21.0) is False


def test_what_was_seen_survives_a_restart() -> None:
    room = RoomLearner()
    _run(room, LEVEL + [19.8])
    restored = RoomLearner.from_dict(room.to_dict())
    assert (restored.drop_samples, restored.drop_sources, restored.drop_until) == (
        room.drop_samples, room.drop_sources, room.drop_until
    )
    assert restored.drop_open(START + 5 * STEP) is True


DAY = datetime(2026, 1, 10, 8, 0, tzinfo=TZ)


def _track(room: RoomLearner, start: datetime, hours: float, temperature: float, setpoint: float | None, **kwargs) -> datetime:  # type: ignore[no-untyped-def]
    """Every 5 minutes for this many hours; the time after the last."""
    now = start
    for _ in range(round(hours * 12)):
        room.track_offset(now, temperature, setpoint, kwargs.get("night", False), paused=kwargs.get("paused", False))
        now += STEP
    return now


def test_how_much_warmer_than_its_setpoint_a_room_is_kept_is_learnt() -> None:
    room = RoomLearner()
    # the first COMFORT_STEADY after the setpoint is seen is not counted, then one sample an hour
    now = _track(room, DAY, 3, 23.4, 21.0)
    assert room.offset_samples == []
    now = _track(room, now, OFFSET_MIN_SAMPLES - 1, 23.4, 21.0)
    assert len(room.offset_samples) == OFFSET_MIN_SAMPLES - 1
    assert room.setpoint_offset(now) is None
    now = _track(room, now, 1, 23.4, 21.0)
    assert room.setpoint_offset(now) == 2.4
    # the night is not counted, and the setpoint changing (the setback) starts the wait again
    count = len(room.offset_samples)
    now = _track(room, now, 2, 19.0, 18.0, night=True)
    now = _track(room, now, 2, 22.0, 21.0)
    assert len(room.offset_samples) == count
    # nor an open window, nor the thermostat off or at its frost setpoint: the wait starts again
    for kwargs in ({"paused": True}, {"setpoint": 7.0}, {"setpoint": None}):
        now = _track(room, now, 4, 23.4, 21.0)
        count = len(room.offset_samples)
        now = _track(room, now, 1, 18.0, kwargs.get("setpoint", 21.0), paused=kwargs.get("paused", False))
        now = _track(room, now, COMFORT_STEADY.total_seconds() / 3600 - 0.25, 23.4, 21.0)
        assert len(room.offset_samples) == count
    # the lower quartile of the last 7 days (hours of sun or cooking do not raise it), between 0 and 3 K
    assert room.setpoint_offset(now + timedelta(days=8)) is None
    warm = [[(DAY + timedelta(hours=hour)).isoformat(), 1.0 if hour % 4 else 3.0] for hour in range(28)]
    assert RoomLearner(offset_samples=warm).setpoint_offset(DAY + timedelta(hours=28)) == 1.0
    assert RoomLearner(offset_samples=[[DAY.isoformat(), 4.5]] * 30).setpoint_offset(DAY) == 3.0
    assert RoomLearner(offset_samples=[[DAY.isoformat(), -0.8]] * 30).setpoint_offset(DAY) == 0.0
    # it survives a restart
    restored = RoomLearner.from_dict(room.to_dict())
    assert restored.setpoint_offset(now) == room.setpoint_offset(now) == 2.4
    # stored by another version
    broken = RoomLearner(offset_samples=[["yesterday", 1.0]], offset_setpoint=21.0, offset_changed="soon")
    assert broken.setpoint_offset(DAY) is None
    broken.track_offset(DAY, 23.0, 21.0, False)
    assert (broken.offset_setpoint, broken.offset_changed) == (21.0, DAY.isoformat())
    steady = "2026-01-10T04:00:00+01:00"
    for stored, samples in (
        ({"offset_setpoint": "warm", "offset_changed": DAY.isoformat()}, []),  # the wait starts again
        ({"offset_setpoint": 21.0, "offset_changed": "2026-01-10T04:00:00"}, []),  # no time zone
        # samples without a time zone or a value are dropped once a new one is stored
        ({"offset_setpoint": 21.0, "offset_changed": steady, "offset_samples": [["2026-01-10T03:00:00", 1.0]]}, [[DAY.isoformat(), 2.0]]),
        ({"offset_setpoint": 21.0, "offset_changed": steady, "offset_samples": [["2026-01-10T07:00:00+01:00"]]}, [[DAY.isoformat(), 2.0]]),
    ):
        other = RoomLearner(**stored)  # type: ignore[arg-type]
        other.track_offset(DAY, 23.0, 21.0, False)
        assert other.setpoint_offset(DAY) is None
        assert other.offset_samples == samples


def _kept_above(offset: float, setpoint: float = 21.0) -> RoomLearner:
    """Learnt this much above its setpoint, which has stood for an hour."""
    return RoomLearner(
        offset_samples=[[(START - timedelta(hours=hour)).isoformat(), offset] for hour in range(1, 25)],
        drop_setpoint=setpoint,
        drop_setpoint_since=(START - timedelta(hours=1)).isoformat(),
    )


def test_a_room_kept_above_its_setpoint_counts_from_there() -> None:
    # a kitchen kept 2.4 K above its setpoint of 21 °C: a window cools it 1.2 K
    falling = [23.4] * 4 + [22.8, 22.2, 22.0]
    assert not any(_run(RoomLearner(), falling))
    assert any(_run(_kept_above(2.4), falling))
    # the thermostat going to frost once the window is seen does not close it; frost before it
    # is seen leaves the setpoint before alone (it may have changed meanwhile)
    for frost_from, expected in ((6, True), (5, False)):
        room = _kept_above(2.4)
        seen = [
            room.detect_drop(START + index * STEP, temperature, SENSORS, 0.0, 21.0 if index < frost_from else 5.0)
            for index, temperature in enumerate(falling)
        ]
        assert seen[-1] is expected
    # a fall back from a peak of an hour (cooking) to where the room is kept is no window, one to
    # 1 K below it is
    peak = [23.4] * 4 + [24.4] * 12
    assert not any(_run(_kept_above(2.4), peak + [23.9, 23.4, 23.4]))
    assert any(_run(_kept_above(2.4), peak + [23.4, 22.6, 22.4]))


def _setback(room: RoomLearner, kept: float, depth: float, fast: float) -> list[bool]:
    """The setpoint lowered from 21 °C by depth at the fifth reading, the room kept this much above
    it before, cooling in two stages (the fast one with a time constant of a quarter of an hour)."""
    hours = [index / 12 for index in range(36)]
    cooling = [21.0 + kept] * 4 + [21.0 + kept - fast * (1 - math.exp(-hour / 0.25)) - 0.3 * hour for hour in hours]
    return [
        room.detect_drop(START + index * STEP, temperature, SENSORS, 0.0, 21.0 if index < 4 else 21.0 - depth)
        for index, temperature in enumerate(cooling)
    ]


def test_the_start_of_a_setback_counts_from_the_lowered_setpoint_alone() -> None:
    # learnt 2 K above its setpoint, but only 0.5 K above it tonight: with the offset the fast
    # stage of a setback of 1 K would count as a window; the setpoint changed in the readings kept
    assert not any(_setback(_kept_above(2.0), kept=0.5, depth=1.0, fast=2.0))
    assert not any(_setback(_kept_above(2.4), kept=2.4, depth=3.0, fast=2.0))
    # the largest offset, counting again 45 minutes in, with a fast stage of the depth plus 1.5 K
    # (a larger one passes even the setpoint alone, docs/design.md)
    assert not any(_setback(_kept_above(3.0), kept=0.0, depth=1.0, fast=2.5))
    # a fast stage of 4 K still falls 1 K from 15 to 30 minutes: 30 minutes would be too early
    assert not any(_setback(_kept_above(1.0), kept=1.0, depth=2.5, fast=4.0))
    # and a setpoint missing for a while that comes back lowered is a change too
    room = _kept_above(1.0)
    hours = [index / 12 for index in range(36)]
    cooling = [22.0] * 4 + [22.0 - 4.0 * (1 - math.exp(-hour / 0.25)) - 0.3 * hour for hour in hours]
    setpoints = [21.0] * 3 + [None] * 3 + [18.5] * 34
    assert not any(
        room.detect_drop(START + index * STEP, temperature, SENSORS, 0.0, setpoints[index])
        for index, temperature in enumerate(cooling)
    )
    # it survives a restart
    restored = RoomLearner.from_dict(room.to_dict())
    assert (restored.drop_setpoint, restored.drop_setpoint_since) == (18.5, (START + 6 * STEP).isoformat())
    # a time stored by another version (no time zone) starts the wait again at once
    broken = RoomLearner(drop_setpoint=21.0, drop_setpoint_since="2026-01-10T20:00:00")
    broken.detect_drop(START, 21.0, SENSORS, 0.0, 21.0)
    assert broken.drop_setpoint_since == START.isoformat()


async def _setup(hass: HomeAssistant, entry, freezer, setpoint: float = 21.0):  # type: ignore[no-untyped-def]
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "control_mode": "supply", "night_start": "21:00:00", "night_end": "07:00:00"}
    )
    freezer.move_to(_at(10, 20, 45))
    set_plant(hass, outdoor=0.0)
    set_climate(hass, "climate.living_trv", 21.0, setpoint, "heating")
    set_climate(hass, "climate.bath_trv", 22.0, 24.0, "heating")
    hass.states.async_set("sensor.living_heating_power", "100", {"unit_of_measurement": "%"})
    hass.states.async_set("sensor.living_temperature", "21.0", {"unit_of_measurement": "°C", "device_class": "temperature"})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    # the night starts only from a known day temperature
    coordinator.learner.comfort = 21.0
    freezer.move_to(_at(10, 21, 5))
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    return coordinator


async def _fall(hass: HomeAssistant, coordinator, freezer, window: str | None = None) -> dict:  # type: ignore[no-untyped-def]
    for minutes, temperature in ((10, 20.4), (15, 19.9)):
        freezer.move_to(_at(10, 21, minutes))
        if window is not None and minutes == 10:
            hass.states.async_set(WINDOW, window)
        hass.states.async_set("sensor.living_temperature", str(temperature), {"unit_of_measurement": "°C", "device_class": "temperature"})
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    return hass.states.get(INDOOR).attributes["rooms"][0]


async def test_a_room_without_a_contact_is_handled_as_with_an_open_window(hass: HomeAssistant, entry, freezer) -> None:
    coordinator = await _setup(hass, entry, freezer)
    living = coordinator.options["rooms"][0]["area_id"]
    assert hass.states.get(ADVICE).state != "unknown"

    room = await _fall(hass, coordinator, freezer)
    assert (room["window_open"], room["window_drop"], room["exclude_from_supply"]) == (True, True, True)
    # the valve opens for the cold air: the room no longer decides the supply (the bathroom is
    # excluded by choice)
    assert hass.states.get(ADVICE).state == "unknown"
    # the dashboard says why the room counts as open
    room_text = dd._fill(dd.ROOM, dd.load_texts("en"), indoor=INDOOR, area=living)
    rendered = Template(room_text, hass).async_render(parse_result=False)
    assert "Open (temperature drop)" in rendered
    # not learnt yet how much warmer the room is kept, and the open window starts its wait again
    assert room["setpoint_offset"] is None and "| Kept above setpoint | - |" in rendered
    assert coordinator.learner.room(living).offset_setpoint is None
    # and the night leaves the room out, as with a contact
    assert coordinator.learner.night is not None and coordinator.learner.night["opened"] == [living]

    # 30 minutes after the fall the room is closed again
    freezer.move_to(_at(10, 21, 15) + DROP_HOLD)
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    room = hass.states.get(INDOOR).attributes["rooms"][0]
    assert (room["window_open"], room["window_drop"]) == (False, False)
    # learn() notes the setpoint again (also at night: the wait counts from its last change)
    assert coordinator.learner.room(living).offset_setpoint == 21.0


async def test_an_open_contact_is_shown_as_a_contact(hass: HomeAssistant, entry, freezer) -> None:
    coordinator = await _setup(hass, entry, freezer)
    # the contact opened with the fall: open by the contact, not by the drop
    room = await _fall(hass, coordinator, freezer, window="on")
    assert (room["window_open"], room["window_drop"]) == (True, False)
    # the contact closes, the room is still open by the fall
    freezer.move_to(_at(10, 21, 20))
    hass.states.async_set(WINDOW, "off")
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    room = hass.states.get(INDOOR).attributes["rooms"][0]
    assert (room["window_open"], room["window_drop"]) == (True, True)


async def test_how_much_warmer_a_room_is_kept_is_shown(hass: HomeAssistant, entry, freezer) -> None:
    coordinator = await _setup(hass, entry, freezer)
    living = coordinator.options["rooms"][0]["area_id"]
    now = _at(10, 21, 5)
    coordinator.learner.rooms[living] = RoomLearner(
        offset_samples=[[(now - timedelta(hours=hour)).isoformat(), 1.25] for hour in range(1, 25)]
    )
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(INDOOR).attributes["rooms"][0]["setpoint_offset"] == 1.25
    room_text = dd._fill(dd.ROOM, dd.load_texts("da"), indoor=INDOOR, area=living)
    assert "| Holdes over setpunkt | +1.25 K |" in Template(room_text, hass).async_render(parse_result=False)


async def test_a_learnt_offset_lets_a_warm_room_see_its_window(hass: HomeAssistant, entry, freezer) -> None:
    # the living room is kept 1 K above its setpoint of 20 °C: the fall to 19.9 °C is 1.1 K below
    # where it is kept, but only 0.1 K below the setpoint
    coordinator = await _setup(hass, entry, freezer, setpoint=20.0)
    living = coordinator.options["rooms"][0]["area_id"]
    now = _at(10, 21, 5)
    coordinator.learner.room(living).offset_samples = [[(now - timedelta(hours=hour)).isoformat(), 1.0] for hour in range(1, 25)]
    # learn() noted the setpoint at the first update (20:45): the offset counts 45 minutes later
    assert coordinator.learner.room(living).drop_setpoint_since == _at(10, 20, 45).isoformat()
    coordinator.learner.room(living).drop_setpoint_since = (now - timedelta(hours=1)).isoformat()
    room = await _fall(hass, coordinator, freezer)
    assert (room["window_drop"], room["setpoint_offset"]) == (True, 1.0)


async def test_a_warm_room_without_a_learnt_offset_counts_from_its_setpoint(hass: HomeAssistant, entry, freezer) -> None:
    coordinator = await _setup(hass, entry, freezer, setpoint=20.0)
    room = await _fall(hass, coordinator, freezer)
    assert (room["window_drop"], room["setpoint_offset"]) == (False, None)


def _level(temperature: float, hours: int = 24) -> RoomLearner:
    """A room without a thermostat that was this warm for the last hours."""
    return RoomLearner(level_samples=[[(START - timedelta(hours=hour)).isoformat(), temperature] for hour in range(1, hours + 1)])


def test_how_warm_a_room_without_a_thermostat_usually_is_is_learnt() -> None:
    room = RoomLearner()
    now = DAY
    for _ in range(OFFSET_MIN_SAMPLES - 1):  # one sample an hour, however often it is read
        for minute in (0, 5, 55):
            room.track_level(now + timedelta(minutes=minute), 18.4, False)
        now += timedelta(hours=1)
    assert len(room.level_samples) == OFFSET_MIN_SAMPLES - 1 and room.typical_level(now) is None
    # not at night (the house's setback), nor with a window open, nor without a reading
    for kwargs in ({"night": True}, {"paused": True}, {"temperature": None}):
        room.track_level(now, kwargs.get("temperature", 15.0), kwargs.get("night", False), paused=kwargs.get("paused", False))
    assert len(room.level_samples) == OFFSET_MIN_SAMPLES - 1
    room.track_level(now, 18.4, False)
    assert room.typical_level(now) == 18.4
    # the lower quartile of the last 7 days: hours of sun or a warm neighbour do not raise it
    sunny = [[(DAY + timedelta(hours=hour)).isoformat(), 18.0 if hour % 4 else 21.0] for hour in range(28)]
    assert RoomLearner(level_samples=sunny).typical_level(DAY + timedelta(hours=28)) == 18.0
    assert room.typical_level(now + timedelta(days=8)) is None
    # it survives a restart; stored by another version it is learnt again
    assert RoomLearner.from_dict(room.to_dict()).typical_level(now) == 18.4
    broken = RoomLearner(level_samples=[["yesterday", 18.0]] * 30)
    assert broken.typical_level(DAY) is None
    broken.track_level(DAY, 18.0, False)
    assert broken.level_samples == [[DAY.isoformat(), 18.0]]


def test_a_room_without_a_thermostat_counts_from_how_warm_it_usually_is() -> None:
    fall = [18.5] * 4 + [17.9, 17.4, 17.3]

    def seen(room: RoomLearner, temperatures: list[float], outdoor: float | None = 0.0) -> list[bool]:
        """As learn() calls it: the level the room has learnt stands in for the setpoint."""
        moments = [START + index * STEP for index in range(len(temperatures))]
        return [
            room.detect_drop(now, temperature, SENSORS, outdoor, None, room.typical_level(now))
            for now, temperature in zip(moments, temperatures, strict=True)
        ]

    # no setpoint and nothing learnt: nothing is seen, as before
    assert not any(seen(RoomLearner(), fall))
    # 1.1 K within 10 minutes, 1.1 K below its usual 18.5 °C: open
    assert seen(_level(18.5), fall) == [False] * 5 + [True] * 2
    # warmer than usual (the sun on the stairs): back to 1 K above its usual level is no window
    assert not any(seen(_level(18.5), [20.5] * 4 + [20.0, 19.4, 19.4]))
    # a sensor in whole degrees (the stairwell's): one step of 1 K while the room creeps across it
    # is no window, nor is it flapping across that boundary; a second step within 15 minutes is
    assert not any(seen(_level(21.1), [21.1] * 4 + [20.1] * 6))
    assert not any(seen(_level(21.1), [21.1] * 4 + [20.1, 21.1, 20.1, 21.1, 20.1]))
    assert seen(_level(21.1), [21.1] * 4 + [20.1, 20.1, 19.1]) == [False] * 6 + [True]
    assert seen(_level(21.1), [21.1] * 4 + [20.1, 21.1, 19.1]) == [False] * 6 + [True]
    # with a thermostat one falling reading is enough, as before
    assert _run(RoomLearner(), [21.0] * 4 + [19.8]) == [False] * 4 + [True]
    # without the cold outside nothing is seen
    assert not any(seen(_level(18.5), fall, outdoor=None))
    assert not any(seen(_level(18.5), fall, outdoor=14.0))


async def test_a_room_without_a_thermostat_sees_its_window(hass: HomeAssistant, entry, freezer) -> None:
    # the living room has only its temperature sensor (as a stairwell): no setpoint to count from
    rooms = [dict(room) for room in entry.options["rooms"]]
    rooms[0][ROOM_CLIMATES] = []
    hass.config_entries.async_update_entry(entry, options={**entry.options, "rooms": rooms})
    coordinator = await _setup(hass, entry, freezer)
    living = rooms[0]["area_id"]
    room_learner = coordinator.learner.room(living)
    # learnt from the evening by learn() (one sample an hour outside the night)
    assert [value for _, value in room_learner.level_samples] == [21.0]
    room = hass.states.get(INDOOR).attributes["rooms"][0]
    assert (room["setpoint"], room["typical_level"], room["level_samples"]) == (None, None, 1)
    # the dashboard shows how far it has come
    room_text = dd._fill(dd.ROOM, dd.load_texts("en"), indoor=INDOOR, area=living)
    assert f"Usual temperature | Not learnt yet (1/{OFFSET_MIN_SAMPLES} h)" in Template(room_text, hass).async_render(parse_result=False)
    # without a usual level the fall is not seen
    assert (await _fall(hass, coordinator, freezer))["window_drop"] is False

    # a day of 21 °C learnt: the same fall is seen, as with a thermostat
    room_learner.drop_until = None
    room_learner.level_samples = [[(_at(10, 21) - timedelta(hours=hour)).isoformat(), 21.0] for hour in range(1, 25)]
    hass.states.async_set("sensor.living_temperature", "21.0", {"unit_of_measurement": "°C", "device_class": "temperature"})
    for minute in (25, 30, 35, 40):
        freezer.move_to(_at(10, 21, minute))
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    for minute, temperature in ((45, 20.4), (50, 19.9)):
        freezer.move_to(_at(10, 21, minute))
        hass.states.async_set("sensor.living_temperature", str(temperature), {"unit_of_measurement": "°C", "device_class": "temperature"})
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    room = hass.states.get(INDOOR).attributes["rooms"][0]
    assert (room["window_drop"], room["window_open"], room["typical_level"]) == (True, True, 21.0)
    assert "Usual temperature | 21.0 °C" in Template(room_text, hass).async_render(parse_result=False)
    # a room with a thermostat has no usual level, and learns none
    assert hass.states.get(INDOOR).attributes["rooms"][1]["typical_level"] is None
    assert hass.states.get(INDOOR).attributes["rooms"][1]["level_samples"] is None
    bath_text = dd._fill(dd.ROOM, dd.load_texts("en"), indoor=INDOOR, area=rooms[1]["area_id"])
    assert "Usual temperature" not in Template(bath_text, hass).async_render(parse_result=False)
    assert coordinator.learner.room(rooms[1]["area_id"]).level_samples == []
    # while it counts as open by the fall no level is learnt (the day after, outside the night)
    count = len(room_learner.level_samples)
    room_learner.drop_until = (_at(11, 9) + DROP_HOLD).isoformat()
    freezer.move_to(_at(11, 9))
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len(room_learner.level_samples) == count
    freezer.move_to(_at(11, 10))
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len(room_learner.level_samples) == count + 1


def test_the_last_outdoor_temperature_counts_for_an_hour() -> None:
    learner = HouseLearner()
    assert learner.drop_outdoor(START, None) is None
    assert learner.drop_outdoor(START, 2.0) == 2.0
    assert learner.drop_outdoor(START + DROP_OUTDOOR_KEEP, None) == 2.0
    assert learner.drop_outdoor(START + DROP_OUTDOOR_KEEP + STEP, None) is None
    # not one of a later time (a clock set back)
    assert learner.drop_outdoor(START - STEP, None) is None
    # it survives a restart; stored by another version it is none
    assert HouseLearner.from_dict(learner.to_dict()).drop_outdoor(START + STEP, None) == 2.0
    assert HouseLearner.from_dict({"outdoor_last": "cold", "outdoor_last_at": START.isoformat()}).drop_outdoor(START, None) is None
    assert HouseLearner(outdoor_last=2.0, outdoor_last_at="yesterday").drop_outdoor(START, None) is None


@pytest.mark.parametrize(("age", "seen"), [(timedelta(minutes=30), True), (DROP_OUTDOOR_KEEP + STEP, False)])
async def test_a_gap_in_the_outdoor_temperature_does_not_hide_a_window(
    hass: HomeAssistant, entry, freezer, age: timedelta, seen: bool
) -> None:
    coordinator = await _setup(hass, entry, freezer)
    hass.states.async_set(OUTDOOR, "unavailable")
    coordinator.learner.outdoor_last_at = (_at(10, 21, 15) - age).isoformat()
    room = await _fall(hass, coordinator, freezer)
    assert (room["window_drop"], room["window_open"]) == (seen, seen)
    # the kept outdoor temperature is only for the fall: the night and the advice see none
    assert coordinator.data.outdoor is None


@pytest.mark.parametrize(
    ("state", "hours", "seen"), [("frost", 1, False), ("frost", 3, True), ("off", 3, True)]
)
async def test_a_room_kept_unheated_counts_from_how_warm_it_usually_is(
    hass: HomeAssistant, entry, freezer, state: str, hours: int, seen: bool
) -> None:
    """A thermostat kept at frost (or off) for 3 hours: the neighbours heat the room, not its
    thermostat, so a fall counts from how warm it usually is, as in a stairwell."""
    coordinator = await _setup(hass, entry, freezer, setpoint=7.0)
    if state == "off":
        hass.states.async_set("climate.living_trv", "off", {"current_temperature": 21.0, "temperature": 7.0, "hvac_action": "off"})
    living = coordinator.options["rooms"][0]["area_id"]
    room_learner = coordinator.learner.room(living)
    room_learner.unheated_since = (_at(10, 21, 15) - timedelta(hours=hours)).isoformat()
    room_learner.level_samples = [[(_at(10, 21) - timedelta(hours=hour)).isoformat(), 21.0] for hour in range(1, 25)]
    room = await _fall(hass, coordinator, freezer)
    assert (room["window_drop"], room["typical_level"]) == (seen, 21.0 if seen else None)
    # its offset to the frost setpoint is not learnt
    assert room_learner.offset_samples == [] and room["setpoint_offset"] is None
    rendered = Template(dd._fill(dd.ROOM, dd.load_texts("en"), indoor=INDOOR, area=living), hass).async_render(parse_result=False)
    assert ("Usual temperature | 21.0 °C" in rendered) is seen
    # heated again: it counts from its setpoint at once
    set_climate(hass, "climate.living_trv", 21.0, 21.0, "heating")
    freezer.move_to(_at(10, 21, 20))
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert room_learner.unheated_since is None
    assert hass.states.get(INDOOR).attributes["rooms"][0]["typical_level"] is None


@pytest.mark.parametrize(
    ("living", "bath", "learnt"),
    [
        ("frost", "heating", True),
        ("frost", "frost", False),
        ("frost", "off", False),
        ("frost", "unavailable", False),
        ("stairwell", "heating", True),
        ("stairwell", "frost", False),
        ("stairwell", None, True),
        # one of the bath's two thermostats heats, the other is at frost (a mean of 9.5 °C)
        ("stairwell", "mixed", True),
    ],
)
async def test_how_warm_a_room_usually_is_is_learnt_only_while_the_house_is_heated(
    hass: HomeAssistant, entry, freezer, living: str, bath: str | None, learnt: bool
) -> None:
    """A holiday or a summer with every thermostat off or at frost would teach a colder level (a
    window then hidden for days); a house without thermostats is always taken as heated."""
    rooms = [dict(room) for room in entry.options["rooms"]]
    if living == "stairwell":
        rooms[0][ROOM_CLIMATES] = []
    if bath is None:
        rooms[1][ROOM_CLIMATES] = []
    if bath == "mixed":
        rooms[1][ROOM_CLIMATES] = ["climate.bath_trv", "climate.bath_floor"]
    hass.config_entries.async_update_entry(entry, options={**entry.options, "rooms": rooms})
    coordinator = await _setup(hass, entry, freezer, setpoint=7.0)
    room_learner = coordinator.learner.room(rooms[0]["area_id"])
    room_learner.unheated_since = _at(11, 5).isoformat()
    room_learner.level_samples = []
    if bath == "frost":
        set_climate(hass, "climate.bath_trv", 22.0, 7.0)
    elif bath == "off":
        hass.states.async_set("climate.bath_trv", "off", {"current_temperature": 22.0, "temperature": 24.0, "hvac_action": "off"})
    elif bath == "unavailable":
        hass.states.async_set("climate.bath_trv", "unavailable")
    elif bath == "mixed":
        set_climate(hass, "climate.bath_trv", 22.0, 7.0)
        set_climate(hass, "climate.bath_floor", 22.0, 12.0)
    freezer.move_to(_at(11, 9))
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len(room_learner.level_samples) == (1 if learnt else 0)


def test_the_usual_level_does_not_age_while_the_house_is_not_heated() -> None:
    learner = HouseLearner()
    room = learner.room("stairs")
    room.level_samples = [[(START - timedelta(hours=hour)).isoformat(), 21.0] for hour in range(1, 25)]
    # eight days with every thermostat off or at frost, a sample every 5 minutes
    holiday = [START + STEP * step for step in range(8 * 24 * 12)]
    for moment in holiday:
        learner.hold_levels(moment, False)
    end = holiday[-1]
    assert (room.typical_level(end), room.level_count(end)) == (21.0, 24)
    assert HouseLearner.from_dict(learner.to_dict()).level_held_at == end.isoformat()
    # heated again: the samples age from here on
    learner.hold_levels(end + STEP, True)
    assert learner.level_held_at is None
    stored = list(room.level_samples)
    learner.hold_levels(end + 2 * STEP, False)
    # a gap longer than LEVEL_HOLD_GAP (Home Assistant stopped) is not known to be unheated
    learner.hold_levels(end + 2 * STEP + LEVEL_HOLD_GAP + STEP, False)
    assert room.level_samples == stored
    learner.hold_levels(end + 4 * STEP + LEVEL_HOLD_GAP, False)
    assert room.level_samples[-1][0] == (datetime.fromisoformat(stored[-1][0]) + STEP).isoformat()
    # stored by another version: nothing moves
    learner.level_held_at = "yesterday"
    learner.hold_levels(end + 5 * STEP + LEVEL_HOLD_GAP, False)
    assert room.level_samples[-1][0] == (datetime.fromisoformat(stored[-1][0]) + STEP).isoformat()
    # nor with a clock set back
    learner.hold_levels(end + 6 * STEP + LEVEL_HOLD_GAP, False)
    held = list(room.level_samples)
    learner.hold_levels(end + 5 * STEP + LEVEL_HOLD_GAP, False)
    assert room.level_samples == held
    broken = RoomLearner(level_samples=[["yesterday", 21.0]])
    broken.shift_level(STEP)
    assert broken.level_samples == []


def test_a_level_the_history_cannot_learn_is_kept_from_the_live_learner() -> None:
    """A level held over a holiday longer than the recorder keeps is not in the history."""
    live = HouseLearner()
    live.room("stairs").level_samples = [[(START - timedelta(hours=hour)).isoformat(), 21.0] for hour in range(1, 25)]
    live.room("hall").level_samples = [[(START - timedelta(hours=hour)).isoformat(), 20.0] for hour in range(1, 25)]
    replayed = HouseLearner()
    replayed.room("stairs").level_samples = [[(START - timedelta(hours=hour)).isoformat(), 19.0] for hour in range(1, 3)]
    replayed.room("hall").level_samples = [[(START - timedelta(hours=hour)).isoformat(), 19.5] for hour in range(1, 25)]
    live.room("gone").level_samples = list(live.room("stairs").level_samples)
    replayed.keep_levels(live, START, {"stairs", "hall"})
    # the stairs had too few samples in the history, the hall keeps what the history learnt
    assert (replayed.room("stairs").typical_level(START), replayed.room("hall").typical_level(START)) == (21.0, 19.5)
    # a room no longer counted from its level (or removed) is not brought back
    assert "gone" not in replayed.rooms
    replayed.room("stairs").level_samples.clear()
    assert live.room("stairs").level_count(START) == 24


async def test_the_level_is_held_while_every_thermostat_is_at_frost(hass: HomeAssistant, entry, freezer) -> None:
    rooms = [dict(room) for room in entry.options["rooms"]]
    rooms[0][ROOM_CLIMATES] = []
    hass.config_entries.async_update_entry(entry, options={**entry.options, "rooms": rooms})
    coordinator = await _setup(hass, entry, freezer)
    room_learner = coordinator.learner.room(rooms[0]["area_id"])
    room_learner.level_samples = [[(_at(11, 9) - timedelta(hours=hour)).isoformat(), 21.0] for hour in range(1, 25)]
    stored = list(room_learner.level_samples)
    set_climate(hass, "climate.bath_trv", 22.0, 7.0)
    for minute in (0, 5):
        freezer.move_to(_at(11, 9, minute))
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert room_learner.level_samples == [[(datetime.fromisoformat(at) + STEP).isoformat(), value] for at, value in stored]


def test_a_room_unheated_for_a_while_is_noted() -> None:
    room = RoomLearner()
    room.track_unheated(START, True)
    room.track_unheated(START + STEP, True)
    assert room.unheated_since == START.isoformat()
    assert not room.kept_unheated(START + timedelta(hours=3) - STEP)
    assert room.kept_unheated(START + timedelta(hours=3))
    assert RoomLearner.from_dict(room.to_dict()).kept_unheated(START + timedelta(hours=3))
    # not of a later time, nor stored by another version
    assert not room.kept_unheated(START - STEP)
    assert not RoomLearner(unheated_since="yesterday").kept_unheated(START)
    room.track_unheated(START + timedelta(hours=4), False)
    assert room.unheated_since is None


async def test_a_contact_or_a_thermostat_that_does_not_answer_starts_the_wait_again(hass: HomeAssistant, entry, freezer) -> None:
    coordinator = await _setup(hass, entry, freezer, setpoint=7.0)
    room_learner = coordinator.learner.room(coordinator.options["rooms"][0]["area_id"])
    assert room_learner.unheated_since is not None

    async def refresh(minute: int) -> None:
        freezer.move_to(_at(10, 22, minute))
        await coordinator.async_refresh()
        await hass.async_block_till_done()

    hass.states.async_set(WINDOW, "on")
    await refresh(0)
    assert room_learner.unheated_since is None
    hass.states.async_set(WINDOW, "off")
    await refresh(5)
    assert room_learner.unheated_since == _at(10, 22, 5).isoformat()
    hass.states.async_set("climate.living_trv", "unavailable")
    await refresh(10)
    assert room_learner.unheated_since is None
