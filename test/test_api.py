"""Unit tests for the UDP client's broadcast fallback."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import types
import unittest
from pathlib import Path


INTEGRATION_PATH = (
    Path(__file__).parent.parent / "custom_components" / "marstek_local_api"
)
PACKAGE_NAME = "custom_components.marstek_local_api"


def _load_module(module_name: str, path: Path) -> types.ModuleType:
    """Load an integration module without importing Home Assistant."""
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


custom_components = types.ModuleType("custom_components")
custom_components.__path__ = [str(INTEGRATION_PATH.parent)]
sys.modules.setdefault("custom_components", custom_components)
package = types.ModuleType(PACKAGE_NAME)
package.__path__ = [str(INTEGRATION_PATH)]
sys.modules.setdefault(PACKAGE_NAME, package)

const = _load_module(f"{PACKAGE_NAME}.const", INTEGRATION_PATH / "const.py")
api_module = _load_module(f"{PACKAGE_NAME}.api", INTEGRATION_PATH / "api.py")


class FakeTransport:
    """Capture datagrams and optionally answer broadcast requests."""

    def __init__(
        self, client: object, broadcast_address: str, respond_to_broadcast: bool
    ) -> None:
        self.client = client
        self.broadcast_address = broadcast_address
        self.respond_to_broadcast = respond_to_broadcast
        self.destinations: list[tuple[str, int]] = []

    def sendto(self, data: bytes, destination: tuple[str, int]) -> None:
        """Capture a sent datagram and queue matching broadcast responses."""
        self.destinations.append(destination)
        if destination[0] != self.broadcast_address or not self.respond_to_broadcast:
            return

        message_id = json.loads(data.decode())["id"]
        loop = asyncio.get_running_loop()
        loop.create_task(
            self.client._handle_message(  # type: ignore[attr-defined]
                json.dumps({"id": message_id, "result": {"source": "wrong"}}).encode(),
                ("192.168.1.99", 30000),
            )
        )
        loop.create_task(
            self.client._handle_message(  # type: ignore[attr-defined]
                json.dumps({"id": message_id, "result": {"source": "expected"}}).encode(),
                ("192.168.1.10", 30000),
            )
        )


class BroadcastFallbackTests(unittest.IsolatedAsyncioTestCase):
    """Verify broadcast fallback behavior using Home Assistant-free mocks."""

    def _client(
        self, *, broadcast_fallback: bool, respond_to_broadcast: bool = False
    ) -> tuple[object, FakeTransport]:
        client = api_module.MarstekUDPClient(
            object(),
            host="192.168.1.10",
            broadcast_fallback=broadcast_fallback,
        )
        client._connected = True
        broadcast_address = "192.168.1.255"
        client._get_broadcast_address = lambda: broadcast_address
        client._compute_backoff_delay = lambda attempt: 0
        transport = FakeTransport(client, broadcast_address, respond_to_broadcast)
        client.transport = transport
        return client, transport

    async def test_disabled_fallback_uses_only_unicast(self) -> None:
        """Disabled fallback preserves normal unicast retry behavior."""
        client, transport = self._client(broadcast_fallback=False)

        result = await client.get_es_status(timeout=0.01, max_attempts=2)

        self.assertIsNone(result)
        self.assertEqual(
            transport.destinations,
            [("192.168.1.10", const.DEFAULT_PORT)] * 2,
        )

    async def test_fallback_requires_expected_source_ip(self) -> None:
        """Broadcast responses retain configured source-IP and request-ID checks."""
        client, transport = self._client(
            broadcast_fallback=True, respond_to_broadcast=True
        )

        result = await client.get_es_status(timeout=0.01, max_attempts=2)

        self.assertEqual(result, {"source": "expected"})
        self.assertEqual(transport.destinations[-1], ("192.168.1.255", const.DEFAULT_PORT))
        self.assertEqual(len(transport.destinations), 3)

    async def test_fallback_is_rate_limited(self) -> None:
        """Only one broadcast fallback is sent during the cooldown window."""
        client, transport = self._client(
            broadcast_fallback=True, respond_to_broadcast=True
        )

        await client.get_es_status(timeout=0.01, max_attempts=2)
        await client.get_es_status(timeout=0.01, max_attempts=2)

        self.assertEqual(
            transport.destinations.count(("192.168.1.255", const.DEFAULT_PORT)),
            1,
        )

    async def test_write_commands_never_use_broadcast_fallback(self) -> None:
        """Mode-changing commands stay unicast even when fallback is enabled."""
        client, transport = self._client(broadcast_fallback=True)

        result = await client.send_command(
            const.METHOD_ES_SET_MODE, timeout=0.01, max_attempts=2
        )

        self.assertIsNone(result)
        self.assertEqual(
            transport.destinations,
            [("192.168.1.10", const.DEFAULT_PORT)] * 2,
        )
