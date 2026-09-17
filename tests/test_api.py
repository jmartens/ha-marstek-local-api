"""Tests for UDP command response matching and retry cleanup."""
from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from custom_components.marstek_local_api.api import MarstekUDPClient


class RespondingTransport:
    """Datagram transport that dispatches predefined responses to a client."""

    def __init__(self, client: MarstekUDPClient, responses: list[dict[str, Any]]) -> None:
        self.client = client
        self.responses = responses
        self.sent: list[tuple[dict[str, Any], tuple[str, int]]] = []

    def sendto(self, data: bytes, addr: tuple[str, int]) -> None:
        """Capture a command and asynchronously deliver the next response."""
        payload = json.loads(data)
        self.sent.append((payload, addr))
        if self.responses:
            response = self.responses.pop(0)
            asyncio.get_running_loop().create_task(
                self.client._handle_message(
                    json.dumps(response).encode(),
                    (addr[0], addr[1]),
                )
            )


def make_client(hass: Any, responses: list[dict[str, Any]]) -> RespondingTransport:
    """Build a connected client using an in-memory datagram transport."""
    client = MarstekUDPClient(hass, host="192.0.2.10")
    client._connected = True
    transport = RespondingTransport(client, responses)
    client.transport = transport  # type: ignore[assignment]
    return transport


async def test_send_command_returns_matching_response(hass: Any) -> None:
    """Return a matching JSON-RPC result and remove the temporary handler."""
    transport = make_client(hass, [{"id": 1, "result": {"soc": 80}}])
    client = transport.client

    assert await client.send_command("Bat.GetStatus", timeout=0.1) == {"soc": 80}
    assert len(transport.sent) == 1
    assert client._handlers == []
    stats = client.get_command_stats("Bat.GetStatus")
    assert stats is not None
    assert stats["total_success"] == 1


async def test_send_command_ignores_mismatched_host_until_valid_response(hass: Any) -> None:
    """Ignore packets from another device even if their message ID matches."""
    transport = make_client(hass, [])
    client = transport.client

    async def send_with_mismatch(message: str) -> None:
        payload = json.loads(message)
        await client._handle_message(
            json.dumps({"id": payload["id"], "result": {"soc": 10}}).encode(),
            ("192.0.2.11", 30000),
        )
        await client._handle_message(
            json.dumps({"id": payload["id"], "result": {"soc": 90}}).encode(),
            ("192.0.2.10", 30000),
        )

    client._send_to_host = send_with_mismatch  # type: ignore[method-assign]

    assert await client.send_command("Bat.GetStatus", timeout=0.1) == {"soc": 90}
    assert client._handlers == []


async def test_send_command_retries_timeouts_and_removes_handler(
    hass: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Retry a timed-out command without retaining its callback."""
    transport = make_client(hass, [])
    client = transport.client
    monkeypatch.setattr(client, "_compute_backoff_delay", lambda _: 0)

    assert await client.send_command("Bat.GetStatus", timeout=0.001, max_attempts=2) is None
    stats = client.get_command_stats("Bat.GetStatus")

    assert len(transport.sent) == 2
    assert client._handlers == []
    assert stats is not None
    assert stats["total_attempts"] == 2
    assert stats["total_timeouts"] == 2
