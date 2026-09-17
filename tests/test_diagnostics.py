"""Tests for diagnostics redaction."""
from __future__ import annotations

import json
from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest

from custom_components.marstek_local_api.const import DATA_COORDINATOR, DOMAIN
from custom_components.marstek_local_api.coordinator import (
    MarstekDataUpdateCoordinator,
    MarstekMultiDeviceCoordinator,
)
from custom_components.marstek_local_api.diagnostics import (
    async_get_config_entry_diagnostics,
)

SENSITIVE_VALUES = (
    "192.168.1.42",
    "192.168.1.1",
    "AA:BB:CC:DD:EE:FF",
    "11:22:33:44:55:66",
    "Home Network",
)


def _device_coordinator() -> MarstekDataUpdateCoordinator:
    coordinator = object.__new__(MarstekDataUpdateCoordinator)
    coordinator.data = {
        "device": {
            "device": "Venus E",
            "ver": "1.2.3",
            "ip": "192.168.1.42",
            "ble_mac": "AA:BB:CC:DD:EE:FF",
            "wifi_mac": "11:22:33:44:55:66",
            "wifi_name": "Home Network",
        },
        "wifi": {
            "ssid": "Home Network",
            "gateway": "192.168.1.1",
            "raw": {
                "ip_address": "192.168.1.42",
                "mac_address": "11:22:33:44:55:66",
            },
        },
        "_diagnostic": {
            "network": {
                "host": "192.168.1.42",
                "ble_address": "AA:BB:CC:DD:EE:FF",
            }
        },
        "battery": {"soc": 80},
    }
    coordinator.update_interval = timedelta(seconds=30)
    coordinator.api = MagicMock()
    coordinator.api.get_all_command_stats.return_value = {
        "Bat.GetStatus": {"supported": True}
    }
    coordinator.device_model = "Venus E"
    coordinator.firmware_version = "1.2.3"
    coordinator.name = "Venus E"
    coordinator.update_count = 4
    coordinator._last_update_start = 123.0
    return coordinator


def _entry() -> MagicMock:
    entry = MagicMock()
    entry.entry_id = "entry-id"
    entry.title = "Venus E (192.168.1.42)"
    entry.data = {
        "device": "Venus E",
        "ble_mac": "AA:BB:CC:DD:EE:FF",
    }
    return entry


def _assert_redacted(diagnostics: dict[str, Any]) -> None:
    serialized = json.dumps(diagnostics)

    for value in SENSITIVE_VALUES:
        assert value not in serialized


@pytest.mark.asyncio
async def test_single_device_diagnostics_redacts_nested_network_data() -> None:
    """Redact identifiers from entry and nested device diagnostic payloads."""
    entry = _entry()
    hass = MagicMock()
    hass.data = {DOMAIN: {entry.entry_id: {DATA_COORDINATOR: _device_coordinator()}}}

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    _assert_redacted(diagnostics)
    assert diagnostics["device"]["sensor_data"]["battery"] == {"soc": 80}
    assert diagnostics["device"]["compatibility_summary"]["supported_commands"] == [
        "Bat.GetStatus"
    ]


@pytest.mark.asyncio
async def test_multi_device_diagnostics_redacts_raw_payload_and_identifier_keys() -> None:
    """Redact identifiers from every device and the combined raw payload."""
    entry = _entry()
    first_device = _device_coordinator()
    second_device = _device_coordinator()
    second_device.data["device"]["ip"] = "192.168.1.1"
    multi_coordinator = object.__new__(MarstekMultiDeviceCoordinator)
    multi_coordinator.device_coordinators = {
        "AA:BB:CC:DD:EE:FF": first_device,
        "11:22:33:44:55:66": second_device,
    }
    multi_coordinator.data = {
        "_diagnostic": {
            "raw": {
                "wifi_name": "Home Network",
                "local_ip": "192.168.1.42",
                "wifi_mac": "11:22:33:44:55:66",
            }
        },
        "aggregates": {"total_battery_power": 300},
    }
    multi_coordinator.update_interval = timedelta(seconds=30)
    hass = MagicMock()
    hass.data = {DOMAIN: {entry.entry_id: {DATA_COORDINATOR: multi_coordinator}}}

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    _assert_redacted(diagnostics)
    assert diagnostics["entry"]["device_count"] == 2
    assert len(diagnostics["multi"]["devices"]) == 2
    assert diagnostics["multi"]["aggregates"] == {"total_battery_power": 300}
