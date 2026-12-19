"""Verify Home Assistant's registry behavior before migrating batteries."""

import asyncio
from types import MappingProxyType
import unittest
from unittest.mock import patch

from homeassistant.config_entries import ConfigEntries, ConfigEntry, ConfigSubentry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er, frame

from custom_components.marstek_local_api.const import DOMAIN
from custom_components.marstek_local_api import async_migrate_entry


class SubentryRegistryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.hass = HomeAssistant(".")
        frame.async_setup(self.hass)
        self.hass.config_entries = ConfigEntries(self.hass, {})
        self.hass.config_entries._initialized.set()
        dr.async_setup(self.hass)
        self.devices = dr.async_get(self.hass)
        self.entities = er.async_get(self.hass)
        await asyncio.wait_for(self.devices.async_load(load_empty=True), 5)
        await asyncio.wait_for(self.entities.async_load(load_empty=True), 5)
        self.entry = ConfigEntry(
            domain=DOMAIN,
            title="Marstek",
            data={},
            source="user",
            entry_id="test-entry",
            version=1,
            minor_version=1,
            unique_id=None,
            options={},
            discovery_keys=MappingProxyType({}),
            subentries_data=(),
        )
        self.hass.config_entries._entries[self.entry.entry_id] = self.entry
        self.saves = [
            patch.object(self.devices, "async_schedule_save"),
            patch.object(self.entities, "async_schedule_save"),
            patch.object(self.hass.config_entries, "_async_schedule_save"),
        ]
        for item in self.saves:
            item.start()
        await asyncio.wait_for(self.hass.async_start(), 5)

    async def asyncTearDown(self):
        for item in reversed(self.saves):
            item.stop()
        await self.hass.async_stop()

    async def test_association_preserves_ids_but_removal_deletes_records(self):
        mac = "AA:BB:CC:DD:EE:FF"
        device = self.devices.async_get_or_create(
            config_entry_id=self.entry.entry_id, identifiers={(DOMAIN, mac)}
        )
        entity = self.entities.async_get_or_create(
            "sensor",
            DOMAIN,
            f"{mac}_power",
            suggested_object_id="battery_power",
            config_entry=self.entry,
            device_id=device.id,
        )
        subentry = ConfigSubentry(
            data=MappingProxyType({"ble_mac": mac}),
            subentry_type="battery",
            title="Battery",
            unique_id=mac,
        )
        self.hass.config_entries.async_add_subentry(self.entry, subentry)
        moved_device = self.devices.async_update_device(
            device.id, new_config_subentry_id=subentry.subentry_id
        )
        moved_entity = self.entities.async_get_or_create(
            "sensor",
            DOMAIN,
            f"{mac}_power",
            config_entry=self.entry,
            config_subentry_id=subentry.subentry_id,
            device_id=moved_device.id,
        )
        self.assertEqual(moved_device.id, device.id)
        self.assertEqual(moved_entity.entity_id, entity.entity_id)
        self.assertEqual(moved_entity.config_subentry_id, subentry.subentry_id)
        self.assertEqual(moved_device.config_subentry_id, subentry.subentry_id)

        self.hass.config_entries.async_remove_subentry(
            self.entry, subentry.subentry_id
        )
        self.assertIsNone(self.devices.async_get(device.id))
        self.assertIsNone(self.entities.async_get(entity.entity_id))

    async def test_removing_subentry_preserves_parent_owned_registry_records(self):
        mac = "AA:BB:CC:DD:EE:FF"
        device = self.devices.async_get_or_create(
            config_entry_id=self.entry.entry_id, identifiers={(DOMAIN, mac)}
        )
        entity = self.entities.async_get_or_create(
            "sensor",
            DOMAIN,
            f"{mac}_power",
            suggested_object_id="battery_power",
            config_entry=self.entry,
            device_id=device.id,
        )
        subentry = ConfigSubentry(
            data=MappingProxyType({"ble_mac": mac}),
            subentry_type="battery",
            title="Battery",
            unique_id=mac,
        )
        self.hass.config_entries.async_add_subentry(self.entry, subentry)

        self.assertTrue(
            self.hass.config_entries.async_remove_subentry(
                self.entry, subentry.subentry_id
            )
        )
        self.assertEqual(self.devices.async_get(device.id), device)
        self.assertEqual(self.entities.async_get(entity.entity_id), entity)
        self.assertIsNone(self.entities.async_get(entity.entity_id).config_subentry_id)

    async def test_migration_rejects_existing_subentry_owned_records(self):
        data = {"ble_mac": "A", "host": "one", "port": 30000}
        self.hass.config_entries.async_update_entry(self.entry, data=data)
        subentry = ConfigSubentry(
            data=MappingProxyType(data), subentry_type="battery",
            title="A", unique_id="A",
        )
        self.hass.config_entries.async_add_subentry(self.entry, subentry)
        device = self.devices.async_get_or_create(
            config_entry_id=self.entry.entry_id,
            config_subentry_id=subentry.subentry_id,
            identifiers={(DOMAIN, "A")},
        )
        self.assertFalse(await async_migrate_entry(self.hass, self.entry))
        self.assertEqual(self.entry.version, 1)
        self.assertEqual(self.devices.async_get(device.id), device)


if __name__ == "__main__":
    unittest.main()
