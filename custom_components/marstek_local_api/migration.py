"""Migrate legacy battery configuration without touching registry records."""
from __future__ import annotations

import logging
from types import MappingProxyType
from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er

from .const import BATTERY, CONF_PORT, DEFAULT_PORT, DOMAIN, MIGRATION_KEY

_LOGGER = logging.getLogger(__name__)
VERSION = 2


def battery_data(entry: ConfigEntry) -> list[dict[str, Any]]:
    """Return the authoritative battery configuration after migration."""
    return [
        dict(subentry.data)
        for subentry in entry.subentries.values()
        if subentry.subentry_type == BATTERY
    ]


def _macs(device: dict[str, Any]) -> set[str]:
    return {
        str(value).replace(":", "").replace("-", "").replace(".", "").casefold()
        for key in ("ble_mac", "wifi_mac")
        if (value := device.get(key))
    }


def _endpoint(device: dict[str, Any]) -> tuple[str, Any]:
    return (str(device.get(CONF_HOST) or "").casefold(), device.get(CONF_PORT, DEFAULT_PORT))


def _legacy_devices(entry: ConfigEntry) -> list[dict[str, Any]]:
    if "devices" in entry.data:
        devices = [dict(device) for device in entry.data["devices"]]
    else:
        devices = [dict(entry.data)]
    for device in devices:
        device.setdefault(CONF_PORT, DEFAULT_PORT)
    return devices


def _system_ids(hass: HomeAssistant, entry: ConfigEntry) -> set[str]:
    """Find every legacy system identity, including orphaned entity records."""
    from .sensor import AGGREGATE_SENSOR_TYPES

    identities = {
        identifier.removeprefix("system_")
        for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
        for domain, identifier in device.identifiers
        if domain == DOMAIN and identifier.startswith("system_")
    }
    suffixes = tuple("_" + description.key for description in AGGREGATE_SENSOR_TYPES)
    for entity in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id):
        if entity.platform != DOMAIN:
            continue
        for suffix in suffixes:
            if entity.unique_id.endswith(suffix):
                identities.add(entity.unique_id.removesuffix(suffix))
                break
    return identities


async def async_migrate(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Create subentries idempotently; keep legacy data and all registry records."""
    if entry.version > VERSION:
        return False
    if entry.data.get(MIGRATION_KEY):
        return entry.version == VERSION

    if any(
        device.config_subentry_id is not None
        for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    ) or any(
        entity.config_subentry_id is not None
        for entity in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    ):
        _LOGGER.error(
            "Cannot migrate %s: registry records already belong to a subentry",
            entry.entry_id,
        )
        return False

    devices = _legacy_devices(entry)
    if not devices:
        _LOGGER.error("Cannot migrate %s: no batteries configured", entry.entry_id)
        return False

    for index, device in enumerate(devices):
        mac = device.get("ble_mac") or device.get("wifi_mac")
        if (
            not isinstance(mac, str)
            or not mac
            or not device.get(CONF_HOST)
            or not isinstance(device[CONF_PORT], int)
            or not 1 <= device[CONF_PORT] <= 65535
        ):
            _LOGGER.error("Cannot migrate %s: invalid battery identity or endpoint", entry.entry_id)
            return False
        if any(
            _macs(device) & _macs(other) or _endpoint(device) == _endpoint(other)
            for other in devices[:index]
        ):
            _LOGGER.error("Cannot migrate %s: duplicate batteries", entry.entry_id)
            return False

    for other in hass.config_entries.async_entries(DOMAIN):
        if other.entry_id == entry.entry_id:
            continue
        other_devices = (
            battery_data(other) if other.data.get(MIGRATION_KEY) else _legacy_devices(other)
        )
        if any(
            _macs(device) & _macs(candidate)
            or (_endpoint(candidate)[0] and _endpoint(device) == _endpoint(candidate))
            for device in devices
            for candidate in other_devices
        ):
            _LOGGER.error("Cannot migrate %s: battery belongs to another entry", entry.entry_id)
            return False

    members = sorted(device.get("ble_mac") or device["wifi_mac"] for device in devices)
    system_id = None
    history_safe = True
    identities = _system_ids(hass, entry)
    if len(identities) > 1:
        _LOGGER.error("Cannot migrate %s: multiple historical system identities", entry.entry_id)
        return False
    if "devices" in entry.data:
        system_id = next(iter(identities), "_".join(members))
        history_safe = system_id == "_".join(members)
    elif identities:
        # A legacy single-device entry did not create system sensors. Their
        # presence is anomalous, so retain the ID without guessing its history.
        system_id = next(iter(identities))
        history_safe = False
    if not history_safe:
        _LOGGER.warning(
            "Historical system identity for %s has ambiguous membership; "
            "aggregate energy counters will remain unavailable", entry.entry_id,
        )

    existing = {}
    for subentry in entry.subentries.values():
        if subentry.subentry_type != BATTERY or subentry.unique_id in existing:
            _LOGGER.error("Cannot migrate %s: unexpected existing subentry", entry.entry_id)
            return False
        existing[subentry.unique_id] = subentry
    for device in devices:
        mac = device.get("ble_mac") or device["wifi_mac"]
        if mac in existing and dict(existing[mac].data) != device:
            _LOGGER.error("Cannot migrate %s: existing subentry differs", entry.entry_id)
            return False
    if set(existing) - set(members):
        _LOGGER.error("Cannot migrate %s: unexpected battery subentry", entry.entry_id)
        return False

    for device in devices:
        mac = device.get("ble_mac") or device["wifi_mac"]
        if mac not in existing:
            hass.config_entries.async_add_subentry(
                entry,
                ConfigSubentry(
                    data=MappingProxyType(device),
                    subentry_type=BATTERY,
                    title=f"{device.get('device') or 'Marstek'} ({mac})",
                    unique_id=mac,
                ),
            )
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            MIGRATION_KEY: {
                "system_id": system_id,
                "members": members,
                "history_safe": history_safe,
            },
        },
        version=VERSION,
    )
    return True
