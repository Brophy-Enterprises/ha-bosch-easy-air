"""Sensor platform for Bosch EasyAir."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api import EasyAirThermostat
from .coordinator import BoschEasyAirDataUpdateCoordinator
from .entity import BoschEasyAirEntity


@dataclass(frozen=True, kw_only=True)
class BoschEasyAirSensorDescription(SensorEntityDescription):
    """Describe a Bosch EasyAir sensor and how to read it from the state."""

    value_fn: Callable[[EasyAirThermostat], Any]
    attributes_fn: Callable[[EasyAirThermostat], dict[str, Any]] | None = None


HVAC_ACTIONS = ["off", "idle", "heating", "cooling", "fan"]

SENSORS: tuple[BoschEasyAirSensorDescription, ...] = (
    # The climate entity carries hvac_action as an attribute, and the logbook
    # only records state changes, so a heat or cool call starting and ending
    # never shows up in Activity. An enum sensor has no unit and no state
    # class, so the logbook does record it: "HVAC action -> Heating".
    BoschEasyAirSensorDescription(
        key="hvac_action",
        translation_key="hvac_action",
        device_class=SensorDeviceClass.ENUM,
        options=HVAC_ACTIONS,
        value_fn=lambda device: device.hvac_action,
    ),
    # Temperature and humidity are exposed as real sensors (not only as
    # climate attributes) so downstream integrations that pick inputs by
    # sensor domain and device class -- Thermal Comfort, statistics, the
    # history graph -- can use them. The unit comes from the thermostat
    # itself, so it is set per entity rather than on the description.
    BoschEasyAirSensorDescription(
        key="temperature",
        translation_key="temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda device: device.current_temperature,
    ),
    BoschEasyAirSensorDescription(
        key="humidity",
        translation_key="humidity",
        device_class=SensorDeviceClass.HUMIDITY,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        value_fn=lambda device: device.humidity,
    ),
    # ``stage`` is the equipment stage field the cloud reports and that
    # ``_hvac_action`` treats as "something is running" when non-zero. Live
    # data shows 0/1 so far; its full vocabulary (second compressor stage,
    # aux/emergency heat) has not been captured, so no meaning is assigned.
    # It is numeric so the history panel graphs it rather than drawing a
    # timeline, and diagnostic so an unlabelled "Stage" stays off
    # auto-generated dashboards. A value that does not parse reads as
    # unknown rather than failing the state write.
    BoschEasyAirSensorDescription(
        key="stage",
        translation_key="stage",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda device: _as_int(device.stage),
        attributes_fn=lambda device: {"power": device.power},
    ),
)


def _as_int(value: str | None) -> int | None:
    """Return ``value`` as an integer, or ``None`` if it is absent or not one."""
    if value is None:
        return None
    try:
        return int(float(value))
    except ValueError:
        return None


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Bosch EasyAir sensor entities."""
    coordinator: BoschEasyAirDataUpdateCoordinator = entry.runtime_data
    async_add_entities(
        BoschEasyAirSensor(coordinator, device_id, description)
        for device_id in coordinator.data
        for description in SENSORS
    )


class BoschEasyAirSensor(BoschEasyAirEntity, SensorEntity):
    """A read-only value reported by an EasyAir thermostat."""

    entity_description: BoschEasyAirSensorDescription

    def __init__(
        self,
        coordinator: BoschEasyAirDataUpdateCoordinator,
        device_id: str,
        description: BoschEasyAirSensorDescription,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, device_id, unique_id_suffix=description.key)
        self.entity_description = description

    @property
    def native_unit_of_measurement(self) -> str | None:
        """Return the unit, taking temperature from the thermostat itself."""
        if self.entity_description.device_class is SensorDeviceClass.TEMPERATURE:
            return self._device.temperature_unit
        return self.entity_description.native_unit_of_measurement

    @property
    def native_value(self) -> Any:
        """Return the sensor value."""
        return self.entity_description.value_fn(self._device)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return any supporting raw fields for this sensor."""
        if (attributes_fn := self.entity_description.attributes_fn) is None:
            return None
        return attributes_fn(self._device)
