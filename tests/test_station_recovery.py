# ruff: noqa: PT009, PT027  # Use unittest without adding a test dependency.
"""Regression tests for partially unavailable stations."""

from tempfile import TemporaryDirectory
from types import MappingProxyType
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from homeassistant.config_entries import ConfigEntry, ConfigEntryState, current_entry
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import frame

from custom_components.lun_misto_air import async_setup_entry
from custom_components.lun_misto_air.api import (
    LUNMistoAirApi,
    LUNMistoAirConnectionError,
    LUNMistoAirStation,
)
from custom_components.lun_misto_air.const import (
    CONF_STATION_NAME,
    CONF_STATION_TYPE,
    DOMAIN,
    STATION_TYPE_STATIC,
    SUBENTRY_TYPE_STATION,
)
from custom_components.lun_misto_air.sensor import async_setup_entry as setup_sensors


def make_station(name: str, aqi: int) -> LUNMistoAirStation:
    """Build a station sample without accessing the network."""
    return LUNMistoAirStation(
        name=name,
        latitude=49.84,
        longitude=24.03,
        city="Lviv",
        aqi=aqi,
        avg_pm10=1.0,
        avg_pm25=2.0,
        avg_pm100=3.0,
        updated="2026-01-01T00:00:00Z",
        temperature=20.0,
        humidity=40.0,
        pressure=100000.0,
    )


class TestStationRecovery(IsolatedAsyncioTestCase):
    """Exercise HA setup and coordinator polling with a fake station feed."""

    async def asyncSetUp(self) -> None:
        """Create two station subentries and stub only the API response."""
        directory = self.enterContext(TemporaryDirectory())
        self.hass = HomeAssistant(directory)
        frame.async_setup(self.hass)
        self.forward_platforms = AsyncMock()
        self.hass.config_entries = Mock(
            async_forward_entry_setups=self.forward_platforms,
        )
        self.entry = ConfigEntry(
            data={},
            discovery_keys=MappingProxyType({}),
            domain=DOMAIN,
            minor_version=1,
            options={},
            source="user",
            state=ConfigEntryState.SETUP_IN_PROGRESS,
            subentries_data=[
                {
                    "data": {
                        CONF_NAME: title,
                        CONF_STATION_NAME: name,
                        CONF_STATION_TYPE: STATION_TYPE_STATIC,
                    },
                    "subentry_id": name,
                    "subentry_type": SUBENTRY_TYPE_STATION,
                    "title": title,
                    "unique_id": None,
                }
                for name, title in [("60", "Station 60"), ("279", "Station 279")]
            ],
            title="LUN Misto Air",
            unique_id=None,
            version=3,
        )
        self.enterContext(
            patch("custom_components.lun_misto_air.async_get_clientsession"),
        )
        self.fetch_stations = self.enterContext(
            patch.object(LUNMistoAirApi, "get_all_stations", autospec=True),
        )
        self.addAsyncCleanup(self.hass.async_stop)

    async def setup_entry(self) -> bool:
        """Call integration setup with the same current entry context as HA."""
        token = current_entry.set(self.entry)
        try:
            return await async_setup_entry(self.hass, self.entry)
        finally:
            current_entry.reset(token)

    async def test_station_recovers_without_recreating_entities(self) -> None:
        """Keep the healthy station available and recover the missing one."""
        healthy = make_station("60", 15)
        recovered = make_station("279", 25)
        self.fetch_stations.return_value = [healthy]

        self.assertTrue(await self.setup_entry())
        self.forward_platforms.assert_awaited_once()
        add_entities = Mock()
        await setup_sensors(self.hass, self.entry, add_entities)
        sensors = {
            call.kwargs["config_subentry_id"]: next(
                entity
                for entity in call.args[0]
                if entity.entity_description.key == "aqi"
            )
            for call in add_entities.call_args_list
        }
        self.assertEqual(set(sensors), {"60", "279"})
        missing = sensors["279"]
        self.assertTrue(sensors["60"].available)
        self.assertFalse(missing.available)
        self.assertIsNone(missing.native_value)
        self.assertEqual(missing.extra_state_attributes, {})
        device = missing.device_info
        name = device["name"] if isinstance(device, dict) else device.name
        self.assertEqual(name, "Station 279")
        unique_id = missing.unique_id

        self.fetch_stations.return_value = [healthy, recovered]
        coordinator = self.entry.runtime_data.coordinators["279"]
        await coordinator.async_refresh()
        self.assertTrue(missing.available)
        self.assertEqual(missing.native_value, recovered.aqi)
        self.assertEqual(missing.unique_id, unique_id)

        self.fetch_stations.return_value = [healthy]
        await coordinator.async_refresh()
        self.assertFalse(missing.available)
        self.assertTrue(sensors["60"].available)

    async def test_full_outage_requests_setup_retry(self) -> None:
        """Keep retrying setup if neither station can be fetched."""
        self.fetch_stations.side_effect = LUNMistoAirConnectionError("Offline")
        with self.assertRaises(ConfigEntryNotReady):
            await self.setup_entry()
        self.forward_platforms.assert_not_awaited()
