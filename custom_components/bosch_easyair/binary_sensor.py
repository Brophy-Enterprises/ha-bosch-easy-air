"""Binary sensor platform for Bosch EasyAir."""
from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import BoschEasyAirDataUpdateCoordinator
from .entity import BoschEasyAirEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Bosch EasyAir binary sensor entities."""
    coordinator: BoschEasyAirDataUpdateCoordinator = entry.runtime_data
    async_add_entities(
        BoschEasyAirFanRunningSensor(coordinator, device_id)
        for device_id in coordinator.data
    )


class BoschEasyAirFanRunningSensor(BoschEasyAirEntity, BinarySensorEntity):
    """Whether the blower is currently running.

    This is what the ``fanstatus`` status field reports: it follows the
    equipment through heat/cool calls with the fan on auto, and stays on
    between calls only when the fan setting is on. The on/auto *setting*
    itself is the fan circulation switch.
    """

    _attr_translation_key = "fan_running"
    _attr_device_class = BinarySensorDeviceClass.RUNNING

    def __init__(
        self, coordinator: BoschEasyAirDataUpdateCoordinator, device_id: str
    ) -> None:
        """Initialize the fan running sensor."""
        super().__init__(coordinator, device_id, unique_id_suffix="fan_running")

    @property
    def is_on(self) -> bool | None:
        """Return whether the blower is running, or unknown if not reported."""
        return self._device.fan_running
