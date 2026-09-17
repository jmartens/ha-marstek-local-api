"""Tests for non-blocking UDP subnet discovery."""

from __future__ import annotations

import sys
from types import ModuleType
from unittest.mock import AsyncMock

import pytest

from custom_components.marstek_local_api import api as api_module

dhcp_module = ModuleType("homeassistant.components.dhcp")
dhcp_module.DhcpServiceInfo = object
sys.modules["homeassistant.components.dhcp"] = dhcp_module

from custom_components.marstek_local_api import config_flow  # noqa: E402
from custom_components.marstek_local_api.api import MarstekUDPClient  # noqa: E402


class FakeTransport:
    """Minimal UDP transport used to exercise shared-client lifecycle."""

    def __init__(self) -> None:
        """Initialize the fake transport."""
        self.closed = False

    def close(self) -> None:
        """Record transport closure."""
        self.closed = True

    def get_extra_info(self, name: str):
        """Return no optional transport data."""
        return None


def test_get_broadcast_addresses_filters_non_lan_adapters() -> None:
    """Discover all suitable LAN broadcasts while excluding virtual adapters."""
    adapters = [
        {
            "name": "eth0",
            "enabled": True,
            "ipv4": [
                {"address": "192.168.4.10", "network_prefix": 24},
                {"address": "10.0.1.5", "network_prefix": 23},
            ],
        },
        {
            "name": "tun0",
            "enabled": True,
            "ipv4": [{"address": "10.8.0.2", "network_prefix": 24}],
        },
        {
            "name": "lo",
            "enabled": True,
            "ipv4": [{"address": "127.0.0.1", "network_prefix": 8}],
        },
        {
            "name": "wlan0",
            "enabled": False,
            "ipv4": [{"address": "172.16.1.2", "network_prefix": 16}],
        },
        {
            "name": "ppp0",
            "enabled": True,
            "ipv4": [{"address": "100.64.0.2", "network_prefix": 32}],
        },
    ]

    assert api_module._get_broadcast_addresses(adapters) == [
        "10.0.1.255",
        "192.168.4.255",
    ]


@pytest.mark.asyncio
async def test_adapter_enumeration_failure_uses_global_broadcast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fall back to the global broadcast when HA cannot list adapters."""
    client = MarstekUDPClient(object())
    monkeypatch.setattr(
        api_module,
        "async_get_adapters",
        AsyncMock(side_effect=RuntimeError("network service unavailable")),
    )

    assert await client._async_get_broadcast_addresses() == ["255.255.255.255"]


@pytest.mark.asyncio
async def test_config_discovery_keeps_existing_shared_client_connected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Discovery leases the existing UDP transport without pausing clients."""
    api_module._shared_transports.clear()
    api_module._shared_protocols.clear()
    api_module._transport_refcounts.clear()
    api_module._clients_by_port.clear()
    transport = FakeTransport()
    monkeypatch.setattr(
        MarstekUDPClient,
        "discover_devices",
        AsyncMock(return_value=[{"ip": "192.168.1.42"}]),
    )

    active_client = MarstekUDPClient(object())
    active_client.transport = transport
    active_client.protocol = object()
    active_client._connected = True
    api_module._shared_transports[active_client.port] = transport
    api_module._shared_protocols[active_client.port] = active_client.protocol
    api_module._transport_refcounts[active_client.port] = 1
    api_module._clients_by_port[active_client.port] = [active_client]

    devices = await config_flow.async_discover_devices(object())

    assert devices == [{"ip": "192.168.1.42"}]
    assert active_client._connected is True
    assert active_client.transport is transport
    assert transport.closed is False
    assert api_module._transport_refcounts[active_client.port] == 1

    await active_client.disconnect()
    assert transport.closed is True
