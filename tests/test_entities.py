"""Tests for the Bosch EasyAir sensor, binary sensor and switch entities."""

from __future__ import annotations

from dataclasses import replace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock

from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfTemperature
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.bosch_easyair import binary_sensor, sensor, switch
from custom_components.bosch_easyair.api import (
    EasyAirConnectionError,
    EasyAirInvalidInputError,
    EasyAirThermostat,
)
from custom_components.bosch_easyair.binary_sensor import (
    BoschEasyAirFanRunningSensor,
)
from custom_components.bosch_easyair.climate import BoschEasyAirClimate
from custom_components.bosch_easyair.const import DOMAIN
from custom_components.bosch_easyair.sensor import SENSORS, BoschEasyAirSensor
from custom_components.bosch_easyair.switch import BoschEasyAirFanSwitch

DEVICE_ID = "001122aabbcc"


def _thermostat(**overrides) -> EasyAirThermostat:
    """Return an idle thermostat whose fan setting is pinned to auto."""
    thermostat = EasyAirThermostat(
        id=DEVICE_ID,
        name="Hallway",
        model="BCC110",
        serial_number=DEVICE_ID,
        firmware_version="1.2.3",
        wifi_firmware_version=None,
        current_temperature=70.5,
        target_temperature=75.0,
        target_temperature_low=65.0,
        target_temperature_high=75.0,
        min_temperature=None,
        max_temperature=None,
        humidity=41,
        temperature_unit=UnitOfTemperature.FAHRENHEIT,
        hvac_mode="cool",
        hvac_action="idle",
        available_modes=["off", "cool", "heat", "auto"],
        raw={"mode": "1", "fanstatus": "0", "stage": "0", "power": "0"},
        fan_running=False,
        fan_setting=False,
        stage="0",
        power="0",
    )
    return replace(thermostat, **overrides) if overrides else thermostat


def _coordinator(thermostat: EasyAirThermostat | None) -> Mock:
    """Return a coordinator stand-in exposing one thermostat (or none)."""
    coordinator = Mock()
    coordinator.data = {} if thermostat is None else {DEVICE_ID: thermostat}
    coordinator.last_update_success = True
    coordinator.async_set_fan = AsyncMock()
    return coordinator


def _sensor(key: str, thermostat: EasyAirThermostat) -> BoschEasyAirSensor:
    """Return the sensor entity for ``key``."""
    description = next(d for d in SENSORS if d.key == key)
    return BoschEasyAirSensor(_coordinator(thermostat), DEVICE_ID, description)


def _switch(thermostat: EasyAirThermostat) -> BoschEasyAirFanSwitch:
    """Return a fan switch whose state writes are captured, not sent to hass."""
    entity = BoschEasyAirFanSwitch(_coordinator(thermostat), DEVICE_ID)
    entity.async_write_ha_state = Mock()
    return entity


def _publish(entity, thermostat: EasyAirThermostat | None) -> None:
    """Simulate the coordinator publishing ``thermostat`` (or dropping it)."""
    entity.coordinator.data = {} if thermostat is None else {DEVICE_ID: thermostat}
    entity._handle_coordinator_update()


class SensorTest(TestCase):
    """Verify the sensors expose what Thermal Comfort and friends need."""

    def test_temperature_sensor_has_device_class_and_device_unit(self) -> None:
        """Temperature is a real temperature sensor in the thermostat's unit."""
        entity = _sensor("temperature", _thermostat())

        self.assertEqual(entity.device_class, SensorDeviceClass.TEMPERATURE)
        self.assertEqual(entity.state_class, SensorStateClass.MEASUREMENT)
        self.assertEqual(
            entity.native_unit_of_measurement, UnitOfTemperature.FAHRENHEIT
        )
        self.assertEqual(entity.native_value, 70.5)
        self.assertEqual(entity.unique_id, f"{DOMAIN}_{DEVICE_ID}_temperature")

    def test_temperature_unit_follows_thermostat(self) -> None:
        """A Celsius thermostat yields a Celsius sensor."""
        entity = _sensor(
            "temperature",
            _thermostat(temperature_unit=UnitOfTemperature.CELSIUS),
        )

        self.assertEqual(entity.native_unit_of_measurement, UnitOfTemperature.CELSIUS)

    def test_humidity_sensor(self) -> None:
        """Humidity is a percentage humidity sensor."""
        entity = _sensor("humidity", _thermostat())

        self.assertEqual(entity.device_class, SensorDeviceClass.HUMIDITY)
        self.assertEqual(entity.native_unit_of_measurement, PERCENTAGE)
        self.assertEqual(entity.native_value, 41)

    def test_stage_sensor_is_numeric_and_diagnostic(self) -> None:
        """Stage graphs as a number and stays off default dashboards."""
        entity = _sensor("stage", _thermostat(stage="2", power="1"))

        self.assertEqual(entity.native_value, 2)
        self.assertEqual(entity.state_class, SensorStateClass.MEASUREMENT)
        self.assertEqual(entity.entity_category, EntityCategory.DIAGNOSTIC)
        self.assertEqual(entity.extra_state_attributes, {"power": "1"})

    def test_stage_sensor_tolerates_unparseable_values(self) -> None:
        """A non-numeric stage reads as unknown rather than failing the write."""
        self.assertIsNone(_sensor("stage", _thermostat(stage="aux")).native_value)
        self.assertIsNone(_sensor("stage", _thermostat(stage=None)).native_value)

    def test_missing_humidity_is_none(self) -> None:
        """Fields absent from the payload read as unknown."""
        self.assertIsNone(_sensor("humidity", _thermostat(humidity=None)).native_value)

    def test_hvac_action_sensor_is_a_loggable_enum(self) -> None:
        """No unit and no state class, so the logbook records its changes."""
        entity = _sensor("hvac_action", _thermostat(hvac_action="heating"))

        self.assertEqual(entity.device_class, SensorDeviceClass.ENUM)
        self.assertIsNone(entity.state_class)
        self.assertIsNone(entity.native_unit_of_measurement)
        self.assertIsNone(entity.entity_category)
        self.assertEqual(entity.native_value, "heating")
        self.assertEqual(
            entity.options, ["off", "idle", "heating", "cooling", "fan"]
        )

    def test_hvac_action_sensor_reports_unknown_when_undetermined(self) -> None:
        """An auto-mode call the API could not name is unknown, not idle."""
        self.assertIsNone(
            _sensor("hvac_action", _thermostat(hvac_action=None)).native_value
        )


class FanRunningSensorTest(TestCase):
    """Verify the binary sensor reports the blower's running status."""

    def test_reports_fanstatus(self) -> None:
        """is_on mirrors fan_running, including unknown."""
        for fan_running in (True, False, None):
            with self.subTest(fan_running=fan_running):
                entity = BoschEasyAirFanRunningSensor(
                    _coordinator(_thermostat(fan_running=fan_running)), DEVICE_ID
                )
                self.assertEqual(entity.is_on, fan_running)

    def test_device_class_and_unique_id(self) -> None:
        """It is a running-class sensor with its own unique id."""
        entity = BoschEasyAirFanRunningSensor(_coordinator(_thermostat()), DEVICE_ID)

        self.assertEqual(entity.device_class, BinarySensorDeviceClass.RUNNING)
        self.assertEqual(entity.unique_id, f"{DOMAIN}_{DEVICE_ID}_fan_running")


class FanSwitchTest(IsolatedAsyncioTestCase):
    """Verify the switch tracks the inferred fan setting and writes through."""

    def test_initial_state_comes_from_first_poll(self) -> None:
        """A pinned-down setting is adopted; an ambiguous one is unknown."""
        self.assertFalse(_switch(_thermostat(fan_setting=False)).is_on)
        self.assertTrue(_switch(_thermostat(fan_setting=True)).is_on)
        self.assertIsNone(_switch(_thermostat(fan_setting=None)).is_on)

    def test_assumed_state_and_unique_id(self) -> None:
        """The state can be stale through a call, so it is declared assumed."""
        entity = _switch(_thermostat())

        self.assertTrue(entity.assumed_state)
        self.assertEqual(entity.unique_id, f"{DOMAIN}_{DEVICE_ID}_fan")

    def test_unambiguous_poll_updates_setting(self) -> None:
        """A change made from the app is picked up once a poll can tell."""
        entity = _switch(_thermostat(fan_setting=False))

        _publish(entity, _thermostat(fan_running=True, fan_setting=True))

        self.assertTrue(entity.is_on)
        entity.async_write_ha_state.assert_called_once()

    def test_ambiguous_poll_keeps_setting(self) -> None:
        """A blower running during a heat call says nothing about the setting."""
        entity = _switch(_thermostat(fan_setting=False))

        _publish(
            entity,
            _thermostat(fan_running=True, fan_setting=None, stage="1", power="1"),
        )

        self.assertFalse(entity.is_on)

    async def test_turn_on_and_off_write_through_and_update_optimistically(
        self,
    ) -> None:
        """Both directions reach the coordinator and the state moves at once."""
        entity = _switch(_thermostat(fan_setting=False))

        await entity.async_turn_on()
        self.assertTrue(entity.is_on)

        await entity.async_turn_off()
        self.assertFalse(entity.is_on)

        self.assertEqual(
            [call.args for call in entity.coordinator.async_set_fan.await_args_list],
            [(DEVICE_ID, True), (DEVICE_ID, False)],
        )
        self.assertEqual(entity.async_write_ha_state.call_count, 2)

    async def test_failed_write_leaves_state_alone(self) -> None:
        """An API failure must not be reported as a successful change."""
        entity = _switch(_thermostat(fan_setting=False))
        entity.coordinator.async_set_fan.side_effect = EasyAirConnectionError("down")

        with self.assertRaises(HomeAssistantError):
            await entity.async_turn_on()

        self.assertFalse(entity.is_on)
        entity.async_write_ha_state.assert_not_called()


class ErrorTranslationTest(IsolatedAsyncioTestCase):
    """Verify API errors surface as the errors Home Assistant can display."""

    async def test_invalid_input_becomes_service_validation_error(self) -> None:
        """A bad request is the caller's fault and should say so."""
        entity = _switch(_thermostat())
        entity.coordinator.async_set_fan.side_effect = EasyAirInvalidInputError(
            "not allowed"
        )

        with self.assertRaises(ServiceValidationError) as raised:
            await entity.async_turn_on()

        self.assertEqual(str(raised.exception), "not allowed")

    async def test_other_api_errors_become_home_assistant_error(self) -> None:
        """Connection and auth failures keep the API layer's message."""
        entity = _switch(_thermostat())
        entity.coordinator.async_set_fan.side_effect = EasyAirConnectionError(
            "EasyAir POST /control/fan timed out"
        )

        with self.assertRaises(HomeAssistantError) as raised:
            await entity.async_turn_off()

        self.assertNotIsInstance(raised.exception, ServiceValidationError)
        self.assertEqual(
            str(raised.exception), "EasyAir POST /control/fan timed out"
        )


class AvailabilityTest(TestCase):
    """Verify the shared base marks entities unavailable when the device drops."""

    def test_entities_go_unavailable_when_device_leaves_coordinator_data(
        self,
    ) -> None:
        """Every platform inherits the same availability rule."""
        thermostat = _thermostat()
        entities = [
            BoschEasyAirClimate(_coordinator(thermostat), DEVICE_ID),
            _sensor("temperature", thermostat),
            BoschEasyAirFanRunningSensor(_coordinator(thermostat), DEVICE_ID),
            _switch(thermostat),
        ]
        for entity in entities:
            entity.async_write_ha_state = Mock()

        for entity in entities:
            with self.subTest(entity=type(entity).__name__):
                self.assertTrue(entity.available)
                _publish(entity, None)
                self.assertFalse(entity.available)

    def test_state_reads_fall_back_to_last_seen_device(self) -> None:
        """A dropped device must not crash property reads mid-update."""
        entity = _sensor("temperature", _thermostat())
        entity.async_write_ha_state = Mock()

        _publish(entity, None)

        self.assertEqual(entity.native_value, 70.5)

    def test_failed_update_makes_entities_unavailable(self) -> None:
        """A failed poll is unavailability even with the device still listed."""
        entity = _sensor("temperature", _thermostat())

        entity.coordinator.last_update_success = False

        self.assertFalse(entity.available)


class DeviceIdentityTest(TestCase):
    """Verify every platform groups under the one thermostat device."""

    def test_entities_share_the_climate_device(self) -> None:
        """All platforms produce identical device registry info."""
        thermostat = _thermostat()
        climate = BoschEasyAirClimate(_coordinator(thermostat), DEVICE_ID)
        others = [
            _sensor("humidity", thermostat),
            BoschEasyAirFanRunningSensor(_coordinator(thermostat), DEVICE_ID),
            _switch(thermostat),
        ]

        for entity in others:
            with self.subTest(entity=type(entity).__name__):
                self.assertEqual(climate.device_info, entity.device_info)
        self.assertEqual(climate.device_info["identifiers"], {(DOMAIN, DEVICE_ID)})

    def test_climate_unique_id_is_unchanged(self) -> None:
        """Moving to the shared base must not re-id existing climate entities."""
        climate = BoschEasyAirClimate(_coordinator(_thermostat()), DEVICE_ID)

        self.assertEqual(climate.unique_id, f"{DOMAIN}_{DEVICE_ID}")


class SetupEntryTest(IsolatedAsyncioTestCase):
    """Verify each platform creates its entities from the coordinator data."""

    async def _setup(self, module, thermostats: list[EasyAirThermostat]) -> list:
        """Run ``module.async_setup_entry`` and return the entities it added."""
        coordinator = Mock()
        coordinator.data = {t.id: t for t in thermostats}
        entry = Mock()
        entry.runtime_data = coordinator
        added: list = []
        await module.async_setup_entry(Mock(), entry, added.extend)
        return added

    async def test_sensor_platform_adds_every_sensor_per_thermostat(self) -> None:
        """Each thermostat gets one entity per description."""
        thermostats = [_thermostat(), _thermostat(id="ddeeff001122")]

        added = await self._setup(sensor, thermostats)

        self.assertEqual(len(added), len(SENSORS) * 2)
        self.assertEqual(
            {e.unique_id for e in added},
            {
                f"{DOMAIN}_{t.id}_{d.key}"
                for t in thermostats
                for d in SENSORS
            },
        )

    async def test_binary_sensor_platform_adds_one_per_thermostat(self) -> None:
        """Each thermostat gets a fan running sensor."""
        added = await self._setup(binary_sensor, [_thermostat()])

        self.assertEqual(len(added), 1)
        self.assertIsInstance(added[0], BoschEasyAirFanRunningSensor)

    async def test_switch_platform_adds_one_per_thermostat(self) -> None:
        """Each thermostat gets a fan circulation switch."""
        added = await self._setup(switch, [_thermostat()])

        self.assertEqual(len(added), 1)
        self.assertIsInstance(added[0], BoschEasyAirFanSwitch)

    async def test_platforms_add_nothing_without_thermostats(self) -> None:
        """An account with no thermostats sets up cleanly with no entities."""
        for module in (sensor, binary_sensor, switch):
            with self.subTest(platform=module.__name__):
                self.assertEqual(await self._setup(module, []), [])
