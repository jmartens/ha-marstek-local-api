"""Exercise shared UDP clients through real Home Assistant coordinators."""

import asyncio
import json
import socket
from tempfile import TemporaryDirectory
from types import MappingProxyType
from unittest import IsolatedAsyncioTestCase

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.helpers import frame

from custom_components.marstek_local_api.api import MarstekUDPClient
from custom_components.marstek_local_api.coordinator import MarstekDataUpdateCoordinator


class Device(asyncio.DatagramProtocol):
    """Reply to coordinator requests, optionally holding the first request."""

    def __init__(self, hold_first=False):
        self.hold_first = hold_first
        self.received = asyncio.Event()
        self.pending = None

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        message = json.loads(data)
        self.received.set()
        if self.hold_first:
            self.hold_first = False
            self.pending = message, addr
            return
        self.reply(message, addr)

    def reply(self, message, addr):
        result = (
            {"bat_temp": 25, "bat_capacity": 4000}
            if message["method"] == "Bat.GetStatus"
            else {"bat_power": 0}
        )
        self.transport.sendto(json.dumps({"id": message["id"], "result": result}).encode(), addr)

    def release(self):
        self.reply(*self.pending)


class HomeAssistantUDPTests(IsolatedAsyncioTestCase):
    async def test_shared_port_serializes_coordinators_and_scales_data(self):
        config_dir = self.enterContext(TemporaryDirectory())
        hass = HomeAssistant(config_dir)
        self.addAsyncCleanup(hass.async_stop, force=True)
        frame.async_setup(hass)
        entry = config_entries.ConfigEntry(
            version=1,
            minor_version=1,
            domain="marstek_local_api",
            title="Marstek test",
            data={},
            source=config_entries.SOURCE_USER,
            options={},
            unique_id=None,
            discovery_keys=MappingProxyType({}),
            subentries_data=None,
        )
        token = config_entries.current_entry.set(entry)
        self.addCleanup(config_entries.current_entry.reset, token)
        loop = asyncio.get_running_loop()
        transport1, device1 = await loop.create_datagram_endpoint(
            lambda: Device(hold_first=True), local_addr=("127.0.0.1", 0)
        )
        transport2, device2 = await loop.create_datagram_endpoint(
            Device, local_addr=("127.0.0.1", 0)
        )
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as reserved:
            reserved.bind(("127.0.0.1", 0))
            local_port = reserved.getsockname()[1]
        clients = [
            MarstekUDPClient(hass, "127.0.0.1", local_port, transport.get_extra_info("sockname")[1])
            for transport in (transport1, transport2)
        ]
        coordinators = [
            MarstekDataUpdateCoordinator(hass, client, "test", 144, "VenusE 3.0")
            for client in clients
        ]
        for coordinator in coordinators:
            coordinator.data = {}
            coordinator.update_count = 2
        tasks = [asyncio.create_task(coordinator.async_refresh()) for coordinator in coordinators]
        try:
            await asyncio.wait_for(device1.received.wait(), 5)
            await asyncio.sleep(0.1)
            self.assertFalse(device2.received.is_set())
            device1.release()
            await asyncio.wait_for(asyncio.gather(*tasks), 10)
            self.assertTrue(device2.received.is_set())
            for coordinator in coordinators:
                self.assertEqual(coordinator.data["battery"]["bat_temp"], 25)
                self.assertEqual(coordinator.data["battery"]["bat_capacity"], 4000)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for client in clients:
                await client.disconnect()
            transport1.close()
            transport2.close()
