"""Binary sensor platform for the WOOW GL.iNet integration: is the router on line."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import MODE_ROUTER
from .coordinator import GlinetCoordinator
from .entity import GlinetEntity
from .feed import internet_links


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback) -> None:
    """Only in router mode: in AP / repeater mode the router has no WAN of its own to be on line through."""
    coordinator: GlinetCoordinator = entry.runtime_data.coordinator
    if coordinator.data.mode == MODE_ROUTER:
        async_add_entities([GlinetInternetSensor(coordinator)])


class GlinetInternetSensor(GlinetEntity, BinarySensorEntity):
    """有沒有連上網際網路（任何一個在用的上網介面通了就算）；屬性列出是走哪個介面。"""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_translation_key = "internet"

    def __init__(self, coordinator: GlinetCoordinator) -> None:
        super().__init__(coordinator, f"{coordinator.config_entry.entry_id}_internet")

    @property
    def is_on(self) -> bool:
        return bool(internet_links(self.coordinator.data.system or {}))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"links": internet_links(self.coordinator.data.system or {})}
