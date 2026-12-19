"""Exercise options flow behavior against real Home Assistant."""

import unittest
from types import MappingProxyType
from unittest.mock import patch

from homeassistant.config_entries import ConfigEntries, ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import frame

from custom_components.marstek_local_api.config_flow import ConfigFlow, OptionsFlow
from custom_components.marstek_local_api.const import DOMAIN


class OptionsFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.hass = HomeAssistant(".")
        frame.async_setup(self.hass)
        self.hass.config_entries = ConfigEntries(self.hass, {})
        self.entry = ConfigEntry(
            domain=DOMAIN,
            title="Marstek",
            data={"devices": [{"ble_mac": "one", "host": "host", "port": 30000}]},
            source="user",
            entry_id="test-entry",
            version=1,
            minor_version=1,
            unique_id=None,
            options={"scan_interval": 120, "other_option": "keep"},
            discovery_keys=MappingProxyType({}),
            subentries_data=(),
        )
        self.hass.config_entries._entries[self.entry.entry_id] = self.entry
        self.save = patch.object(self.hass.config_entries, "_async_schedule_save")
        self.save.start()
        await self.hass.async_start()
        self.flow = OptionsFlow(self.entry)
        self.flow.hass = self.hass
        self.flow.handler = self.entry.entry_id

    async def asyncTearDown(self):
        self.save.stop()
        await self.hass.async_stop()

    async def test_interval_preserves_unrelated_options(self):
        result = await self.flow.async_step_scan_interval({"scan_interval": 30})
        self.assertEqual(
            result["data"], {"scan_interval": 30, "other_option": "keep"}
        )

    async def test_rename_preserves_existing_options(self):
        result = await self.flow.async_step_rename_device(
            {"device": 0, "name": "Roof"}
        )
        self.assertEqual(result["data"], dict(self.entry.options))
        self.assertEqual(self.entry.data["devices"][0]["device"], "Roof")

    async def test_stale_rename_does_not_overwrite_new_device(self):
        devices = [
            *self.entry.data["devices"],
            {"ble_mac": "two", "host": "host2", "port": 30000},
        ]
        self.hass.config_entries.async_update_entry(
            self.entry, data={"devices": devices}
        )
        result = await self.flow.async_step_rename_device(
            {"device": 0, "name": "Roof"}
        )
        self.assertEqual(result["reason"], "configuration_changed")
        self.assertEqual(self.entry.data["devices"], devices)

    async def test_change_during_validation_does_not_overwrite(self):
        async def validate(*args):
            self.hass.config_entries.async_update_entry(
                self.entry, options={"scan_interval": 180, "other_option": "keep"}
            )
            return {"ble_mac": "two", "wifi_mac": None}

        with patch(
            "custom_components.marstek_local_api.config_flow.validate_input", validate
        ):
            result = await self.flow.async_step_add_device_manual(
                {"host": "host2", "port": 30000}
            )
        self.assertEqual(result["reason"], "configuration_changed")
        self.assertEqual(len(self.entry.data["devices"]), 1)

    async def test_manual_add_rejects_identity_from_another_system(self):
        other = ConfigEntry(
            domain=DOMAIN,
            title="Another system",
            data={"host": "other", "port": 30000, "wifi_mac": "AA:BB:CC:DD:EE:FF"},
            source="user",
            entry_id="other-entry",
            version=1,
            minor_version=1,
            unique_id=None,
            options={},
            discovery_keys=MappingProxyType({}),
            subentries_data=(),
        )
        self.hass.config_entries._entries[other.entry_id] = other
        async def validate(*args):
            return {"ble_mac": "aa-bb-cc-dd-ee-ff", "wifi_mac": None}

        with patch(
            "custom_components.marstek_local_api.config_flow.validate_input", validate
        ):
            result = await self.flow.async_step_add_device_manual(
                {"host": "different", "port": 30000}
            )
        self.assertEqual(result["errors"]["base"], "device_already_configured")
        self.assertEqual(len(self.entry.data["devices"]), 1)

    async def test_manual_add_requires_identity_and_unique_endpoint(self):
        async def validate_missing(*args):
            return {"ble_mac": None, "wifi_mac": None}

        async def validate_new(*args):
            return {"ble_mac": "new", "wifi_mac": None}

        with patch(
            "custom_components.marstek_local_api.config_flow.validate_input", validate_missing
        ):
            result = await self.flow.async_step_add_device_manual(
                {"host": "new", "port": 30000}
            )
        self.assertEqual(result["errors"]["base"], "cannot_identify")
        with patch(
            "custom_components.marstek_local_api.config_flow.validate_input", validate_new
        ):
            result = await self.flow.async_step_add_device_manual(
                {"host": "HOST", "port": 30000}
            )
        self.assertEqual(result["errors"]["base"], "device_already_configured")

    async def test_discovered_add_checks_identity_at_endpoint(self):
        self.flow._discovered_devices = [{
            "mac": "two", "ble_mac": "two", "ip": "host2",
            "name": "Venus", "firmware": 1,
        }]

        async def validate(*args):
            return {"ble_mac": "different", "wifi_mac": None}

        with patch(
            "custom_components.marstek_local_api.config_flow.validate_input", validate
        ):
            result = await self.flow.async_step_add_device({"device": "two"})
        self.assertEqual(result["errors"]["base"], "cannot_identify")
        self.assertEqual(len(self.entry.data["devices"]), 1)

    async def test_multi_discovery_rejects_partially_configured_system(self):
        flow = ConfigFlow()
        flow.hass = self.hass
        flow._discovered_devices = [
            {"ip": "host", "ble_mac": "one", "name": "A", "firmware": 1},
            {"ip": "host2", "ble_mac": "two", "name": "B", "firmware": 1},
        ]
        result = await flow.async_step_discovery({"device": "__all__"})
        self.assertEqual(result["reason"], "already_configured")

