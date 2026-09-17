"""Regression tests for centralized Marstek UDP response routing."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest


@pytest.fixture(scope="module")
def api_module() -> ModuleType:
    """Load the API module without importing Home Assistant integration setup."""
    root = Path(__file__).parents[1]
    package_name = "custom_components.marstek_local_api"
    custom_components = ModuleType("custom_components")
    custom_components.__path__ = [str(root / "custom_components")]
    package = ModuleType(package_name)
    package.__path__ = [str(root / "custom_components" / "marstek_local_api")]
    sys.modules.setdefault("custom_components", custom_components)
    sys.modules[package_name] = package

    spec = importlib.util.spec_from_file_location(
        f"{package_name}.api",
        root / "custom_components" / "marstek_local_api" / "api.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def clear_shared_udp_state(api_module: ModuleType) -> None:
    """Keep module-level shared socket state isolated between tests."""
    api_module._shared_transports.clear()
    api_module._shared_protocols.clear()
    api_module._transport_refcounts.clear()
    api_module._clients_by_port.clear()
    yield
    api_module._shared_transports.clear()
    api_module._shared_protocols.clear()
    api_module._transport_refcounts.clear()
    api_module._clients_by_port.clear()


class FakeTransport:
    """Minimal datagram transport that records outgoing packets."""

    def __init__(self) -> None:
        self.sent: list[tuple[bytes, tuple[str, int]]] = []

    def sendto(self, data: bytes, addr: tuple[str, int]) -> None:
        """Record a sent UDP datagram."""
        self.sent.append((data, addr))


def connected_client(
    api_module: ModuleType,
    protocol: Any,
    port: int,
    host: str | None,
) -> tuple[Any, FakeTransport]:
    """Create a client wired to a supplied shared protocol."""
    client = api_module.MarstekUDPClient(None, host=host, port=port)
    transport = FakeTransport()
    client.transport = transport
    client.protocol = protocol
    client._connected = True
    return client, transport


@pytest.mark.asyncio
async def test_protocol_decodes_each_datagram_once(api_module: ModuleType, monkeypatch) -> None:
    """A single parsed message is shared by pending routes and handlers."""
    protocol = api_module.MarstekProtocol(port=30100)
    client, _ = connected_client(api_module, protocol, 30100, "192.0.2.10")
    api_module._clients_by_port[30100] = [client]
    received: list[dict[str, Any]] = []
    client.register_handler(lambda message, addr: received.append(message))

    real_loads = json.loads
    decode_count = 0

    def count_loads(data: str) -> dict[str, Any]:
        nonlocal decode_count
        decode_count += 1
        return real_loads(data)

    monkeypatch.setattr(api_module.json, "loads", count_loads)
    protocol.datagram_received(b'{"id": 17, "result": {"ok": true}}', ("192.0.2.10", 30000))

    assert decode_count == 1
    assert received == [{"id": 17, "result": {"ok": True}}]


@pytest.mark.asyncio
async def test_concurrent_clients_route_by_shared_id_and_host(api_module: ModuleType) -> None:
    """Concurrent commands cannot accept a reply for another client."""
    port = 30101
    protocol = api_module.MarstekProtocol(port=port)
    first, first_transport = connected_client(api_module, protocol, port, "192.0.2.10")
    second, second_transport = connected_client(api_module, protocol, port, "192.0.2.11")
    api_module._clients_by_port[port] = [first, second]

    first_command = asyncio.create_task(
        first.send_command("First.Get", timeout=1, max_attempts=1)
    )
    second_command = asyncio.create_task(
        second.send_command("Second.Get", timeout=1, max_attempts=1)
    )
    for _ in range(10):
        if first_transport.sent and second_transport.sent:
            break
        await asyncio.sleep(0)

    first_id = json.loads(first_transport.sent[0][0])["id"]
    second_id = json.loads(second_transport.sent[0][0])["id"]
    assert first_id != second_id

    protocol.datagram_received(
        json.dumps({"id": first_id, "result": {"wrong": True}}).encode(),
        ("192.0.2.11", 30000),
    )
    await asyncio.sleep(0)
    assert not first_command.done()

    protocol.datagram_received(
        json.dumps({"id": second_id, "result": {"second": True}}).encode(),
        ("192.0.2.11", 30000),
    )
    protocol.datagram_received(
        json.dumps({"id": first_id, "result": {"first": True}}).encode(),
        ("192.0.2.10", 30000),
    )

    assert await first_command == {"first": True}
    assert await second_command == {"second": True}
    assert protocol._pending_commands == {}


@pytest.mark.asyncio
async def test_same_message_id_is_routed_by_source_host(api_module: ModuleType) -> None:
    """Host-qualified routes keep colliding numeric IDs isolated."""
    protocol = api_module.MarstekProtocol(port=30104)
    first_response: asyncio.Future[dict[str, Any]] = (
        asyncio.get_running_loop().create_future()
    )
    second_response: asyncio.Future[dict[str, Any]] = (
        asyncio.get_running_loop().create_future()
    )
    protocol.register_pending_command("192.0.2.10", 99, first_response)
    protocol.register_pending_command("192.0.2.11", 99, second_response)
    api_module._clients_by_port[30104] = []

    protocol.datagram_received(
        b'{"id": 99, "result": {"device": "second"}}',
        ("192.0.2.11", 30000),
    )
    protocol.datagram_received(
        b'{"id": 99, "result": {"device": "first"}}',
        ("192.0.2.10", 30000),
    )

    assert await first_response == {"id": 99, "result": {"device": "first"}}
    assert await second_response == {"id": 99, "result": {"device": "second"}}


@pytest.mark.asyncio
async def test_retries_and_timeouts_remove_pending_route(api_module: ModuleType) -> None:
    """Timeout retries retain routing until the command's final cleanup."""
    port = 30102
    protocol = api_module.MarstekProtocol(port=port)
    client, transport = connected_client(api_module, protocol, port, "192.0.2.10")
    api_module._clients_by_port[port] = [client]
    client._compute_backoff_delay = lambda attempt: 0

    assert await client.send_command("No.Response", timeout=0.01, max_attempts=2) is None
    assert len(transport.sent) == 2
    assert protocol._pending_commands == {}


@pytest.mark.asyncio
async def test_discovery_handler_receives_parsed_broadcast_response(
    api_module: ModuleType,
    monkeypatch,
) -> None:
    """Discovery remains a persistent handler and receives decoded packets."""
    port = 30103
    protocol = api_module.MarstekProtocol(port=port)
    client, _ = connected_client(api_module, protocol, port, None)
    api_module._clients_by_port[port] = [client]
    monkeypatch.setattr(client, "_get_broadcast_addresses", lambda: ["255.255.255.255"])
    real_sleep = asyncio.sleep

    async def yield_immediately(delay: float) -> None:
        await real_sleep(0)

    monkeypatch.setattr(api_module.asyncio, "sleep", yield_immediately)
    discovery = asyncio.create_task(client.discover_devices(timeout=0.001))
    await real_sleep(0)
    protocol.datagram_received(
        b'{"id": 0, "result": {"device": "Venus", "ble_mac": "ble", "wifi_mac": "wifi"}}',
        ("192.0.2.12", 30000),
    )

    assert await discovery == [
        {
            "name": "Venus",
            "ip": "192.0.2.12",
            "mac": "ble",
            "firmware": 0,
            "ble_mac": "ble",
            "wifi_mac": "wifi",
            "wifi_name": None,
        }
    ]
