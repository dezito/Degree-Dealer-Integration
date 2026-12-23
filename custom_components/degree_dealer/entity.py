"""Base entity for Degree Dealer."""
from __future__ import annotations

from homeassistant.exceptions import Unauthorized, UnknownUser
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MANUFACTURER
from .coordinator import DegreeDealerCoordinator


class DegreeDealerEntity(CoordinatorEntity[DegreeDealerCoordinator]):
    """Common Degree Dealer entity: name from translations, one device per entry."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: DegreeDealerCoordinator, key: str) -> None:
        super().__init__(coordinator)
        entry = coordinator.entry
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_translation_key = key
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
            manufacturer=MANUFACTURER,
            model="Degree Dealer",
            entry_type=DeviceEntryType.SERVICE,
        )


class DegreeDealerAdminEntity(DegreeDealerEntity):
    """An entity only an administrator may change: button.press and switch.turn_on are not admin checked by Home Assistant."""

    async def _async_require_admin(self) -> None:
        context = self._context
        if context is None or not context.user_id:
            return  # no user: an automation (the owner's), as for an admin service
        user = await self.hass.auth.async_get_user(context.user_id)
        if user is None:
            raise UnknownUser(context=context)
        if not user.is_admin:
            raise Unauthorized(context=context)
