"""Tests for the Bosch EasyAir data coordinator."""

from __future__ import annotations

import asyncio
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, Mock

from homeassistant.const import UnitOfTemperature

from custom_components.bosch_easyair.api import EasyAirThermostat
from custom_components.bosch_easyair.coordinator import (
    BoschEasyAirDataUpdateCoordinator,
)

DEVICE_ID = "001122aabbcc"


def _thermostat() -> EasyAirThermostat:
    """Return a cooling thermostat state."""
    return EasyAirThermostat(
        id=DEVICE_ID,
        name="Bosch EasyAir",
        model="BCC110",
        serial_number=DEVICE_ID,
        firmware_version=None,
        wifi_firmware_version=None,
        current_temperature=70.0,
        target_temperature=75.0,
        target_temperature_low=65.0,
        target_temperature_high=75.0,
        min_temperature=None,
        max_temperature=None,
        humidity=None,
        temperature_unit=UnitOfTemperature.FAHRENHEIT,
        hvac_mode="cool",
        hvac_action="cooling",
        available_modes=["off", "cool", "heat", "auto"],
        raw={"mode": "1"},
    )


def _coordinator(
    data: dict[str, EasyAirThermostat] | None,
) -> BoschEasyAirDataUpdateCoordinator:
    """Return a real coordinator over a mocked Home Assistant and client.

    Going through ``__init__`` (rather than ``object.__new__``) keeps these
    tests honest about what the coordinator needs from Home Assistant, and
    exercises the explicit ``config_entry`` pass-through.
    """
    hass = MagicMock()
    hass.loop = asyncio.get_running_loop()
    coordinator = BoschEasyAirDataUpdateCoordinator(hass, Mock(), Mock())
    coordinator.data = data
    coordinator.async_set_updated_data = Mock()
    coordinator.async_request_refresh = AsyncMock()
    return coordinator


class SetHvacModeTest(IsolatedAsyncioTestCase):
    """Verify HVAC mode writes update Home Assistant immediately."""

    async def test_successful_command_publishes_requested_mode(self) -> None:
        """Do not overwrite an accepted mode with an immediate stale poll."""
        coordinator = _coordinator({DEVICE_ID: _thermostat()})
        coordinator.client.async_set_hvac_mode = AsyncMock(return_value="off")

        await coordinator.async_set_hvac_mode(DEVICE_ID, "off")

        coordinator.client.async_set_hvac_mode.assert_awaited_once_with(
            DEVICE_ID, "off"
        )
        coordinator.async_request_refresh.assert_not_awaited()
        updated = coordinator.async_set_updated_data.call_args.args[0][DEVICE_ID]
        self.assertEqual(updated.hvac_mode, "off")
        self.assertEqual(updated.hvac_action, "off")
        self.assertIsNone(updated.target_temperature)
        self.assertEqual(updated.raw["mode"], "0")


class SetFanTest(IsolatedAsyncioTestCase):
    """Verify fan writes reach the client without faking the running status."""

    async def test_command_is_forwarded_without_publishing(self) -> None:
        """``fanstatus`` is the blower's running status, so it is not guessed."""
        coordinator = _coordinator({DEVICE_ID: _thermostat()})
        coordinator.client.async_set_fan = AsyncMock()

        await coordinator.async_set_fan(DEVICE_ID, True)

        coordinator.client.async_set_fan.assert_awaited_once_with(DEVICE_ID, True)
        coordinator.async_set_updated_data.assert_not_called()
        coordinator.async_request_refresh.assert_not_awaited()
        # The published state is untouched; the switch owns the optimistic
        # setting and the next poll reconciles fanstatus.
        self.assertEqual(coordinator.data[DEVICE_ID], _thermostat())
