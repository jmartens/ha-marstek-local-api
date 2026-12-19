"""Focused coordinator tests using the standalone tool's Home Assistant stubs."""

import asyncio
import time
import unittest
from unittest.mock import patch

import test_tool


class StubCoordinator:
    """Model the coordinator listener and timer contract with a virtual clock."""

    def __init__(self, hass, logger, name, update_interval, config_entry=None):
        self.hass = hass
        self.update_interval = update_interval
        self.data = None
        self.listeners = []
        self.next_update = None

    def _schedule(self):
        self.next_update = (
            self.hass.now + self.update_interval.total_seconds()
            if self.listeners and self.update_interval else None
        )

    def async_add_listener(self, listener):
        self.listeners.append(listener)
        self._schedule()

        def remove():
            self.listeners.remove(listener)
            self._schedule()

        return remove

    def async_set_updated_data(self, data):
        self.data = data
        self._schedule()
        for listener in list(self.listeners):
            listener()

    async def async_refresh(self):
        self.async_set_updated_data(await self._async_update_data())


# The integration has already inherited the standalone stub; supply its behavior.
for name in ("__init__", "_schedule", "async_add_listener", "async_set_updated_data", "async_refresh"):
    setattr(test_tool.MockDataUpdateCoordinator, name, getattr(StubCoordinator, name))

module = test_tool.coordinator_module


class FakeAPI:
    instances = []

    def __init__(self, hass, host, port, remote_port):
        self.host = host
        self.disconnected = False
        self.instances.append(self)

    async def connect(self):
        if self.host == "connect-fails":
            raise OSError("unavailable")

    async def disconnect(self):
        self.disconnected = True


class FakeHass:
    now = 0

    async def advance(self, seconds, coordinators):
        end = self.now + seconds
        while True:
            due = [c.next_update for c in coordinators if c.next_update is not None]
            if not due or min(due) > end:
                break
            self.now = min(due)
            for coordinator in coordinators:
                if coordinator.next_update == self.now:
                    await coordinator.async_refresh()
        self.now = end


class PerDevicePollingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        FakeAPI.instances = []
        self.hass = FakeHass()
        self.calls = {}
        self.blocked = None

        async def poll(child):
            self.calls[child.api.host] = self.calls.get(child.api.host, 0) + 1
            if child.api.host == self.blocked:
                await asyncio.Event().wait()
            if child.api.host == "offline":
                return {}
            child.category_last_updated["es"] = time.time()
            return {"es": {"bat_power": self.calls[child.api.host]}}

        self.patches = [
            patch.object(module, "MarstekUDPClient", FakeAPI),
            patch.object(module.MarstekDataUpdateCoordinator, "_async_poll_device", poll),
            patch.object(module.random, "uniform", return_value=0),
        ]
        for item in self.patches:
            item.start()
        self.addCleanup(self.stop_patches)

    def stop_patches(self):
        for item in reversed(self.patches):
            item.stop()

    def device(self, mac, host, interval=None):
        device = {"ble_mac": mac, "host": host, "port": 30000}
        if interval is not None:
            device["scan_interval"] = interval
        return device

    async def test_independent_timers_and_aggregate_notifications(self):
        parent = module.MarstekMultiDeviceCoordinator(
            self.hass, [self.device("a", "one", 10), self.device("b", "two")],
            scan_interval=20,
        )
        await parent.async_setup()
        await parent.async_refresh()
        children = list(parent.device_coordinators.values())
        self.assertIsNone(parent.update_interval)
        self.assertEqual(self.calls, {"one": 1, "two": 1})
        notifications = []
        parent.async_add_listener(lambda: notifications.append(parent.data))
        await self.hass.advance(10, children)
        self.assertEqual(self.calls, {"one": 2, "two": 1})
        self.assertEqual(parent.data["aggregates"]["total_battery_power"], 3)
        self.assertEqual(len(notifications), 1)
        await self.hass.advance(10, children)
        self.assertEqual(self.calls, {"one": 3, "two": 2})
        self.assertEqual(parent.data["aggregates"]["total_battery_power"], 5)
        await parent.async_refresh()
        self.assertEqual(self.calls, {"one": 3, "two": 2})
        children[0].async_set_updated_data({"es": {"bat_power": 42}})
        self.assertEqual(parent.data["aggregates"]["total_battery_power"], 44)
        await parent.async_close()
        self.assertTrue(all(c.next_update is None for c in children))
        self.assertTrue(all(api.disconnected for api in FakeAPI.instances))
        await self.hass.advance(100, children)
        self.assertEqual(self.calls, {"one": 3, "two": 2})

    async def test_offline_missing_duplicate_and_connect_failure(self):
        parent = module.MarstekMultiDeviceCoordinator(self.hass, [
            self.device("a", "offline"), self.device("b", "online"),
            self.device("c", "connect-fails"), self.device(None, "missing"),
            self.device("b", "duplicate"),
        ])
        await parent.async_setup()
        await parent.async_refresh()
        self.assertEqual(parent.get_device_macs(), ["a", "b", "c"])
        self.assertIsNone(parent.data["aggregates"]["total_battery_power"])
        self.assertEqual(parent.get_device_data("missing"), {})
        await self.hass.advance(60, list(parent.device_coordinators.values()))
        self.assertEqual(self.calls["offline"], 2)
        self.assertIsNone(parent.data["aggregates"]["total_battery_power"])
        await parent.async_close()

    async def test_close_cancels_active_refresh_before_disconnect(self):
        parent = module.MarstekMultiDeviceCoordinator(
            self.hass, [self.device("a", "one")],
        )
        await parent.async_setup()
        child = parent.device_coordinators["a"]
        self.blocked = "one"
        task = asyncio.create_task(child.async_refresh())
        await asyncio.sleep(0)
        await parent.async_close()
        self.assertTrue(task.cancelled())
        self.assertTrue(child.api.disconnected)
        self.assertEqual(child.listeners, [])
        await child.async_refresh()
        self.assertEqual(self.calls["one"], 2)


if __name__ == "__main__":
    unittest.main()
