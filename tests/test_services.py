"""Tests for pure service validation helpers."""
from __future__ import annotations

from datetime import time

import pytest
import voluptuous as vol

from custom_components.marstek_local_api.services import (
    SERVICE_SET_MANUAL_SCHEDULE_SCHEMA,
    _days_to_week_set,
)


def test_schedule_schema_normalizes_service_data() -> None:
    """Coerce supported service values into the API-ready schedule shape."""
    validated = SERVICE_SET_MANUAL_SCHEDULE_SCHEMA(
        {
            "device_id": "device-id",
            "time_num": "2",
            "start_time": time(8, 0),
            "end_time": time(10, 30),
            "days": ["mon", "wed"],
            "power": "-500",
            "enabled": "false",
        }
    )

    assert validated["time_num"] == 2
    assert validated["power"] == -500
    assert validated["enabled"] is False
    assert _days_to_week_set(validated["days"]) == 5


def test_schedule_schema_rejects_out_of_range_slot() -> None:
    """Reject schedules beyond the device's supported slots."""
    with pytest.raises(vol.Invalid):
        SERVICE_SET_MANUAL_SCHEDULE_SCHEMA(
            {
                "device_id": "device-id",
                "time_num": 10,
                "start_time": time(8, 0),
                "end_time": time(10, 0),
            }
        )

