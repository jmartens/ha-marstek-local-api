"""Focused tests for command and retry diagnostics."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import types
import unittest
from pathlib import Path
from typing import Any


INTEGRATION_PATH = (
    Path(__file__).parent.parent / "custom_components" / "marstek_local_api"
)
PACKAGE_NAME = "custom_components.marstek_local_api"


def _load_module(module_name: str, path: Path) -> types.ModuleType:
    """Load an integration module without requiring Home Assistant."""
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _install_home_assistant_mocks() -> None:
    """Install the small Home Assistant surface required by coordinator.py."""
    homeassistant = types.ModuleType("homeassistant")
    homeassistant.__path__ = []
    helpers = types.ModuleType("homeassistant.helpers")

    config_entries = types.ModuleType("homeassistant.config_entries")
    config_entries.ConfigEntry = type("ConfigEntry", (), {})

    core = types.ModuleType("homeassistant.core")
    core.HomeAssistant = type("HomeAssistant", (), {})

    update_coordinator = types.ModuleType(
        "homeassistant.helpers.update_coordinator"
    )
    update_coordinator.DataUpdateCoordinator = type(
        "DataUpdateCoordinator", (), {}
    )
    update_coordinator.UpdateFailed = type("UpdateFailed", (Exception,), {})

    sys.modules.update(
        {
            "homeassistant": homeassistant,
            "homeassistant.config_entries": config_entries,
            "homeassistant.core": core,
            "homeassistant.helpers": helpers,
            "homeassistant.helpers.update_coordinator": update_coordinator,
        }
    )


def _load_integration_modules() -> tuple[types.ModuleType, types.ModuleType]:
    """Load the API and coordinator modules with their required dependencies."""
    custom_components = types.ModuleType("custom_components")
    custom_components.__path__ = [str(INTEGRATION_PATH.parent)]
    package = types.ModuleType(PACKAGE_NAME)
    package.__path__ = [str(INTEGRATION_PATH)]
    sys.modules["custom_components"] = custom_components
    sys.modules[PACKAGE_NAME] = package
    _install_home_assistant_mocks()

    _load_module(f"{PACKAGE_NAME}.const", INTEGRATION_PATH / "const.py")
    _load_module(
        f"{PACKAGE_NAME}.compatibility", INTEGRATION_PATH / "compatibility.py"
    )
    api = _load_module(f"{PACKAGE_NAME}.api", INTEGRATION_PATH / "api.py")
    coordinator = _load_module(
        f"{PACKAGE_NAME}.coordinator", INTEGRATION_PATH / "coordinator.py"
    )
    return api, coordinator


API_MODULE, COORDINATOR_MODULE = _load_integration_modules()


class CommandDiagnosticsTest(unittest.TestCase):
    """Verify attempt and logical command diagnostics remain distinct."""

    def test_retry_success_counts_one_successful_command(self) -> None:
        """A successful retry is one successful command and two attempts."""
        client = API_MODULE.MarstekUDPClient(hass=object())
        client._connected = True
        client._compute_backoff_delay = lambda attempt: 0
        sends = 0

        async def send_to_host(payload: str) -> None:
            nonlocal sends
            sends += 1
            if sends == 2:
                message_id = json.loads(payload)["id"]
                client._handlers[-1](
                    {"id": message_id, "result": {"status": "ok"}},
                    ("192.0.2.1", 30000),
                )

        client.host = "192.0.2.1"
        client._send_to_host = send_to_host
        result = asyncio.run(
            client.send_command(
                "ES.GetStatus", timeout=0.01, max_attempts=2
            )
        )

        stats = client.get_command_stats("ES.GetStatus")
        assert stats is not None
        self.assertEqual(result, {"status": "ok"})
        self.assertEqual(stats["total_attempts"], 2)
        self.assertEqual(stats["total_success"], 1)
        self.assertEqual(stats["total_timeouts"], 1)
        self.assertEqual(stats["total_commands"], 1)
        self.assertEqual(stats["total_command_success"], 1)
        self.assertEqual(stats["total_command_failures"], 0)

        diagnostics: dict[str, Any] = (
            COORDINATOR_MODULE.MarstekDataUpdateCoordinator
            ._build_command_diagnostics(None, "es", stats)
        )
        self.assertEqual(diagnostics["es_attempt_success_rate"], 50.0)
        self.assertEqual(diagnostics["es_command_success_rate"], 100.0)
        self.assertEqual(diagnostics["es_success_rate"], 100.0)

    def test_failed_command_is_distinct_from_failed_attempts(self) -> None:
        """Exhausted retries record one failed command and all failed attempts."""
        client = API_MODULE.MarstekUDPClient(hass=object())
        client._connected = True
        client._compute_backoff_delay = lambda attempt: 0

        async def send_to_host(payload: str) -> None:
            """Simulate a request which receives no UDP response."""

        client._send_to_host = send_to_host
        result = asyncio.run(
            client.send_command(
                "BAT.GetStatus", timeout=0.01, max_attempts=2
            )
        )

        stats = client.get_command_stats("BAT.GetStatus")
        assert stats is not None
        self.assertIsNone(result)
        self.assertEqual(stats["total_attempts"], 2)
        self.assertEqual(stats["total_commands"], 1)
        self.assertEqual(stats["total_command_success"], 0)
        self.assertEqual(stats["total_command_failures"], 1)


if __name__ == "__main__":
    unittest.main()
