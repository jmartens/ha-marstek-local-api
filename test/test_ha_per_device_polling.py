"""Exercise per-device polling against Home Assistant Core's real coordinator."""

import asyncio
from collections import defaultdict
from types import MappingProxyType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from homeassistant.config_entries import ConfigEntry, current_entry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import frame

from custom_components.marstek_local_api import async_unload_entry
from custom_components.marstek_local_api.const import DATA_COORDINATOR, DOMAIN
from custom_components.marstek_local_api import coordinator as coordinator_module
from custom_components.marstek_local_api import sensor as sensor_module


def make_config_entry(devices):
    """Build a real config entry for Home Assistant's coordinator context."""
    return ConfigEntry(
        domain=DOMAIN,
        title="Marstek",
        data={"devices": devices},
        source="user",
        entry_id="test-entry",
        version=1,
        minor_version=1,
        unique_id=None,
        options={},
        discovery_keys=MappingProxyType({}),
        subentries_data=(),
    )


class FakeAPI:
    """Mock device transport while keeping Home Assistant scheduling real."""

    instances = []

    def __init__(self, hass, host, port, remote_port):
        self.host = host
        self.disconnected = False
        self.instances.append(self)

    async def connect(self):
        return None

    async def disconnect(self):
        self.disconnected = True


class PerDevicePollingHomeAssistantTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.hass = HomeAssistant(".")
        frame.async_setup(self.hass)
        await self.hass.async_start()
        self.parents = []
        self.entry = make_config_entry([
            {"ble_mac": "one", "host": "blocked", "port": 30000}
        ])
        self.entry_context_token = current_entry.set(self.entry)
        self.calls = defaultdict(int)
        self.poll_events = defaultdict(asyncio.Event)
        self.blocked_host = None
        self.poll_started = asyncio.Event()
        FakeAPI.instances = []

        async def poll_device(child):
            self.calls[child.api.host] += 1
            self.poll_events[child.api.host].set()
            self.poll_started.set()
            if child.api.host == self.blocked_host:
                await asyncio.Event().wait()
            return {"es": {"bat_power": self.calls[child.api.host]}}

        self.patches = [
            patch.object(coordinator_module, "MarstekUDPClient", FakeAPI),
            patch.object(coordinator_module.random, "uniform", return_value=0),
            patch.object(
                coordinator_module.MarstekDataUpdateCoordinator,
                "_async_poll_device",
                poll_device,
            ),
        ]
        for item in self.patches:
            item.start()

    async def asyncTearDown(self):
        for parent in self.parents:
            await parent.async_close()
        for item in reversed(self.patches):
            item.stop()
        await self.hass.async_stop()
        current_entry.reset(self.entry_context_token)

    def make_parent(self, devices):
        parent = coordinator_module.MarstekMultiDeviceCoordinator(
            self.hass, devices, scan_interval=1, config_entry=self.entry
        )
        self.parents.append(parent)
        return parent

    @staticmethod
    def device(mac, host, interval):
        return {"ble_mac": mac, "host": host, "port": 30000, "scan_interval": interval}

    async def test_energy_totals_require_every_fresh_device_counter(self):
        parent = self.make_parent([
            self.device("one", "one", 60),
            self.device("two", "two", 60),
        ])
        child_one = SimpleNamespace(
            data={"es": {"total_grid_input_energy": 100}},
            is_category_fresh=lambda category: True,
        )
        child_two = SimpleNamespace(
            data={"es": {"total_grid_input_energy": 0}},
            is_category_fresh=lambda category: True,
        )
        parent.device_coordinators["one"] = child_one
        self.assertIsNone(parent._calculate_aggregates()["total_grid_import"])
        parent.device_coordinators["two"] = child_two
        self.assertEqual(parent._calculate_aggregates()["total_grid_import"], 100)
        child_two.data = {"es": {}}
        self.assertIsNone(parent._calculate_aggregates()["total_grid_import"])
        child_two.data = {"es": {"total_grid_input_energy": float("nan")}}
        self.assertIsNone(parent._calculate_aggregates()["total_grid_import"])
        child_two.data = {"es": {"total_grid_input_energy": 25}}
        child_two.is_category_fresh = lambda category: False
        self.assertIsNone(parent._calculate_aggregates()["total_grid_import"])
        child_two.is_category_fresh = lambda category: True
        self.assertEqual(parent._calculate_aggregates()["total_grid_import"], 125)
        parent.device_coordinators.clear()

    async def test_partial_startup_never_creates_subset_system_identity(self):
        parent = self.make_parent([
            self.device("one", "one", 60),
            self.device("two", "two", 60),
        ])
        self.hass.data[DOMAIN] = {
            self.entry.entry_id: {DATA_COORDINATOR: parent},
        }
        parent.device_coordinators["one"] = SimpleNamespace(device_model="VenusC")
        entities = []
        await sensor_module.async_setup_entry(self.hass, self.entry, entities.extend)
        self.assertFalse(any(
            isinstance(entity, sensor_module.MarstekAggregateSensor)
            for entity in entities
        ))

        parent.device_coordinators["two"] = SimpleNamespace(device_model="VenusC")
        entities.clear()
        await sensor_module.async_setup_entry(self.hass, self.entry, entities.extend)
        aggregates = [
            entity for entity in entities
            if isinstance(entity, sensor_module.MarstekAggregateSensor)
        ]
        self.assertTrue(aggregates)
        self.assertTrue(all(entity.unique_id.startswith("one_two_") for entity in aggregates))
        parent.device_coordinators.clear()

    async def test_real_independent_timers_refresh_and_aggregate_listener(self):
        parent = self.make_parent([
            self.device("fast", "fast", 0.05),
            self.device("slow", "slow", 0.9),
        ])
        await parent.async_setup()
        await parent.async_refresh()

        published = []
        parent.async_add_listener(lambda: published.append(parent.data))

        self.poll_events["fast"].clear()
        await asyncio.wait_for(self.poll_events["fast"].wait(), timeout=1.5)
        self.assertGreater(self.calls["fast"], 1)
        self.assertEqual(self.calls["slow"], 1)
        self.assertEqual(
            parent.data["aggregates"]["total_battery_power"],
            self.calls["fast"] + self.calls["slow"],
        )

        self.poll_events["slow"].clear()
        await asyncio.wait_for(self.poll_events["slow"].wait(), timeout=1.5)
        self.assertGreater(self.calls["slow"], 1)
        self.assertEqual(
            parent.data["aggregates"]["total_battery_power"],
            self.calls["fast"] + self.calls["slow"],
        )
        self.assertTrue(published)

        calls_before_parent_refresh = dict(self.calls)
        await parent.async_refresh()
        self.assertEqual(dict(self.calls), calls_before_parent_refresh)

        child = parent.device_coordinators["fast"]
        child_calls = self.calls["fast"]
        await child.async_refresh()
        self.assertEqual(self.calls["fast"], child_calls + 1)
        self.assertEqual(
            parent.data["aggregates"]["total_battery_power"],
            self.calls["fast"] + self.calls["slow"],
        )

    async def test_config_entry_unload_stops_active_poll_before_disconnect(self):
        parent = self.make_parent([self.device("one", "blocked", 0.04)])
        await parent.async_setup()
        entry = self.entry
        self.hass.data[DOMAIN] = {
            entry.entry_id: {DATA_COORDINATOR: parent},
        }
        unload_platforms = patch.object(
            self.hass,
            "config_entries",
            new=SimpleNamespace(
                async_unload_platforms=AsyncMock(return_value=True)
            ),
        )
        unload_services = patch(
            "custom_components.marstek_local_api.async_unload_services",
            new=AsyncMock(),
        )
        unload_platforms.start()
        unload_services.start()
        self.addCleanup(unload_platforms.stop)
        self.addCleanup(unload_services.stop)

        self.blocked_host = "blocked"
        active_poll = asyncio.create_task(
            parent.device_coordinators["one"].async_refresh()
        )
        await self.poll_started.wait()

        self.assertTrue(await async_unload_entry(self.hass, entry))
        self.assertTrue(active_poll.cancelled())
        self.assertTrue(FakeAPI.instances[0].disconnected)
        self.assertEqual(
            self.hass.config_entries.async_unload_platforms.await_args.args,
            (entry, [Platform.SENSOR, Platform.BINARY_SENSOR, Platform.BUTTON]),
        )
        self.assertNotIn(entry.entry_id, self.hass.data[DOMAIN])
        calls_after_unload = dict(self.calls)
        await asyncio.sleep(0.08)
        self.assertEqual(dict(self.calls), calls_after_unload)


if __name__ == "__main__":
    unittest.main()
