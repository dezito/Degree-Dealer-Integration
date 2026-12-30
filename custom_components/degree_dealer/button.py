"""Buttons: start over from the recorder history, export the history or a debug file, and drop the edits made to the dashboard."""
from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import DegreeDealerConfigEntry
from .const import CONF_DASHBOARD
from .dashboard import async_reset_dashboard
from .debug_export import async_export_debug, async_notify_debug
from .entity import DegreeDealerAdminEntity
from .history_export import async_export_history, async_notify_history

# the entities read the coordinator's data and change only the integration's own settings
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: DegreeDealerConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    entities: list[ButtonEntity] = [
        LearnFromHistoryButton(entry.runtime_data),
        ExportHistoryButton(entry.runtime_data),
        ExportDebugButton(entry.runtime_data),
    ]
    if entry.runtime_data.options[CONF_DASHBOARD]:
        entities.append(ResetDashboardButton(entry.runtime_data))
    async_add_entities(entities)


class LearnFromHistoryButton(DegreeDealerAdminEntity, ButtonEntity):
    """Forget what was learnt and learn again from everything the recorder has (administrators only: it replaces the learning)."""

    def __init__(self, coordinator) -> None:  # type: ignore[no-untyped-def]
        super().__init__(coordinator, "learn_from_history")

    @property
    def available(self) -> bool:
        return not self.coordinator.history_running

    async def async_press(self) -> None:
        await self._async_require_admin()
        self.coordinator.entry.async_create_background_task(
            self.hass, self.coordinator.async_learn_from_history(), "degree_dealer learn from history"
        )


class ExportDebugButton(DegreeDealerAdminEntity, ButtonEntity):
    """Write the debug file (diagnostics and the last 3 days of history) and show a download link (administrators only:
    the file holds the setup and the rooms' history)."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator) -> None:  # type: ignore[no-untyped-def]
        super().__init__(coordinator, "export_debug")

    async def async_press(self) -> None:
        await self._async_require_admin()
        name = await async_export_debug(self.hass, self.coordinator)
        await async_notify_debug(self.hass, self.coordinator, name)


class ExportHistoryButton(DegreeDealerAdminEntity, ButtonEntity):
    """Write the days and the nights as CSV files for a spreadsheet and show a download link (administrators only: the
    history tells when the house was kept cold)."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator) -> None:  # type: ignore[no-untyped-def]
        super().__init__(coordinator, "export_history")

    async def async_press(self) -> None:
        await self._async_require_admin()
        files = await async_export_history(self.hass, self.coordinator)
        await async_notify_history(self.hass, self.coordinator, files)


class ResetDashboardButton(DegreeDealerAdminEntity, ButtonEntity):
    """Throw away the edits made to the sidebar dashboard in the UI (administrators only): the generated one is shown
    again, with what a newer version adds."""

    # under Diagnostic on the device, as BattMind's and Cable Juice Planner's
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator) -> None:  # type: ignore[no-untyped-def]
        super().__init__(coordinator, "reset_dashboard")

    async def async_press(self) -> None:
        await self._async_require_admin()
        await async_reset_dashboard(self.hass, self.coordinator.entry.title)
