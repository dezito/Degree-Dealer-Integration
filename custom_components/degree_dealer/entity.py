"""Base entity for Degree Dealer."""
from __future__ import annotations

from typing import Any

from homeassistant.const import EntityCategory
from homeassistant.exceptions import ServiceValidationError, Unauthorized, UnknownUser
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    CONF_NIGHT_END,
    CONF_NIGHT_START,
    CONF_RETURN_LIMIT_MAX,
    CONF_RETURN_LIMIT_MIN,
    CONF_ROOMS,
    CONF_SUPPLY_MAX,
    CONF_SUPPLY_MIN,
    DOMAIN,
    MANUFACTURER,
    ROOM_AREA,
)
from .control import RoomControl
from .controller import ThermostatController, room_unique_id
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


class DegreeDealerRoomEntity(DegreeDealerEntity):
    """An entity of one controlled room, named after its area."""

    def __init__(self, coordinator: DegreeDealerCoordinator, area_id: str, key: str) -> None:
        super().__init__(coordinator, key)
        self.area_id, self.key = area_id, key
        self._attr_unique_id = room_unique_id(coordinator.entry.entry_id, area_id, key)
        area = ar.async_get(coordinator.hass).async_get_area(area_id)
        self._attr_translation_placeholders = {"room": area.name if area else area_id}

    @property
    def controller(self) -> ThermostatController:
        return self.coordinator.control

    @property
    def room(self) -> RoomControl:
        return self.controller.room(self.area_id)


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


class DegreeDealerSettingEntity(DegreeDealerAdminEntity):
    """One of the entry's options as an entity: the same value as under Configure."""

    _attr_entity_category = EntityCategory.CONFIG

    @property
    def setting(self) -> Any:
        return self.coordinator.options.get(self._attr_translation_key)

    async def _async_set_setting(self, value: Any) -> None:
        """Store it (None: none chosen); the update listener applies it."""
        await self._async_require_admin()
        key = self._attr_translation_key
        entry = self.coordinator.entry
        if error := settings_error({**self.coordinator.options, key: value}, key):
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key=error)
        options = {name: item for name, item in entry.options.items() if name != key}
        self.hass.config_entries.async_update_entry(entry, options=options if value is None else {**options, key: value})


class DegreeDealerRoomSettingEntity(DegreeDealerRoomEntity, DegreeDealerAdminEntity):
    """One of a room's settings under Configure as an entity. The entry reloads: the room's entities follow it."""

    _attr_entity_category = EntityCategory.CONFIG

    @property
    def setting(self) -> Any:
        rooms = self.coordinator.options[CONF_ROOMS]
        return next((room.get(self.key) for room in rooms if room[ROOM_AREA] == self.area_id), None)

    async def _async_set_setting(self, value: Any) -> None:
        await self._async_require_admin()
        key = self.key
        entry = self.coordinator.entry
        rooms = []
        for room in self.coordinator.options[CONF_ROOMS]:
            if room[ROOM_AREA] == self.area_id:
                room = {name: item for name, item in room.items() if name != key}
                if value is not None:
                    room[key] = value
            rooms.append(room)
        self.hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_ROOMS: rooms})


def settings_error(options: dict[str, Any], key: str) -> str | None:
    """What the settings page rejects too: a night of no length, a lowest limit above the highest."""
    if key in (CONF_NIGHT_START, CONF_NIGHT_END) and options[CONF_NIGHT_START] == options[CONF_NIGHT_END]:
        return "night_empty"
    for low, high in ((CONF_SUPPLY_MIN, CONF_SUPPLY_MAX), (CONF_RETURN_LIMIT_MIN, CONF_RETURN_LIMIT_MAX)):
        if key in (low, high) and float(options[low]) >= float(options[high]):
            return "limits_reversed"
    return None
