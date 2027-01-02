"""The repairs of the thermostat control: thermostats, valves and the heating plant that do not take what was set."""
from __future__ import annotations

from homeassistant.helpers import issue_registry as ir

from ..const import DOMAIN, ROOM_AREA, ROOM_CLIMATES
from .rooms import controlled_rooms

ISSUE = "thermostat_not_accepting"
ISSUE_VALVE = "valve_not_keeping"
ISSUE_PLANT = "plant_not_keeping"
ISSUE_BOILER = "boiler_not_answering"


class ControllerIssues:
    """The repairs of the thermostat control."""

    def rejecting(self) -> list[str]:
        """The thermostats that do not take the setpoints sent."""
        if not self.enabled:
            return []
        return sorted(
            entity_id
            for config in controlled_rooms(self.coordinator.options)
            for entity_id, thermostat in self.room(config[ROOM_AREA]).thermostats.items()
            if thermostat.rejecting and entity_id in config[ROOM_CLIMATES]
        )

    def _update_issue(self) -> None:
        self._update_valve_issue()
        issue_id = f"{ISSUE}_{self.entry_id}"
        if rejecting := self.rejecting():
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE,
                translation_placeholders={"thermostats": ", ".join(rejecting)},
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    def _update_plant_issues(self) -> None:
        for key, entity_id in ((ISSUE_PLANT, self.plant.not_kept), (ISSUE_BOILER, self.plant.not_answering)):
            issue_id = f"{key}_{self.entry_id}"
            if entity_id:
                ir.async_create_issue(
                    self.hass,
                    DOMAIN,
                    issue_id,
                    is_fixable=False,
                    severity=ir.IssueSeverity.WARNING,
                    translation_key=key,
                    translation_placeholders={"entity": entity_id},
                )
            else:
                ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    def _update_valve_issue(self) -> None:
        issue_id = f"{ISSUE_VALVE}_{self.entry_id}"
        areas = {room[ROOM_AREA] for room in controlled_rooms(self.coordinator.options)} if self.enabled else set()
        if valves := self.valves.not_keeping(areas):
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_VALVE,
                translation_placeholders={"valves": ", ".join(valves)},
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
