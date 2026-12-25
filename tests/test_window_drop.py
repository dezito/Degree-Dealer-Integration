"""An open window seen from a fall of the room temperature (also a window without a contact)."""
from __future__ import annotations

from datetime import datetime, timedelta
import math
from zoneinfo import ZoneInfo

from homeassistant.core import HomeAssistant
from homeassistant.helpers.template import Template

from custom_components.degree_dealer import dashboard as dd
from custom_components.degree_dealer.learning import DROP_HOLD, RoomLearner

from .conftest import set_climate, set_plant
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


async def _setup(hass: HomeAssistant, entry, freezer):  # type: ignore[no-untyped-def]
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "control_mode": "supply", "night_start": "21:00:00", "night_end": "07:00:00"}
    )
    freezer.move_to(_at(10, 20, 45))
    set_plant(hass, outdoor=0.0)
    set_climate(hass, "climate.living_trv", 21.0, 21.0, "heating")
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
    assert "Open (temperature drop)" in Template(room_text, hass).async_render(parse_result=False)
    # and the night leaves the room out, as with a contact
    assert coordinator.learner.night is not None and coordinator.learner.night["opened"] == [living]

    # 30 minutes after the fall the room is closed again
    freezer.move_to(_at(10, 21, 15) + DROP_HOLD)
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    room = hass.states.get(INDOOR).attributes["rooms"][0]
    assert (room["window_open"], room["window_drop"]) == (False, False)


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
