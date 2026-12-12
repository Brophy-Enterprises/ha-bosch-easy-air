"""Switch platform for Bosch EasyAir."""
from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import BoschEasyAirDataUpdateCoordinator
from .entity import BoschEasyAirEntity, translate_api_errors


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Bosch EasyAir switch entities."""
    coordinator: BoschEasyAirDataUpdateCoordinator = entry.runtime_data
    async_add_entities(
        BoschEasyAirFanSwitch(coordinator, device_id)
        for device_id in coordinator.data
    )


class BoschEasyAirFanSwitch(BoschEasyAirEntity, SwitchEntity):
    """The fan setting: on (continuous circulation) or auto.

    Writes go to the same ``/control/fan`` endpoint the EasyAir app uses.
    Reads are the hard part: the status payload never reports the setting,
    only ``fanstatus`` (whether the blower is running). So the state shown
    here is the setting as last pinned down -- by a write from this entity, or
    by ``api._fan_setting`` whenever a poll is unambiguous (blower stopped
    means auto; blower running with no heat/cool call means on). A poll that
    cannot tell leaves the state alone. ``assumed_state`` is set because the
    state can be stale through a heat/cool call, and so Home Assistant shows
    explicit on/off controls instead of a toggle that claims to know.
    """

    _attr_translation_key = "fan_circulation"
    _attr_assumed_state = True

    def __init__(
        self, coordinator: BoschEasyAirDataUpdateCoordinator, device_id: str
    ) -> None:
        """Initialize the fan switch from whatever the first poll pinned down."""
        super().__init__(coordinator, device_id, unique_id_suffix="fan")
        self._setting = self._device.fan_setting

    @callback
    def _handle_coordinator_update(self) -> None:
        """Take the setting from the poll when it is unambiguous."""
        device = self.coordinator.data.get(self._device_id)
        if device is not None and device.fan_setting is not None:
            self._setting = device.fan_setting
        super()._handle_coordinator_update()

    @property
    def is_on(self) -> bool | None:
        """Return the fan setting, or unknown if nothing has pinned it down."""
        return self._setting

    @translate_api_errors
    async def async_turn_on(self, **kwargs: Any) -> None:
        """Set the fan to on (continuous circulation)."""
        await self.coordinator.async_set_fan(self._device_id, True)
        self._setting = True
        self.async_write_ha_state()

    @translate_api_errors
    async def async_turn_off(self, **kwargs: Any) -> None:
        """Set the fan back to auto."""
        await self.coordinator.async_set_fan(self._device_id, False)
        self._setting = False
        self.async_write_ha_state()
