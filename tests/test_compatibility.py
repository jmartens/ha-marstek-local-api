"""Tests for firmware- and hardware-specific value scaling."""
from __future__ import annotations

import pytest

from custom_components.marstek_local_api.compatibility import (
    CompatibilityMatrix,
    get_base_model,
    parse_hardware_version,
)


@pytest.mark.parametrize(
    ("model", "firmware", "field", "raw_value", "expected"),
    [
        ("VenusE", 153, "bat_temp", 25, 25),
        ("VenusE", 154, "bat_temp", 25, 250),
        ("VenusE", 153, "bat_capacity", 250800, 2508),
        ("VenusE", 154, "bat_capacity", 2508, 2508),
        ("VenusE 3.0", 138, "bat_temp", 25, 25),
        ("VenusE 3.0", 139, "bat_temp", 250, 25),
        ("VenusE 3.0", 139, "bat_capacity", 250, 2500),
        ("VenusE 3.0", 139, "bat_voltage", 5120, 51.2),
    ],
)
def test_scale_value_at_hardware_and_firmware_boundaries(
    model: str,
    firmware: int,
    field: str,
    raw_value: float,
    expected: float,
) -> None:
    """Select the correct divisor at each documented compatibility boundary."""
    matrix = CompatibilityMatrix(model, firmware)

    assert matrix.scale_value(raw_value, field) == expected


def test_scale_value_preserves_unknown_fields_and_none() -> None:
    """Leave values unchanged when no compatibility rule applies."""
    matrix = CompatibilityMatrix("VenusE", 154)

    assert matrix.scale_value(42, "unknown_field") == 42
    assert matrix.scale_value(None, "bat_power") is None


def test_model_version_helpers_handle_versioned_and_unversioned_models() -> None:
    """Parse version suffixes without changing the base model name."""
    assert parse_hardware_version("VenusE") == "2.0"
    assert parse_hardware_version("VenusE 3.0") == "3.0"
    assert get_base_model("VenusE 3.0 beta") == "VenusE"

