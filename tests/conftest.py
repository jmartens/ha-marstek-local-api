"""Shared fixtures for isolated integration tests."""
from __future__ import annotations

from collections.abc import AsyncIterator
from unittest.mock import MagicMock

import pytest


@pytest.fixture
def hass() -> MagicMock:
    """Provide the minimal Home Assistant object required by coordinators."""
    mock_hass = MagicMock()
    mock_hass.data = {}
    mock_hass.config_entries = MagicMock()
    return mock_hass


@pytest.fixture
async def no_delay(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    """Prevent coordinator polling delays from slowing isolated unit tests."""
    async def _sleep(_: float) -> None:
        return None

    monkeypatch.setattr(
        "custom_components.marstek_local_api.coordinator.asyncio.sleep",
        _sleep,
    )
    yield
