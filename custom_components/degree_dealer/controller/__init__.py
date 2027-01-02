"""Thermostat control: works out each room's target and writes it to the room's thermostats.

Nothing is written until the *Control thermostats* switch is on. The coordinator runs it after each
calculation (every 5 minutes); a change by the user (a room's temperature, the house mode, the
switch) runs it at once. The targets go back into the learning (coordinator._room).
"""
from .rooms import OFFSET_MAX, SENSOR_SILENT, controlled_rooms, has_thermostats, room_unique_id
from .issues import ISSUE, ISSUE_BOILER, ISSUE_PLANT, ISSUE_VALVE
from .controller import ThermostatController, control_store, heating_after

__all__ = [
    "ISSUE",
    "ISSUE_BOILER",
    "ISSUE_PLANT",
    "ISSUE_VALVE",
    "OFFSET_MAX",
    "SENSOR_SILENT",
    "ThermostatController",
    "control_store",
    "controlled_rooms",
    "has_thermostats",
    "heating_after",
    "room_unique_id",
]
