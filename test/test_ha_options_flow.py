"""Exercise options flow behavior against real Home Assistant."""

import unittest
from types import MappingProxyType
from unittest.mock import patch

from homeassistant.config_entries import ConfigEntries, ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import frame

from custom_components.marstek_local_api.config_flow import OptionsFlow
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

