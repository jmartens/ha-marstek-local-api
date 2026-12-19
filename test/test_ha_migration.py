"""Versioned migration against Home Assistant's actual config and registries."""

import asyncio
import time
from types import MappingProxyType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import attr

from homeassistant import loader
from homeassistant.config_entries import (
    ConfigEntries, ConfigEntry, ConfigEntryState, ConfigSubentry, current_entry,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er, frame

import voluptuous as vol

from custom_components.marstek_local_api import async_migrate_entry
from custom_components.marstek_local_api import coordinator as coordinator_module
from custom_components.marstek_local_api import sensor as sensor_module
from custom_components.marstek_local_api import services as services_module
from custom_components.marstek_local_api.config_flow import (
    BatterySubentryFlow, CannotConnect, ConfigFlow, OptionsFlow,
)
from custom_components.marstek_local_api.const import DATA_COORDINATOR, DOMAIN
from custom_components.marstek_local_api.migration import MIGRATION_KEY, battery_data


def device(mac, host):
    return {
        "ble_mac": mac, "wifi_mac": None, "host": host, "port": 30000,
        "device": "VenusC", "firmware": 1,
    }


class MigrationTests(unittest.IsolatedAsyncioTestCase):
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
        self.patches = [
            patch.object(self.devices, "async_schedule_save"),
            patch.object(self.entities, "async_schedule_save"),
            patch.object(self.hass.config_entries, "_async_schedule_save"),
        ]
        for item in self.patches:
            item.start()
        await self.hass.async_start()

    async def asyncTearDown(self):
        for item in reversed(self.patches):
            item.stop()
        await self.hass.async_stop()

    def make_entry(self, data, entry_id="test"):
        entry = ConfigEntry(
            domain=DOMAIN, title="Marstek", data=data, source="user",
            entry_id=entry_id, version=1, minor_version=1, unique_id=None,
            options={"scan_interval": 180, "other": "keep"},
            discovery_keys=MappingProxyType({}), subentries_data=(),
        )
        self.hass.config_entries._entries[entry.entry_id] = entry
        return entry

    def register(self, entry, identifier, unique_id):
        device_entry = self.devices.async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={(DOMAIN, identifier)}
        )
        entity = self.entities.async_get_or_create(
            "sensor", DOMAIN, unique_id, suggested_object_id="existing_sensor",
            config_entry=entry, device_id=device_entry.id,
        )
        return device_entry, entity

    def reconfigure_flow(self, entry, subentry):
        flow = BatterySubentryFlow()
        flow.hass = self.hass
        flow.handler = (entry.entry_id, "battery")
        flow.context = {"source": "reconfigure", "subentry_id": subentry.subentry_id}
        return flow

    async def start_add(self, entry):
        with patch(
            "homeassistant.config_entries._async_get_flow_handler",
            new=AsyncMock(return_value=ConfigFlow),
        ):
            return await self.hass.config_entries.subentries.async_init(
                (entry.entry_id, "battery"), context={"source": "user"}
            )

    async def test_single_offline_migration_is_idempotent_and_preserves_registry(self):
        original = device("AA:BB:CC:DD:EE:01", "offline")
        entry = self.make_entry(original)
        registered_device, entity = self.register(
            entry, original["ble_mac"], original["ble_mac"] + "_battery_soc"
        )
        with patch(
            "custom_components.marstek_local_api.api.MarstekUDPClient.connect",
            side_effect=AssertionError("migration must not contact hardware"),
        ):
            self.assertTrue(await async_migrate_entry(self.hass, entry))
            first = tuple(entry.subentries)
            self.assertTrue(await async_migrate_entry(self.hass, entry))
        self.assertEqual(entry.version, 2)
        self.assertEqual(tuple(entry.subentries), first)
        self.assertEqual(battery_data(entry), [original])
        self.assertEqual(dict(entry.options), {"scan_interval": 180, "other": "keep"})
        self.assertEqual(self.devices.async_get(registered_device.id), registered_device)
        self.assertEqual(self.entities.async_get(entity.entity_id), entity)
        self.assertIsNone(self.entities.async_get(entity.entity_id).config_subentry_id)

    async def test_multi_preserves_legacy_system_identity_and_records(self):
        first, second = device("A", "offline1"), device("B", "offline2")
        entry = self.make_entry({"devices": [first, second]})
        system, aggregate = self.register(
            entry, "system_A_B", "A_B_system_total_grid_import"
        )
        physical, sensor = self.register(entry, "A", "A_battery_soc")
        self.assertTrue(await async_migrate_entry(self.hass, entry))
        self.assertEqual(entry.data[MIGRATION_KEY]["system_id"], "A_B")
        self.assertTrue(entry.data[MIGRATION_KEY]["history_safe"])
        self.assertEqual(battery_data(entry), [first, second])
        self.assertEqual(self.devices.async_get(system.id), system)
        self.assertEqual(self.entities.async_get(aggregate.entity_id), aggregate)
        self.assertEqual(self.devices.async_get(physical.id), physical)
        self.assertEqual(self.entities.async_get(sensor.entity_id), sensor)

    async def test_partial_legacy_identity_is_preserved_but_energy_is_blocked(self):
        entry = self.make_entry({"devices": [device("A", "one"), device("B", "two")]})
        self.register(entry, "system_A", "A_system_total_grid_import")
        self.assertTrue(await async_migrate_entry(self.hass, entry))
        self.assertEqual(entry.data[MIGRATION_KEY]["system_id"], "A")
        self.assertFalse(entry.data[MIGRATION_KEY]["history_safe"])

    async def test_missing_first_start_uses_all_configured_ids(self):
        entry = self.make_entry({"devices": [device("A", "offline"), device("B", "offline2")]})
        self.assertTrue(await async_migrate_entry(self.hass, entry))
        self.assertEqual(entry.data[MIGRATION_KEY]["system_id"], "A_B")
        self.assertTrue(entry.data[MIGRATION_KEY]["history_safe"])

    async def test_single_with_anomalous_aggregate_retains_identity_without_guessing(self):
        entry = self.make_entry(device("A", "one"))
        self.register(entry, "system_old", "old_system_total_grid_import")
        self.assertTrue(await async_migrate_entry(self.hass, entry))
        self.assertEqual(entry.data[MIGRATION_KEY]["system_id"], "old")
        self.assertFalse(entry.data[MIGRATION_KEY]["history_safe"])

    async def test_interrupted_migration_resumes_without_duplicating_subentries(self):
        first, second = device("A", "one"), device("B", "two")
        entry = self.make_entry({"devices": [first, second]})
        subentry = ConfigSubentry(
            data=MappingProxyType(first), subentry_type="battery",
            title="A", unique_id="A",
        )
        self.hass.config_entries.async_add_subentry(entry, subentry)
        self.assertTrue(await async_migrate_entry(self.hass, entry))
        self.assertIn(subentry.subentry_id, entry.subentries)
        self.assertEqual(len(entry.subentries), 2)
        self.assertTrue(await async_migrate_entry(self.hass, entry))
        self.assertEqual(len(entry.subentries), 2)

    async def test_multiple_historical_identities_do_not_guess_or_modify(self):
        data = {"devices": [device("A", "one"), device("B", "two")]}
        entry = self.make_entry(data)
        self.register(entry, "system_A", "A_system_total_grid_import")
        self.register(entry, "system_A_B", "A_B_system_total_grid_import")
        self.assertFalse(await async_migrate_entry(self.hass, entry))
        self.assertEqual(entry.version, 1)
        self.assertEqual(dict(entry.data), data)
        self.assertFalse(entry.subentries)

    async def test_cross_system_duplicate_stops_before_writing(self):
        entry = self.make_entry({"devices": [device("A", "one"), device("B", "two")]})
        self.make_entry(device("b", "other"), "other")
        self.assertFalse(await async_migrate_entry(self.hass, entry))
        self.assertEqual(entry.version, 1)
        self.assertFalse(entry.subentries)

    async def test_runtime_reads_subentries_and_native_removal_preserves_registry(self):
        from custom_components import marstek_local_api as integration

        entry = self.make_entry({"devices": [device("A", "one"), device("B", "two")]})
        system, aggregate = self.register(
            entry, "system_A_B", "A_B_system_total_grid_import"
        )
        physical, sensor = self.register(entry, "B", "B_battery_soc")
        self.assertTrue(await async_migrate_entry(self.hass, entry))
        entry._async_set_state(self.hass, ConfigEntryState.SETUP_IN_PROGRESS, None)
        token = current_entry.set(entry)

        class FakeAPI:
            def __init__(self, hass, host, port, remote_port):
                self.host = host
                self.commands = []

            async def connect(self):
                pass

            async def disconnect(self):
                pass

            async def set_es_mode(self, command):
                self.commands.append(command)
                return True

        async def poll(child):
            return {"es": {"bat_power": 1, "total_grid_input_energy": 10}}

        try:
            with (
                patch.object(coordinator_module, "MarstekUDPClient", FakeAPI),
                patch.object(coordinator_module.random, "uniform", return_value=0),
                patch.object(coordinator_module.MarstekDataUpdateCoordinator, "_async_poll_device", poll),
                patch.object(services_module, "_refresh_after_write", new=AsyncMock()),
                patch.object(integration, "async_reload_entry", new=AsyncMock()) as reload_entry,
                patch.object(self.hass.config_entries, "async_forward_entry_setups", new=AsyncMock()),
                patch.object(self.hass.config_entries, "async_unload_platforms", new=AsyncMock(return_value=True)),
            ):
                self.assertTrue(await integration.async_setup_entry(self.hass, entry))
                parent = self.hass.data[DOMAIN][entry.entry_id][DATA_COORDINATOR]
                self.assertEqual(parent.system_id, "A_B")
                self.assertTrue(parent.aggregate_history_safe)
                entities = []
                await sensor_module.async_setup_entry(self.hass, entry, entities.extend)
                self.assertIn(aggregate.unique_id, {item.unique_id for item in entities})
                self.assertIn(sensor.unique_id, {item.unique_id for item in entities})
                await self.hass.services.async_call(
                    DOMAIN,
                    "set_passive_mode",
                    {"device_id": physical.id, "power": 100, "duration": 60},
                    blocking=True,
                )
                self.assertEqual(
                    parent.device_coordinators["B"].api.commands[0]["passive_cfg"],
                    {"power": 100, "cd_time": 60},
                )
                target = next(s for s in entry.subentries.values() if s.unique_id == "B")
                flow = self.reconfigure_flow(entry, target)
                with patch(
                    "custom_components.marstek_local_api.config_flow.validate_input",
                    new=AsyncMock(return_value={"ble_mac": "B"}),
                ):
                    result = await flow.async_step_reconfigure(
                        {"host": "moved", "port": 30001, "scan_interval": 45}
                    )
                self.assertEqual(result["reason"], "reconfigure_successful")
                await self.hass.async_block_till_done()
                reload_entry.assert_awaited()
                self.assertTrue(await integration.async_unload_entry(self.hass, entry))
                self.assertTrue(await integration.async_setup_entry(self.hass, entry))
                parent = self.hass.data[DOMAIN][entry.entry_id][DATA_COORDINATOR]
                self.assertEqual(parent.device_coordinators["B"].api.host, "moved")
                self.assertEqual(
                    parent.device_coordinators["B"].update_interval.total_seconds(), 45
                )
                reload_entry.reset_mock()
                added_mac = "AA:BB:CC:DD:EE:03"
                form = await self.start_add(entry)
                with patch(
                    "custom_components.marstek_local_api.config_flow.validate_input",
                    new=AsyncMock(return_value={
                        "ble_mac": added_mac, "wifi_mac": None,
                        "device": "VenusC", "firmware": 1,
                    }),
                ):
                    result = await self.hass.config_entries.subentries.async_configure(
                        form["flow_id"], {"host": "three", "port": 30000, "scan_interval": 60}
                    )
                self.assertEqual(result["type"], "create_entry")
                await self.hass.async_block_till_done()
                reload_entry.assert_awaited()
                self.assertTrue(await integration.async_unload_entry(self.hass, entry))
                self.assertTrue(await integration.async_setup_entry(self.hass, entry))
                parent = self.hass.data[DOMAIN][entry.entry_id][DATA_COORDINATOR]
                self.assertEqual(parent.system_id, "A_B")
                self.assertFalse(parent.aggregate_history_safe)
                self.assertIn(added_mac, parent.get_device_macs())
                self.assertEqual(self.entities.async_get(aggregate.entity_id), aggregate)
                reload_entry.reset_mock()
                self.hass.config_entries.async_remove_subentry(entry, target.subentry_id)
                await self.hass.async_block_till_done()
                reload_entry.assert_awaited()
                self.assertEqual(self.devices.async_get(physical.id), physical)
                self.assertEqual(self.entities.async_get(sensor.entity_id), sensor)
                self.assertEqual(self.devices.async_get(system.id), system)
                self.assertEqual(self.entities.async_get(aggregate.entity_id), aggregate)
                self.assertTrue(await async_migrate_entry(self.hass, entry))
                self.assertEqual(len(entry.subentries), 2)
                self.assertTrue(await integration.async_unload_entry(self.hass, entry))
                self.assertTrue(await integration.async_setup_entry(self.hass, entry))
                parent = self.hass.data[DOMAIN][entry.entry_id][DATA_COORDINATOR]
                self.assertEqual(parent.get_device_macs(), ["A", added_mac])
                self.assertEqual(parent.system_id, "A_B")
                self.assertFalse(parent.aggregate_history_safe)
                self.assertIsNone(parent._sum_energy_counter("total_grid_input_energy"))
                entities.clear()
                await sensor_module.async_setup_entry(self.hass, entry, entities.extend)
                self.assertIn(aggregate.unique_id, {item.unique_id for item in entities})
                self.assertTrue(await integration.async_unload_entry(self.hass, entry))
        finally:
            current_entry.reset(token)

    async def test_single_runtime_and_options_use_migrated_configuration(self):
        from custom_components import marstek_local_api as integration

        entry = self.make_entry(device("A", "old"))
        self.assertTrue(await async_migrate_entry(self.hass, entry))
        subentry = next(iter(entry.subentries.values()))
        self.hass.config_entries.async_update_subentry(
            entry, subentry,
            data={**subentry.data, "host": "new", "port": 30001, "scan_interval": 45},
        )
        options = OptionsFlow(entry)
        options.hass = self.hass
        options.handler = entry.entry_id
        result = await options.async_step_scan_interval({"scan_interval": 90})
        self.assertEqual(result["data"], {"scan_interval": 90, "other": "keep"})
        self.assertEqual(
            (await options.async_step_add_device())["reason"], "membership_locked"
        )
        entry._async_set_state(self.hass, ConfigEntryState.SETUP_IN_PROGRESS, None)
        token = current_entry.set(entry)

        class FakeAPI:
            def __init__(self, hass, host, port, remote_port):
                self.host, self.port, self.remote_port = host, port, remote_port

            async def connect(self):
                pass

            async def disconnect(self):
                pass

        async def poll(child):
            return {"es": {"bat_power": 1}}

        try:
            with (
                patch.object(integration, "MarstekUDPClient", FakeAPI),
                patch.object(coordinator_module.MarstekDataUpdateCoordinator, "_async_poll_device", poll),
                patch.object(integration, "async_setup_services", new=AsyncMock()),
                patch.object(integration, "async_unload_services", new=AsyncMock()),
                patch.object(self.hass.config_entries, "async_forward_entry_setups", new=AsyncMock()),
                patch.object(self.hass.config_entries, "async_unload_platforms", new=AsyncMock(return_value=True)),
            ):
                self.assertTrue(await integration.async_setup_entry(self.hass, entry))
                child = self.hass.data[DOMAIN][entry.entry_id][DATA_COORDINATOR]
                self.assertEqual((child.api.host, child.api.port, child.api.remote_port), ("new", 30001, 30001))
                self.assertEqual(child.update_interval.total_seconds(), 45)
                entities = []
                await sensor_module.async_setup_entry(self.hass, entry, entities.extend)
                self.assertIn("A_battery_soc", {item.unique_id for item in entities})
                self.assertTrue(await integration.async_unload_entry(self.hass, entry))
        finally:
            current_entry.reset(token)

    async def test_dhcp_updates_migrated_battery_address_and_preserves_settings(self):
        original = {
            **device("AA:BB:CC:DD:EE:01", "old"),
            "wifi_mac": "AA:BB:CC:DD:EE:02",
            "port": 30001,
            "scan_interval": 45,
        }
        entry = self.make_entry(original)
        self.assertTrue(await async_migrate_entry(self.hass, entry))
        subentry = next(iter(entry.subentries.values()))
        listener = AsyncMock()
        entry.add_update_listener(listener)
        flow = ConfigFlow()
        flow.hass = self.hass
        flow.context = {"source": "dhcp"}
        discovered = SimpleNamespace(ip="new", macaddress="AABBCCDDEE02")
        info = {
            "ble_mac": original["ble_mac"], "wifi_mac": original["wifi_mac"],
            "device": "VenusC", "firmware": 1, "title": "VenusC",
        }
        with patch(
            "custom_components.marstek_local_api.config_flow.validate_input",
            new=AsyncMock(return_value=info),
        ) as validate:
            result = await flow.async_step_dhcp(discovered)
        await self.hass.async_block_till_done()
        self.assertEqual(result["reason"], "already_configured")
        self.assertEqual(dict(subentry.data), {**original, "host": "new"})
        validate.assert_awaited_once_with(
            self.hass, {"host": "new", "port": 30001}, use_ephemeral_port=True
        )
        listener.assert_awaited_once_with(self.hass, entry)

    async def test_dhcp_does_not_update_address_to_conflicting_endpoint(self):
        first = {
            **device("AA:BB:CC:DD:EE:01", "old"),
            "wifi_mac": "AA:BB:CC:DD:EE:02",
        }
        entry = self.make_entry({"devices": [first, device("AA:BB:CC:DD:EE:03", "new")]})
        self.assertTrue(await async_migrate_entry(self.hass, entry))
        subentry = next(s for s in entry.subentries.values() if s.unique_id == first["ble_mac"])
        flow = ConfigFlow()
        flow.hass = self.hass
        flow.context = {"source": "dhcp"}
        info = {"ble_mac": first["ble_mac"], "wifi_mac": first["wifi_mac"]}
        with patch(
            "custom_components.marstek_local_api.config_flow.validate_input",
            new=AsyncMock(return_value=info),
        ):
            result = await flow.async_step_dhcp(
                SimpleNamespace(ip="new", macaddress="AABBCCDDEE02")
            )
        self.assertEqual(result["reason"], "already_configured")
        self.assertEqual(subentry.data["host"], "old")

    async def test_dhcp_rejects_battery_identity_mismatch(self):
        original = {
            **device("AA:BB:CC:DD:EE:01", "old"),
            "wifi_mac": "AA:BB:CC:DD:EE:02",
        }
        entry = self.make_entry(original)
        self.assertTrue(await async_migrate_entry(self.hass, entry))
        subentry = next(iter(entry.subentries.values()))
        flow = ConfigFlow()
        flow.hass = self.hass
        flow.context = {"source": "dhcp"}
        info = {
            "ble_mac": "AA:BB:CC:DD:EE:03",
            "wifi_mac": original["wifi_mac"],
        }
        with patch(
            "custom_components.marstek_local_api.config_flow.validate_input",
            new=AsyncMock(return_value=info),
        ):
            result = await flow.async_step_dhcp(
                SimpleNamespace(ip="new", macaddress="AABBCCDDEE02")
            )
        self.assertEqual(result["reason"], "cannot_identify")
        self.assertEqual(subentry.data["host"], "old")

    async def test_reconfigure_validates_identity_endpoint_and_interval(self):
        entry = self.make_entry(device("AA:BB:CC:DD:EE:FF", "old"))
        await async_migrate_entry(self.hass, entry)
        subentry = next(iter(entry.subentries.values()))
        flow = self.reconfigure_flow(entry, subentry)
        form = await flow.async_step_reconfigure()
        with self.assertRaises(vol.Invalid):
            form["data_schema"]({"host": "new", "port": 30001, "scan_interval": 14})
        with self.assertRaises(vol.Invalid):
            form["data_schema"]({"host": "new", "port": 30001, "scan_interval": 901})
        with self.assertRaises(vol.Invalid):
            form["data_schema"]({"host": " ", "port": 30001, "scan_interval": 60})
        with self.assertRaises(vol.Invalid):
            form["data_schema"]({"host": "new", "port": 65536, "scan_interval": 60})
        values = {"host": "new", "port": 30001, "scan_interval": 45}
        with patch(
            "custom_components.marstek_local_api.config_flow.validate_input",
            new=AsyncMock(return_value={"ble_mac": "aa-bb-cc-dd-ee-ff"}),
        ) as validate:
            result = await flow.async_step_reconfigure(values)
        self.assertEqual(result["reason"], "reconfigure_successful")
        validate.assert_awaited_once_with(self.hass, values)
        self.assertEqual(subentry.data["host"], "new")
        self.assertEqual(subentry.data["port"], 30001)
        self.assertEqual(subentry.data["scan_interval"], 45)
        self.assertEqual(subentry.data["ble_mac"], "AA:BB:CC:DD:EE:FF")
        self.assertEqual(entry.options["other"], "keep")

    async def test_reconfigure_rejects_mismatch_and_duplicate_without_changes(self):
        entry = self.make_entry({"devices": [device("A", "one"), device("B", "two")]})
        await async_migrate_entry(self.hass, entry)
        subentry = next(s for s in entry.subentries.values() if s.unique_id == "A")
        original = dict(subentry.data)
        flow = self.reconfigure_flow(entry, subentry)
        values = {"host": "two", "port": 30000, "scan_interval": 60}
        with patch(
            "custom_components.marstek_local_api.config_flow.validate_input",
            new=AsyncMock(return_value={"ble_mac": "B"}),
        ):
            result = await flow.async_step_reconfigure(values)
        self.assertEqual(result["errors"]["base"], "identity_mismatch")
        with patch(
            "custom_components.marstek_local_api.config_flow.validate_input",
            new=AsyncMock(return_value={"ble_mac": "A"}),
        ):
            result = await flow.async_step_reconfigure(values)
        self.assertEqual(result["errors"]["base"], "device_already_configured")
        with patch(
            "custom_components.marstek_local_api.config_flow.validate_input",
            new=AsyncMock(side_effect=CannotConnect),
        ):
            result = await flow.async_step_reconfigure(values)
        self.assertEqual(result["errors"]["base"], "cannot_connect")
        self.assertEqual(dict(subentry.data), original)

    async def test_reconfigure_concurrent_change_does_not_overwrite(self):
        entry = self.make_entry(device("A", "old"))
        await async_migrate_entry(self.hass, entry)
        subentry = next(iter(entry.subentries.values()))
        flow = self.reconfigure_flow(entry, subentry)
        await flow.async_step_reconfigure()

        async def validate(*args):
            self.hass.config_entries.async_update_subentry(
                entry, subentry, data={**subentry.data, "scan_interval": 120}
            )
            return {"ble_mac": "A"}

        with patch("custom_components.marstek_local_api.config_flow.validate_input", validate):
            result = await flow.async_step_reconfigure(
                {"host": "new", "port": 30000, "scan_interval": 60}
            )
        self.assertEqual(result["reason"], "configuration_changed")
        self.assertEqual(subentry.data["host"], "old")
        self.assertEqual(subentry.data["scan_interval"], 120)

    async def test_add_to_single_transitions_to_multi_preserving_registry(self):
        from custom_components import marstek_local_api as integration

        first = "AA:BB:CC:DD:EE:01"
        second = "AA:BB:CC:DD:EE:02"
        entry = self.make_entry(device(first, "one"))
        registered_device, registered_entity = self.register(
            entry, first, first + "_battery_soc"
        )
        self.assertTrue(await async_migrate_entry(self.hass, entry))
        form = await self.start_add(entry)
        values = {"host": "two", "port": 30001, "scan_interval": 45}
        with patch(
            "custom_components.marstek_local_api.config_flow.validate_input",
            new=AsyncMock(return_value={
                "ble_mac": second, "wifi_mac": None, "device": "VenusC", "firmware": 1,
            }),
        ) as validate:
            result = await self.hass.config_entries.subentries.async_configure(
                form["flow_id"], values
            )
        self.assertEqual(result["type"], "create_entry")
        validate.assert_awaited_once_with(self.hass, values)
        self.assertEqual(len(entry.subentries), 2)
        self.assertEqual(entry.options["other"], "keep")
        self.assertEqual(self.devices.async_get(registered_device.id), registered_device)
        self.assertEqual(self.entities.async_get(registered_entity.entity_id), registered_entity)

        class FakeAPI:
            def __init__(self, hass, host, port, remote_port):
                self.host = host

            async def connect(self):
                pass

            async def disconnect(self):
                pass

        async def poll(child):
            return {}

        entry._async_set_state(self.hass, ConfigEntryState.SETUP_IN_PROGRESS, None)
        token = current_entry.set(entry)
        try:
            with (
                patch.object(coordinator_module, "MarstekUDPClient", FakeAPI),
                patch.object(coordinator_module.random, "uniform", return_value=0),
                patch.object(coordinator_module.MarstekDataUpdateCoordinator, "_async_poll_device", poll),
                patch.object(integration, "async_setup_services", new=AsyncMock()),
                patch.object(integration, "async_unload_services", new=AsyncMock()),
                patch.object(self.hass.config_entries, "async_forward_entry_setups", new=AsyncMock()),
                patch.object(self.hass.config_entries, "async_unload_platforms", new=AsyncMock(return_value=True)),
            ):
                self.assertTrue(await integration.async_setup_entry(self.hass, entry))
                parent = self.hass.data[DOMAIN][entry.entry_id][DATA_COORDINATOR]
                self.assertEqual(set(parent.get_device_macs()), {first, second})
                self.assertEqual(parent.system_id, "entry_test")
                self.assertFalse(parent.aggregate_history_safe)
                self.assertIsNone(parent._sum_energy_counter("total_grid_input_energy"))
                entities = []
                await sensor_module.async_setup_entry(self.hass, entry, entities.extend)
                self.assertIn(registered_entity.unique_id, {item.unique_id for item in entities})
                self.assertIn("entry_test_system_total_grid_import", {item.unique_id for item in entities})
                self.assertTrue(await integration.async_unload_entry(self.hass, entry))
        finally:
            current_entry.reset(token)

    async def test_add_rejects_bad_identity_duplicate_endpoint_and_offline(self):
        entry = self.make_entry(device("AA:BB:CC:DD:EE:01", "one"))
        await async_migrate_entry(self.hass, entry)
        values = {"host": "one", "port": 30000, "scan_interval": 60}
        form = await self.start_add(entry)
        with self.assertRaises(vol.Invalid):
            form["data_schema"]({**values, "scan_interval": 14})
        with self.assertRaises(vol.Invalid):
            form["data_schema"]({**values, "scan_interval": 901})
        with patch(
            "custom_components.marstek_local_api.config_flow.validate_input",
            new=AsyncMock(return_value={"ble_mac": "bad", "wifi_mac": None}),
        ):
            result = await self.hass.config_entries.subentries.async_configure(form["flow_id"], values)
        self.assertEqual(result["errors"]["base"], "cannot_identify")
        with patch(
            "custom_components.marstek_local_api.config_flow.validate_input",
            new=AsyncMock(return_value={"ble_mac": "AA:BB:CC:DD:EE:02", "wifi_mac": None}),
        ):
            result = await self.hass.config_entries.subentries.async_configure(form["flow_id"], values)
        self.assertEqual(result["errors"]["base"], "device_already_configured")
        with patch(
            "custom_components.marstek_local_api.config_flow.validate_input",
            new=AsyncMock(side_effect=CannotConnect),
        ):
            result = await self.hass.config_entries.subentries.async_configure(form["flow_id"], values)
        self.assertEqual(result["errors"]["base"], "cannot_connect")
        self.assertEqual(len(entry.subentries), 1)

    async def test_add_preserves_or_rejects_retained_registry_identity(self):
        first = "AA:BB:CC:DD:EE:01"
        second = "AA:BB:CC:DD:EE:02"
        entry = self.make_entry({"devices": [device(first, "one"), device(second, "two")]})
        other = self.make_entry(device("AA:BB:CC:DD:EE:03", "three"), "other")
        await async_migrate_entry(self.hass, entry)
        await async_migrate_entry(self.hass, other)
        registered_device, registered_entity = self.register(entry, second, second + "_battery_soc")
        subentry = next(item for item in entry.subentries.values() if item.unique_id == second)
        self.hass.config_entries.async_remove_subentry(entry, subentry.subentry_id)
        values = {"host": "two", "port": 30000, "scan_interval": 60}
        form = await self.start_add(other)
        with patch(
            "custom_components.marstek_local_api.config_flow.validate_input",
            new=AsyncMock(return_value={"ble_mac": second, "wifi_mac": None}),
        ):
            result = await self.hass.config_entries.subentries.async_configure(form["flow_id"], values)
        self.assertEqual(result["errors"]["base"], "registry_owned_elsewhere")
        form = await self.start_add(entry)
        with patch(
            "custom_components.marstek_local_api.config_flow.validate_input",
            new=AsyncMock(return_value={"ble_mac": second.lower(), "wifi_mac": None}),
        ):
            result = await self.hass.config_entries.subentries.async_configure(form["flow_id"], values)
        self.assertEqual(result["errors"]["base"], "registry_identity_mismatch")
        with patch(
            "custom_components.marstek_local_api.config_flow.validate_input",
            new=AsyncMock(return_value={"ble_mac": second, "wifi_mac": None}),
        ):
            result = await self.hass.config_entries.subentries.async_configure(form["flow_id"], values)
        self.assertEqual(result["type"], "create_entry")
        self.assertEqual(self.devices.async_get(registered_device.id), registered_device)
        self.assertEqual(self.entities.async_get(registered_entity.entity_id), registered_entity)
        reused_device, reused_entity = self.register(entry, second, second + "_battery_soc")
        self.assertEqual(reused_device.id, registered_device.id)
        self.assertEqual(reused_entity.entity_id, registered_entity.entity_id)
        self.assertIsNone(reused_device.config_subentry_id)
        self.assertIsNone(reused_entity.config_subentry_id)

    async def test_simultaneous_additions_to_different_systems_do_not_duplicate(self):
        first = self.make_entry(device("AA:BB:CC:DD:EE:01", "one"))
        second = self.make_entry(device("AA:BB:CC:DD:EE:02", "two"), "other")
        await async_migrate_entry(self.hass, first)
        await async_migrate_entry(self.hass, second)
        first_flow, second_flow = await self.start_add(first), await self.start_add(second)
        arrived = 0
        both_arrived = asyncio.Event()
        release = asyncio.Event()

        async def validate(*args):
            nonlocal arrived
            arrived += 1
            if arrived == 2:
                both_arrived.set()
            await release.wait()
            return {"ble_mac": "AA:BB:CC:DD:EE:03", "wifi_mac": None}

        values = {"host": "three", "port": 30000, "scan_interval": 60}
        with patch("custom_components.marstek_local_api.config_flow.validate_input", validate):
            tasks = [
                asyncio.create_task(
                    self.hass.config_entries.subentries.async_configure(flow["flow_id"], values)
                )
                for flow in (first_flow, second_flow)
            ]
            await asyncio.wait_for(both_arrived.wait(), 2)
            release.set()
            results = await asyncio.gather(*tasks)
        self.assertEqual(sum(result["type"] == "create_entry" for result in results), 1)
        self.assertEqual(
            sum(result.get("errors", {}).get("base") == "device_already_configured" for result in results),
            1,
        )
        self.assertEqual(len(first.subentries) + len(second.subentries), 3)

    async def test_legacy_composite_service_targets_correct_domain_split(self):
        first = self.make_entry(device("A", "one"))
        await async_migrate_entry(self.hass, first)
        other = ConfigEntry(
            domain="other", title="Other", data={}, source="user",
            entry_id="other", version=1, minor_version=1, unique_id=None,
            options={}, discovery_keys=MappingProxyType({}), subentries_data=(),
        )
        self.hass.config_entries._entries[other.entry_id] = other
        marstek_device = self.devices.async_get_or_create(
            config_entry_id=first.entry_id, identifiers={(DOMAIN, "A")}
        )
        other_device = self.devices.async_get_or_create(
            config_entry_id=other.entry_id, identifiers={("other", "A")}
        )
        for item in (marstek_device, other_device):
            self.devices._devices[item.id] = attr.evolve(
                item, composite_device_id="legacy-id",
                composite_primary_config_entry=other.entry_id,
            )
        self.assertEqual(self.devices.async_get("legacy-id").config_entry_id, other.entry_id)
        api = type("FakeAPI", (), {})()
        api.set_es_mode = AsyncMock(return_value=True)
        child = coordinator_module.MarstekDataUpdateCoordinator(
            self.hass, api, "test", 1, "VenusC", config_entry=first, device_mac="A"
        )
        child.data = {}
        self.hass.data[DOMAIN] = {first.entry_id: {DATA_COORDINATOR: child}}
        await services_module.async_setup_services(self.hass)
        with (
            patch.object(services_module, "_refresh_after_write", new=AsyncMock()),
            patch.object(child, "async_request_refresh", new=AsyncMock()) as refresh,
        ):
            await self.hass.services.async_call(
                DOMAIN, "set_passive_mode",
                {"device_id": "legacy-id", "power": 50, "duration": 30},
                blocking=True,
            )
            api.set_es_mode.assert_awaited_once()
            await self.hass.services.async_call(
                DOMAIN, "request_data_sync", {"device_id": "legacy-id"}, blocking=True
            )
            refresh.assert_awaited_once()
        await services_module.async_unload_services(self.hass)

    async def test_ambiguous_composite_service_never_selects_a_battery(self):
        first = self.make_entry(device("A", "one"))
        second = self.make_entry(device("B", "two"), "other")
        for entry, mac in ((first, "A"), (second, "B")):
            registered = self.devices.async_get_or_create(
                config_entry_id=entry.entry_id, identifiers={(DOMAIN, mac)}
            )
            self.devices._devices[registered.id] = attr.evolve(
                registered, composite_device_id="legacy-id",
                composite_primary_config_entry=first.entry_id,
            )
        self.hass.data[DOMAIN] = {
            entry.entry_id: {DATA_COORDINATOR: object()} for entry in (first, second)
        }
        with self.assertRaisesRegex(HomeAssistantError, "multiple active Marstek"):
            services_module._resolve_device_context(self.hass, "legacy-id")

    async def test_retained_system_device_cannot_control_single_battery(self):
        entry = self.make_entry(device("A", "one"))
        system, _ = self.register(
            entry, "system_entry_test", "entry_test_system_total_grid_import"
        )
        child = coordinator_module.MarstekDataUpdateCoordinator(
            self.hass, object(), "test", 1, "VenusC", config_entry=entry, device_mac="A"
        )
        self.hass.data[DOMAIN] = {entry.entry_id: {DATA_COORDINATOR: child}}
        with self.assertRaisesRegex(HomeAssistantError, "aggregate system"):
            services_module._resolve_device_context(self.hass, system.id)

    async def test_full_ha_platform_recovers_existing_aggregate_entity(self):
        first = {**device("A", "online"), "scan_interval": 0.5}
        second = {**device("B", "offline"), "scan_interval": 0.1}
        entry = self.make_entry({"devices": [first, second]})
        _, aggregate = self.register(entry, "system_A_B", "A_B_system_total_power")
        _, energy = self.register(
            entry, "system_A_B", "A_B_system_total_grid_import"
        )
        loader.async_setup(self.hass)
        offline = True
        recovered = asyncio.Event()

        class FakeAPI:
            def __init__(self, hass, host, port, remote_port):
                self.host = host
                self.connected = False

            async def connect(self):
                if self.host == "offline" and offline:
                    raise OSError("offline")
                self.connected = True

            async def disconnect(self):
                self.connected = False

        async def poll(child):
            if not child.api.connected:
                try:
                    await child.api.connect()
                except OSError:
                    return {}
            child.category_last_updated["es"] = time.time()
            if child.api.host == "offline":
                recovered.set()
            return {"es": {"bat_power": 10, "total_grid_input_energy": 100}}

        with (
            patch.object(coordinator_module, "MarstekUDPClient", FakeAPI),
            patch.object(coordinator_module.random, "uniform", return_value=0),
            patch.object(coordinator_module.MarstekDataUpdateCoordinator, "_async_poll_device", poll),
        ):
            self.assertTrue(await self.hass.config_entries.async_setup(entry.entry_id))
            await self.hass.async_block_till_done()
            state = self.hass.states.get(aggregate.entity_id)
            self.assertIsNotNone(state)
            self.assertEqual(state.state, "unavailable")
            offline = False
            await asyncio.wait_for(recovered.wait(), 2)
            await self.hass.async_block_till_done()
            self.assertEqual(self.hass.states.get(aggregate.entity_id).state, "20")
            self.assertEqual(self.hass.states.get(energy.entity_id).state, "0.2")
            self.assertEqual(
                self.entities.async_get(aggregate.entity_id).unique_id,
                "A_B_system_total_power",
            )
            form = await self.start_add(entry)
            with patch(
                "custom_components.marstek_local_api.config_flow.validate_input",
                new=AsyncMock(return_value={
                    "ble_mac": "AA:BB:CC:DD:EE:03", "wifi_mac": None,
                    "device": "VenusC", "firmware": 1,
                }),
            ):
                result = await self.hass.config_entries.subentries.async_configure(
                    form["flow_id"], {"host": "three", "port": 30000, "scan_interval": 60}
                )
            self.assertEqual(result["type"], "create_entry")
            await self.hass.async_block_till_done()
            parent = self.hass.data[DOMAIN][entry.entry_id][DATA_COORDINATOR]
            self.assertEqual(parent.system_id, "A_B")
            self.assertFalse(parent.aggregate_history_safe)
            self.assertEqual(self.hass.states.get(energy.entity_id).state, "unavailable")
            self.assertEqual(self.entities.async_get(energy.entity_id).unique_id, "A_B_system_total_grid_import")
            self.assertTrue(await self.hass.config_entries.async_unload(entry.entry_id))

    async def test_full_ha_single_to_multi_preserves_entity_and_device_ids(self):
        from custom_components import marstek_local_api as integration

        mac = "AA:BB:CC:DD:EE:01"
        entry = self.make_entry(device(mac, "one"))
        registered_device, registered_entity = self.register(
            entry, mac, mac + "_battery_soc"
        )
        loader.async_setup(self.hass)

        class FakeAPI:
            def __init__(self, hass, host, port, remote_port):
                self.host = host

            async def connect(self):
                pass

            async def disconnect(self):
                pass

        async def poll(child):
            child.category_last_updated["battery"] = time.time()
            return {"battery": {"soc": 55}}

        with (
            patch.object(integration, "MarstekUDPClient", FakeAPI),
            patch.object(coordinator_module, "MarstekUDPClient", FakeAPI),
            patch.object(coordinator_module.random, "uniform", return_value=0),
            patch.object(coordinator_module.MarstekDataUpdateCoordinator, "_async_poll_device", poll),
        ):
            self.assertTrue(await self.hass.config_entries.async_setup(entry.entry_id))
            await self.hass.async_block_till_done()
            self.assertEqual(self.hass.states.get(registered_entity.entity_id).state, "55")
            self.assertFalse(any(
                identifier.startswith("system_")
                for registered in dr.async_entries_for_config_entry(self.devices, entry.entry_id)
                for domain, identifier in registered.identifiers
                if domain == DOMAIN
            ))
            form = await self.start_add(entry)
            with patch(
                "custom_components.marstek_local_api.config_flow.validate_input",
                new=AsyncMock(return_value={
                    "ble_mac": "AA:BB:CC:DD:EE:02", "wifi_mac": None,
                    "device": "VenusC", "firmware": 1,
                }),
            ):
                result = await self.hass.config_entries.subentries.async_configure(
                    form["flow_id"], {"host": "two", "port": 30000, "scan_interval": 60}
                )
            self.assertEqual(result["type"], "create_entry")
            await self.hass.async_block_till_done()
            current_entity = self.entities.async_get(registered_entity.entity_id)
            self.assertEqual(current_entity.device_id, registered_device.id)
            self.assertIsNone(current_entity.config_subentry_id)
            self.assertEqual(self.hass.states.get(registered_entity.entity_id).state, "55")
            self.assertEqual(self.devices.async_get(registered_device.id).config_entry_id, entry.entry_id)
            self.assertTrue(await self.hass.config_entries.async_unload(entry.entry_id))
