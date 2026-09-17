"""Tests for coordinator polling cadence and multi-device aggregation."""
from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

from custom_components.marstek_local_api.coordinator import (
    MarstekDataUpdateCoordinator,
    MarstekMultiDeviceCoordinator,
)


def test_multi_device_aggregation_combines_capacity_energy_and_state(hass: Any) -> None:
    """Aggregate physical device data using documented charge/discharge semantics."""
    coordinator = MarstekMultiDeviceCoordinator(hass, [])
    coordinator.device_coordinators = {
        "first": type(
            "Coordinator",
            (),
            {
                "data": {
                    "es": {
                        "bat_power": 100,
                        "total_grid_input_energy": 50,
                        "total_grid_output_energy": 10,
                    },
                    "battery": {"rated_capacity": 1000, "bat_capacity": 600, "soc": 60},
                }
            },
        )(),
        "second": type(
            "Coordinator",
            (),
            {
                "data": {
                    "es": {
                        "bat_power": -25,
                        "total_grid_input_energy": 30,
                        "total_grid_output_energy": 5,
                    },
                    "battery": {"rated_capacity": 2000, "bat_capacity": 1000, "soc": 50},
                }
            },
        )(),
    }

    aggregates = coordinator._calculate_aggregates()

    assert aggregates["total_battery_power"] == 75
    assert aggregates["total_power_in"] == 100
    assert aggregates["total_power_out"] == 25
    assert aggregates["total_rated_capacity"] == 3000
    assert aggregates["total_remaining_capacity"] == 1600
    assert aggregates["average_soc"] == 160 / 3
    assert aggregates["total_available_capacity"] == 1400
    assert aggregates["combined_state"] == "conflicting"
    assert aggregates["total_grid_import"] == 80
    assert aggregates["total_grid_export"] == 15


async def test_data_coordinator_uses_tiered_polling_and_scales_values(
    hass: Any,
    no_delay: None,
) -> None:
    """Poll fast categories every cycle and medium/slow categories on schedule."""
    api = type("Api", (), {})()
    api.get_device_info = AsyncMock(return_value={"device": "VenusE", "ver": 154})
    api.get_es_status = AsyncMock(
        return_value={"bat_power": 150, "total_grid_input_energy": 20}
    )
    api.get_battery_status = AsyncMock(return_value={"bat_temp": 25, "bat_capacity": 500})
    api.get_em_status = AsyncMock(return_value={"ct_power": 5})
    api.get_es_mode = AsyncMock(return_value={"mode": "Auto"})
    api.get_wifi_status = AsyncMock(return_value={"ssid": "test"})
    api.get_ble_status = AsyncMock(return_value={"mac": "00"})
    api.get_pv_status = AsyncMock(return_value=None)
    api.get_command_stats = lambda _: None

    coordinator = MarstekDataUpdateCoordinator(
        hass,
        api,
        device_name="VenusE",
        firmware_version=154,
        device_model="VenusE",
    )
    coordinator.update_count = 10
    coordinator.data = {"device": {"device": "VenusE", "ver": 154}}

    data = await coordinator._async_update_data()

    assert data["es"] == {"bat_power": 150, "total_grid_input_energy": 2000}
    assert data["battery"] == {"bat_temp": 250, "bat_capacity": 500}
    api.get_es_status.assert_awaited_once()
    api.get_battery_status.assert_awaited_once()
    api.get_em_status.assert_awaited_once()
    api.get_es_mode.assert_awaited_once()
    api.get_device_info.assert_awaited_once()
    api.get_wifi_status.assert_awaited_once()
    api.get_ble_status.assert_awaited_once()
