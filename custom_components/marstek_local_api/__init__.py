"""The Marstek Local API integration."""
from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, Platform
from homeassistant.core import HomeAssistant

from .api import MarstekUDPClient
from .const import (
    CONF_PORT,
    DATA_COORDINATOR,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)
from .coordinator import MarstekDataUpdateCoordinator, MarstekMultiDeviceCoordinator
from .migration import MIGRATION_KEY, async_migrate, battery_data
from .services import async_setup_services, async_unload_services

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.BINARY_SENSOR, Platform.BUTTON]


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate configuration without contacting batteries or changing registries."""
    return await async_migrate(hass, entry)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Marstek Local API from a config entry."""
    hass.data.setdefault(DOMAIN, {})

    # Newly created version-2 entries still arrive in the legacy flow format.
    if not entry.data.get(MIGRATION_KEY) and not await async_migrate(hass, entry):
        return False
    devices = battery_data(entry)
    migration = entry.data[MIGRATION_KEY]

    # Get scan interval from options (Design Doc §297-302)
    scan_interval = entry.options.get("scan_interval", DEFAULT_SCAN_INTERVAL)

    # Check if this is a multi-device or single-device entry
    if "devices" in entry.data or len(devices) != 1:
        # Multi-device mode
        _LOGGER.info("Setting up multi-device entry with %d devices", len(devices))

        # Create multi-device coordinator
        coordinator = MarstekMultiDeviceCoordinator(
            hass,
            devices=devices,
            scan_interval=scan_interval,
            config_entry=entry,
            system_id=migration["system_id"] or f"entry_{entry.entry_id}",
            aggregate_history_safe=(
                migration["history_safe"]
                and sorted(d.get("ble_mac") or d.get("wifi_mac") for d in devices)
                == migration["members"]
            ),
        )

        try:
            await coordinator.async_setup()
            await coordinator.async_config_entry_first_refresh()
        except BaseException:
            await coordinator.async_close()
            raise

    else:
        # Single device mode (legacy/backwards compatibility)
        _LOGGER.info("Setting up single-device entry")

        # Create API client
        # Bind to same port as device (required by Marstek protocol)
        # Use reuse_port to allow multiple instances
        device = devices[0]
        api = MarstekUDPClient(
            hass,
            host=device[CONF_HOST],
            port=device[CONF_PORT],
            remote_port=device[CONF_PORT],
        )

        # Connect to device
        try:
            await api.connect()
        except Exception as err:
            _LOGGER.error("Failed to connect to Marstek device: %s", err)
            return False

        # Create coordinator
        coordinator = MarstekDataUpdateCoordinator(
            hass,
            api,
            device_name=device.get("device", "Marstek Device"),
            firmware_version=device.get("firmware", 0),
            device_model=device.get("device", ""),
            scan_interval=device.get("scan_interval", scan_interval),
            config_entry=entry,
            device_mac=device.get("ble_mac") or device.get("wifi_mac"),
        )
        coordinator.device_data = device

        # Fetch initial data
        await coordinator.async_config_entry_first_refresh()

    # Store coordinator
    hass.data[DOMAIN][entry.entry_id] = {
        DATA_COORDINATOR: coordinator,
    }

    if len(hass.data[DOMAIN]) == 1:
        await async_setup_services(hass)

    # Register options update listener
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))

    # Forward entry setup to platforms
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the config entry when options change."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    # Unload platforms
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    if unload_ok:
        # Disconnect API(s)
        coordinator = hass.data[DOMAIN][entry.entry_id][DATA_COORDINATOR]

        if isinstance(coordinator, MarstekMultiDeviceCoordinator):
            await coordinator.async_close()
        else:
            # Single device coordinator
            await coordinator.api.disconnect()

        # Remove entry from domain data
        hass.data[DOMAIN].pop(entry.entry_id)

        if not hass.data[DOMAIN]:
            await async_unload_services(hass)

    return unload_ok
