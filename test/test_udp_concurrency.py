"""Regression tests for shared-port UDP operations."""

import asyncio
import json
import socket
import unittest
from unittest.mock import Mock, patch

import test_tool

api = test_tool.api_module


class SharedPortTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.clients = []
        self.transports = []
        self.endpoint_calls = 0
        self.endpoint_started = asyncio.Event()
        self.endpoint_release = asyncio.Event()
        self.endpoint_release.set()

        async def endpoint(factory, **kwargs):
            self.endpoint_calls += 1
            self.endpoint_started.set()
            await self.endpoint_release.wait()
            transport = Mock()
            transport.get_extra_info.return_value = None
            self.transports.append(transport)
            return transport, factory()

        self.endpoint_patch = patch.object(
            asyncio.get_running_loop(), "create_datagram_endpoint", side_effect=endpoint
        )
        self.endpoint_patch.start()

    async def asyncTearDown(self):
        for client in self.clients:
            await client.disconnect()
        self.endpoint_patch.stop()
        self.assertFalse(api._port_locks)
        self.assertFalse(api._shared_transports)
        self.assertFalse(api._clients_by_port)
        self.assertFalse(api._transport_refcounts)

    def client(self, host, port=30000):
        client = api.MarstekUDPClient(None, host=host, port=port)
        self.clients.append(client)
        return client

    @staticmethod
    async def respond(client, payload, result):
        message = json.dumps({"id": json.loads(payload)["id"], "result": result})
        await client._handle_message(message.encode(), (client.host, 30000))

    async def test_simultaneous_connect_uses_one_socket_and_balanced_refs(self):
        first, second = self.client("192.0.2.1"), self.client("192.0.2.2")
        self.endpoint_release.clear()
        first_connect = asyncio.create_task(first.connect())
        await self.endpoint_started.wait()
        second_connect = asyncio.create_task(second.connect())
        same_client_connect = asyncio.create_task(first.connect())
        await asyncio.sleep(0)
        self.assertEqual(self.endpoint_calls, 1)
        self.endpoint_release.set()
        await asyncio.gather(first_connect, second_connect, same_client_connect)
        self.assertIs(first.transport, second.transport)
        self.assertEqual(api._transport_refcounts[30000], 2)
        await first.disconnect()
        self.transports[0].close.assert_not_called()
        await second.disconnect()
        self.transports[0].close.assert_called_once()

    async def test_serializes_commands_but_not_other_ports(self):
        first, second, other = (
            self.client("192.0.2.1"), self.client("192.0.2.2"),
            self.client("192.0.2.3", 30001),
        )
        sent = asyncio.Queue()

        async def send(client, payload):
            await sent.put((client, payload))

        for client in (first, second, other):
            client._send_to_host = lambda payload, client=client: send(client, payload)

        task1 = asyncio.create_task(first.send_command("one", timeout=1))
        client1, payload1 = await asyncio.wait_for(sent.get(), 1)
        task2 = asyncio.create_task(second.send_command("two", timeout=1))
        task3 = asyncio.create_task(other.send_command("three", timeout=1))
        client3, payload3 = await asyncio.wait_for(sent.get(), 1)
        self.assertIs(client3, other)
        self.assertTrue(sent.empty())
        await self.respond(client3, payload3, {"method": "three"})
        await self.respond(client1, payload1, {"method": "one"})
        client2, payload2 = await asyncio.wait_for(sent.get(), 1)
        self.assertIs(client2, second)
        await self.respond(client2, payload2, {"method": "two"})
        self.assertEqual(
            await asyncio.gather(task1, task2, task3),
            [{"method": "one"}, {"method": "two"}, {"method": "three"}],
        )
        self.assertFalse(first._handlers)
        self.assertFalse(second._handlers)

    async def test_disconnect_and_cancelled_waiter_do_not_split_lock(self):
        first, second, third = (
            self.client("192.0.2.1"), self.client("192.0.2.2"),
            self.client("192.0.2.3"),
        )
        sent = asyncio.Queue()
        for client in (first, second, third):
            async def send(payload, client=client):
                await sent.put((client, payload))
            client._send_to_host = send

        task1 = asyncio.create_task(first.send_command("one", timeout=1))
        client1, payload1 = await asyncio.wait_for(sent.get(), 1)
        disconnect = asyncio.create_task(first.disconnect())
        cancelled = asyncio.create_task(second.send_command("cancelled", timeout=1))
        await asyncio.sleep(0)
        cancelled.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await cancelled
        task3 = asyncio.create_task(third.send_command("three", timeout=1))
        await asyncio.sleep(0)
        self.assertTrue(sent.empty())
        self.assertFalse(disconnect.done())
        await self.respond(client1, payload1, {"ok": 1})
        self.assertEqual(await task1, {"ok": 1})
        await disconnect
        client3, payload3 = await asyncio.wait_for(sent.get(), 1)
        self.assertIs(client3, third)
        self.assertEqual(self.endpoint_calls, 2)
        await self.respond(client3, payload3, {"ok": 3})
        self.assertEqual(await task3, {"ok": 3})

    async def test_cancel_active_command_releases_handler_and_lock(self):
        first, second = self.client("192.0.2.1"), self.client("192.0.2.2")
        sent = asyncio.Queue()

        async def send(payload):
            await sent.put(payload)

        first._send_to_host = send
        second._send_to_host = send
        active = asyncio.create_task(first.send_command("one", timeout=1))
        await asyncio.wait_for(sent.get(), 1)
        waiting = asyncio.create_task(second.send_command("two", timeout=1))
        active.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await active
        self.assertFalse(first._handlers)
        payload = await asyncio.wait_for(sent.get(), 1)
        await self.respond(second, payload, {"ok": 2})
        self.assertEqual(await waiting, {"ok": 2})

    async def test_wrong_response_port_cannot_validate_endpoint(self):
        client = self.client("192.0.2.1")
        sent = asyncio.Queue()
        client._send_to_host = sent.put
        command = asyncio.create_task(client.send_command("one", timeout=1))
        payload = await asyncio.wait_for(sent.get(), 1)
        response = json.dumps({"id": json.loads(payload)["id"], "result": {"ok": True}})
        await client._handle_message(response.encode(), (client.host, 30001))
        await asyncio.sleep(0)
        self.assertFalse(command.done())
        await client._handle_message(response.encode(), (client.host, client.remote_port))
        self.assertEqual(await command, {"ok": True})

    async def test_timeout_and_retry_hold_lock_until_cycle_finishes(self):
        first, second = self.client("192.0.2.1"), self.client("192.0.2.2")
        sent = asyncio.Queue()

        async def send(payload, client):
            await sent.put((client, payload))

        for client in (first, second):
            client._send_to_host = lambda payload, client=client: send(payload, client)
        first._compute_backoff_delay = lambda attempt: 0
        task1 = asyncio.create_task(first.send_command("one", timeout=0.01, max_attempts=2))
        client1, _ = await asyncio.wait_for(sent.get(), 1)
        task2 = asyncio.create_task(second.send_command("two", timeout=1))
        retry_client, _ = await asyncio.wait_for(sent.get(), 1)
        self.assertIs(client1, first)
        self.assertIs(retry_client, first)
        client2, payload2 = await asyncio.wait_for(sent.get(), 1)
        self.assertIs(client2, second)
        self.assertIsNone(await task1)
        self.assertFalse(first._handlers)
        await self.respond(client2, payload2, {"ok": 2})
        self.assertEqual(await task2, {"ok": 2})

    async def test_cancel_connect_does_not_leave_lock_or_registration(self):
        first, second = self.client("192.0.2.1"), self.client("192.0.2.2")
        self.endpoint_release.clear()
        connecting = asyncio.create_task(first.connect())
        await self.endpoint_started.wait()
        waiting = asyncio.create_task(second.connect())
        await asyncio.sleep(0)
        connecting.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await connecting
        self.endpoint_release.set()
        await waiting
        self.assertFalse(first._connected)
        self.assertEqual(api._transport_refcounts[30000], 1)


class LoopbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_datagrams_share_socket_and_serialize_responses(self):
        class Device(asyncio.DatagramProtocol):
            def __init__(self):
                self.received = asyncio.Event()
                self.packet = None

            def connection_made(self, transport):
                self.transport = transport

            def datagram_received(self, data, addr):
                self.packet = (json.loads(data), addr)
                self.received.set()

            def reply(self, result):
                message, addr = self.packet
                self.transport.sendto(
                    json.dumps({"id": message["id"], "result": result}).encode(), addr
                )

        loop = asyncio.get_running_loop()
        transport1, device1 = await loop.create_datagram_endpoint(
            Device, local_addr=("127.0.0.1", 0)
        )
        transport2, device2 = await loop.create_datagram_endpoint(
            Device, local_addr=("127.0.0.1", 0)
        )
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as reserved:
            reserved.bind(("127.0.0.1", 0))
            local_port = reserved.getsockname()[1]
        first = api.MarstekUDPClient(
            None, "127.0.0.1", local_port, transport1.get_extra_info("sockname")[1]
        )
        second = api.MarstekUDPClient(
            None, "127.0.0.1", local_port, transport2.get_extra_info("sockname")[1]
        )
        tasks = []
        try:
            tasks.append(asyncio.create_task(first.send_command("one", timeout=1)))
            await asyncio.wait_for(device1.received.wait(), 1)
            tasks.append(asyncio.create_task(second.send_command("two", timeout=1)))
            await asyncio.sleep(0.02)
            self.assertFalse(device2.received.is_set())
            device1.reply({"device": 1})
            self.assertEqual(await tasks[0], {"device": 1})
            await asyncio.wait_for(device2.received.wait(), 1)
            device2.reply({"device": 2})
            self.assertEqual(await tasks[1], {"device": 2})
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await first.disconnect()
            await second.disconnect()
            transport1.close()
            transport2.close()


if __name__ == "__main__":
    unittest.main()
