"""Config flow for Marstek Local API integration."""
from __future__ import annotations

import asyncio
from copy import deepcopy
import logging
import re
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.components import dhcp
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import AbortFlow, FlowResult
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr, entity_registry as er

from .api import MarstekAPIError, MarstekUDPClient
from .const import CONF_PORT, DATA_COORDINATOR, DEFAULT_PORT, DEFAULT_SCAN_INTERVAL, DOMAIN
from .migration import MIGRATION_KEY, VERSION as CONFIG_VERSION

_LOGGER = logging.getLogger(__name__)

STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Optional(CONF_HOST): str,
        vol.Optional(CONF_PORT, default=DEFAULT_PORT): int,
    }
)


def _device_macs(device: dict[str, Any]) -> set[str]:
    """Return comparable BLE and Wi-Fi identifiers without changing stored IDs."""
    return {
        str(mac).replace(":", "").replace("-", "").replace(".", "").casefold()
        for key in ("ble_mac", "wifi_mac")
        if (mac := device.get(key))
    }


def _valid_reported_mac(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    mac = value.replace(":", "").replace("-", "").replace(".", "").casefold()
    return bool(re.fullmatch(r"[0-9a-f]{12}", mac)) and mac not in {
        "000000000000", "ffffffffffff"
    }


def _device_conflicts(
    hass: HomeAssistant,
    candidate: dict[str, Any],
    *,
    exclude_entry_id: str | None = None,
    exclude_subentry_id: str | None = None,
) -> bool:
    """Check all configured systems, not just a combined config-entry ID."""
    macs = _device_macs(candidate)
    endpoint = (
        str(candidate.get(CONF_HOST) or "").casefold(),
        candidate.get(CONF_PORT, DEFAULT_PORT),
    )
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.data.get(MIGRATION_KEY):
            devices = [
                subentry.data
                for subentry in entry.subentries.values()
                if not (
                    entry.entry_id == exclude_entry_id
                    and subentry.subentry_id == exclude_subentry_id
                )
            ]
        else:
            devices = list(entry.data.get("devices", []))
            if CONF_HOST in entry.data:
                devices.append(entry.data)
            devices.extend(subentry.data for subentry in entry.subentries.values())
        for device in devices:
            other_endpoint = (
                str(device.get(CONF_HOST) or "").casefold(),
                device.get(CONF_PORT, DEFAULT_PORT),
            )
            if macs & _device_macs(device) or (
                endpoint[0] and endpoint == other_endpoint
            ):
                return True
    return False


def _historical_registry_conflict(
    hass: HomeAssistant, entry: ConfigEntry, device: dict[str, Any]
) -> str | None:
    """Avoid splitting or silently changing the identity of a retained device."""
    from .binary_sensor import BINARY_SENSOR_TYPES
    from .sensor import PV_SENSOR_TYPES, SENSOR_TYPES

    identities = _device_macs(device)
    preferred = device.get("ble_mac") or device.get("wifi_mac")
    suffixes = tuple(
        "_" + description.key
        for description in (*SENSOR_TYPES, *PV_SENSOR_TYPES, *BINARY_SENSOR_TYPES)
    ) + ("_auto_mode_button", "_ai_mode_button", "_manual_mode_button")
    devices = dr.async_get(hass)
    entities = er.async_get(hass)
    for registered in devices.devices:
        for domain, identifier in registered.identifiers:
            if domain != DOMAIN or identifier.startswith("system_"):
                continue
            if not identities & _device_macs({"ble_mac": identifier}):
                continue
            if registered.config_entry_id != entry.entry_id:
                return "registry_owned_elsewhere"
            if identifier != preferred:
                return "registry_identity_mismatch"
    for existing_entry in hass.config_entries.async_entries(DOMAIN):
        stored_ids = set()
        for entity in er.async_entries_for_config_entry(entities, existing_entry.entry_id):
            if entity.platform != DOMAIN:
                continue
            for suffix in suffixes:
                if entity.unique_id.endswith(suffix):
                    stored_ids.add(entity.unique_id.removesuffix(suffix))
                    break
        for stored_id in stored_ids:
            if not identities & _device_macs({"ble_mac": stored_id}):
                continue
            if existing_entry.entry_id != entry.entry_id:
                return "registry_owned_elsewhere"
            if stored_id != preferred:
                return "registry_identity_mismatch"
    return None


async def validate_input(hass: HomeAssistant, data: dict[str, Any], use_ephemeral_port: bool = False) -> dict[str, Any]:
    """Validate the user input allows us to connect.

    Data has the keys from STEP_USER_DATA_SCHEMA with values provided by the user.
    use_ephemeral_port: Deprecated parameter, kept for compatibility
    """
    # Always bind to device port (reuse_port allows multiple instances)
    target_port = data.get(CONF_PORT, DEFAULT_PORT)
    api = MarstekUDPClient(hass, data.get(CONF_HOST), target_port, remote_port=target_port)

    try:
        await api.connect()

        # Try to get device info
        device_info = await api.get_device_info()

        if not device_info:
            raise CannotConnect("Failed to get device information")

        # Return info that you want to store in the config entry.
        return {
            "title": f"{device_info.get('device', 'Marstek Device')} ({device_info.get('ble_mac', device_info.get('wifi_mac', 'Unknown'))})",
            "device": device_info.get("device"),
            "firmware": device_info.get("ver"),
            "wifi_mac": device_info.get("wifi_mac"),
            "ble_mac": device_info.get("ble_mac"),
        }

    except MarstekAPIError as err:
        _LOGGER.error("Error connecting to Marstek device: %s", err)
        raise CannotConnect from err
    finally:
        await api.disconnect()

class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Marstek Local API."""

    VERSION = CONFIG_VERSION

    @classmethod
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[config_entries.ConfigSubentryFlow]]:
        """Expose battery configuration without associating registry records."""
        return {"battery": BatterySubentryFlow}

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._discovered_devices: list[dict] = []

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle the initial step."""
        # Start discovery
        return await self.async_step_discovery()

    async def async_step_discovery(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle discovery of devices."""
        errors = {}

        if user_input is None:
            # Perform discovery
            # Temporarily disconnect existing integration clients to avoid port conflicts
            paused_clients = []
            for entry in self._async_current_entries():
                if DOMAIN in self.hass.data and entry.entry_id in self.hass.data[DOMAIN]:
                    coordinator = self.hass.data[DOMAIN][entry.entry_id].get(DATA_COORDINATOR)
                    if coordinator:
                        # Handle both single-device and multi-device coordinators
                        if hasattr(coordinator, 'device_coordinators'):
                            # Multi-device coordinator
                            _LOGGER.debug("Pausing multi-device coordinator %s during discovery", entry.title)
                            for device_coordinator in coordinator.device_coordinators.values():
                                if device_coordinator.api:
                                    await device_coordinator.api.disconnect()
                                    paused_clients.append(device_coordinator.api)
                        elif hasattr(coordinator, 'api') and coordinator.api:
                            # Single-device coordinator
                            _LOGGER.debug("Pausing API client for %s during discovery", entry.title)
                            await coordinator.api.disconnect()
                            paused_clients.append(coordinator.api)

            # Wait a bit for disconnections to complete and sockets to close
            import asyncio
            await asyncio.sleep(1)

            # Bind to same port as device (required by Marstek protocol)
            api = MarstekUDPClient(self.hass, port=DEFAULT_PORT, remote_port=DEFAULT_PORT)
            try:
                await api.connect()
                self._discovered_devices = await api.discover_devices()
                await api.disconnect()

                _LOGGER.info("Discovered %d device(s): %s", len(self._discovered_devices), self._discovered_devices)
            except Exception as err:
                _LOGGER.error("Discovery failed: %s", err, exc_info=True)
                try:
                    await api.disconnect()
                except Exception:
                    pass  # Ignore disconnect errors
                return await self.async_step_manual()
            finally:
                # Wait a bit before resuming to ensure discovery socket is fully closed
                await asyncio.sleep(1)

                # Resume paused clients
                for client in paused_clients:
                    try:
                        _LOGGER.debug("Resuming paused API client for host %s", client.host)
                        await client.connect()
                    except Exception as err:
                        _LOGGER.warning("Failed to resume client for host %s: %s", client.host, err)

            if not self._discovered_devices:
                # No devices found, offer manual entry
                return await self.async_step_manual()

            # Build list of discovered devices
            devices_list = {}

            # Add "All devices" option if multiple devices found
            if len(self._discovered_devices) > 1:
                devices_list["__all__"] = f"All devices ({len(self._discovered_devices)} batteries)"

            for device in self._discovered_devices:
                mac = device["mac"]
                # Show all devices, the abort happens when user selects one already configured
                devices_list[mac] = f"{device['name']} ({device['ip']})"
                _LOGGER.debug("Adding device to list: %s (%s) MAC: %s", device['name'], device['ip'], mac)

            _LOGGER.info("Built device list with %d device(s)", len(devices_list))

            # Add manual entry option
            devices_list["manual"] = "Manual IP entry"

            return self.async_show_form(
                step_id="discovery",
                data_schema=vol.Schema(
                    {
                        vol.Required("device"): vol.In(devices_list),
                    }
                ),
                errors=errors,
            )

        # User selected a device
        selected = user_input["device"]

        if selected == "manual":
            return await self.async_step_manual()

        # Check if user selected "All devices"
        if selected == "__all__":
            candidates = [
                {**d, CONF_HOST: d["ip"], CONF_PORT: DEFAULT_PORT}
                for d in self._discovered_devices
            ]
            if any(not _device_macs(device) for device in candidates):
                return self.async_abort(reason="cannot_identify")
            for index, device in enumerate(candidates):
                if _device_conflicts(self.hass, device) or any(
                    _device_macs(device) & _device_macs(other)
                    or (device[CONF_HOST], device[CONF_PORT])
                    == (other[CONF_HOST], other[CONF_PORT])
                    for other in candidates[:index]
                ):
                    return self.async_abort(reason="already_configured")
            # Create multi-device entry using combined BLE MACs for uniqueness
            all_ble_macs = sorted(
                {
                    d["ble_mac"]
                    for d in self._discovered_devices
                    if d.get("ble_mac")
                }
            )
            unique_id = "_".join(all_ble_macs)

            if not unique_id:
                _LOGGER.debug("No BLE MACs found during multi-device selection; skipping duplicate guard")
            else:
                await self.async_set_unique_id(unique_id)
                self._abort_if_unique_id_configured()

            if any(_device_conflicts(self.hass, device) for device in candidates):
                return self.async_abort(reason="already_configured")
            return self.async_create_entry(
                title=f"Marstek System ({len(self._discovered_devices)} batteries)",
                data={
                    "devices": [
                        {
                            CONF_HOST: d["ip"],
                            CONF_PORT: DEFAULT_PORT,
                            "wifi_mac": d.get("wifi_mac"),
                            "ble_mac": d.get("ble_mac"),
                            "device": d["name"],
                            "firmware": d["firmware"],
                        }
                        for d in self._discovered_devices
                    ],
                },
            )

        # Find selected device (single device mode)
        device = next(
            (d for d in self._discovered_devices if d["mac"] == selected), None
        )

        if not device:
            errors["base"] = "device_not_found"
            return self.async_show_form(step_id="discovery", errors=errors)

        if not _device_macs(device):
            return self.async_abort(reason="cannot_identify")
        if _device_conflicts(
            self.hass, {**device, CONF_HOST: device["ip"], CONF_PORT: DEFAULT_PORT}
        ):
            return self.async_abort(reason="already_configured")

        # Check if already configured
        unique_id = device.get("ble_mac")
        if not unique_id:
            _LOGGER.debug("Device %s missing BLE MAC; continuing without duplicate guard", device.get("ip"))
        else:
            await self.async_set_unique_id(unique_id)
            self._abort_if_unique_id_configured()

        if _device_conflicts(
            self.hass, {**device, CONF_HOST: device["ip"], CONF_PORT: DEFAULT_PORT}
        ):
            return self.async_abort(reason="already_configured")
        # Create entry for single device
        return self.async_create_entry(
            title=f"{device['name']} ({device['ip']})",
            data={
                CONF_HOST: device["ip"],
                CONF_PORT: DEFAULT_PORT,
                "wifi_mac": device.get("wifi_mac"),
                "ble_mac": device.get("ble_mac"),
                "device": device["name"],
                "firmware": device["firmware"],
            },
        )

    async def async_step_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle manual IP entry."""
        errors = {}

        if user_input is not None:
            try:
                info = await validate_input(self.hass, user_input)
                if not _device_macs(info):
                    return self.async_abort(reason="cannot_identify")
                if _device_conflicts(self.hass, {**info, **user_input}):
                    return self.async_abort(reason="already_configured")

                # Check if already configured
                unique_id = info.get("ble_mac")
                if not unique_id:
                    _LOGGER.debug("Manual setup for host %s missing BLE MAC; skipping duplicate guard", user_input.get(CONF_HOST))
                else:
                    await self.async_set_unique_id(unique_id)
                    self._abort_if_unique_id_configured()

                if _device_conflicts(self.hass, {**info, **user_input}):
                    return self.async_abort(reason="already_configured")
                return self.async_create_entry(
                    title=info["title"],
                    data={
                        CONF_HOST: user_input[CONF_HOST],
                        CONF_PORT: user_input[CONF_PORT],
                        "wifi_mac": info["wifi_mac"],
                        "ble_mac": info["ble_mac"],
                        "device": info["device"],
                        "firmware": info["firmware"],
                    },
                )

            except CannotConnect:
                errors["base"] = "cannot_connect"
            except AbortFlow:
                raise
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Unexpected exception")
                errors["base"] = "unknown"

        return self.async_show_form(
            step_id="manual",
            data_schema=STEP_USER_DATA_SCHEMA,
            errors=errors,
        )

    async def async_step_dhcp(
        self, discovery_info: dhcp.DhcpServiceInfo
    ) -> FlowResult:
        """Handle DHCP discovery."""
        # Extract info from DHCP discovery
        host = discovery_info.ip
        mac = discovery_info.macaddress

        # Validate the device using ephemeral port to avoid conflicts
        try:
            subentries = [
                (entry, subentry)
                for entry in self._async_current_entries()
                if entry.data.get(MIGRATION_KEY)
                for subentry in entry.subentries.values()
                if subentry.subentry_type == "battery"
            ]
            advertised = [
                (entry, subentry)
                for entry, subentry in subentries
                if _device_macs({"wifi_mac": mac}) & _device_macs(subentry.data)
            ]
            if len(advertised) > 1:
                return self.async_abort(reason="already_configured")
            port = advertised[0][1].data.get(CONF_PORT, DEFAULT_PORT) if advertised else DEFAULT_PORT
            info = await validate_input(
                self.hass,
                {CONF_HOST: host, CONF_PORT: port},
                use_ephemeral_port=True
            )

            if not _device_macs(info):
                return self.async_abort(reason="cannot_identify")
            matches = [
                (entry, subentry)
                for entry, subentry in subentries
                if _device_macs(info) & _device_macs(subentry.data)
            ]
            if len(matches) > 1 or (advertised and matches != advertised):
                return self.async_abort(reason="already_configured")
            if matches:
                entry, subentry = matches[0]
                identity_key = "ble_mac" if subentry.data.get("ble_mac") else "wifi_mac"
                if not (
                    _device_macs({identity_key: subentry.data.get(identity_key)})
                    & _device_macs({identity_key: info.get(identity_key)})
                ):
                    return self.async_abort(reason="cannot_identify")
                updated = {**subentry.data, CONF_HOST: host}
                if _device_conflicts(
                    self.hass, updated, exclude_entry_id=entry.entry_id,
                    exclude_subentry_id=subentry.subentry_id,
                ):
                    _LOGGER.warning("Ignoring DHCP address %s: endpoint already configured", host)
                    return self.async_abort(reason="already_configured")
                self.hass.config_entries.async_update_subentry(
                    entry, subentry, data=updated
                )
                return self.async_abort(reason="already_configured")
            if _device_conflicts(
                self.hass, {**info, CONF_HOST: host, CONF_PORT: port}
            ):
                return self.async_abort(reason="already_configured")

            # Check if already configured
            unique_id = info.get("ble_mac")
            if not unique_id:
                _LOGGER.debug("DHCP discovery for host %s missing BLE MAC; skipping duplicate guard", host)
            else:
                await self.async_set_unique_id(unique_id)
                self._abort_if_unique_id_configured(updates={CONF_HOST: host})

            # Store discovery info for confirmation
            self.context["title_placeholders"] = {"name": info["title"]}
            self.context["device_info"] = {
                CONF_HOST: host,
                CONF_PORT: DEFAULT_PORT,
                "wifi_mac": info["wifi_mac"],
                "ble_mac": info["ble_mac"],
                "device": info["device"],
                "firmware": info["firmware"],
            }

            return await self.async_step_discovery_confirm()

        except CannotConnect:
            return self.async_abort(reason="cannot_connect")
        except AbortFlow:
            raise
        except Exception:  # pylint: disable=broad-except
            _LOGGER.exception("Unexpected exception during DHCP discovery")
            return self.async_abort(reason="unknown")

    async def async_step_discovery_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Confirm discovery."""
        if user_input is not None:
            device_info = self.context["device_info"]
            if _device_conflicts(self.hass, device_info):
                return self.async_abort(reason="already_configured")
            return self.async_create_entry(
                title=self.context["title_placeholders"]["name"],
                data=device_info,
            )

        return self.async_show_form(
            step_id="discovery_confirm",
            description_placeholders=self.context.get("title_placeholders"),
        )

    @staticmethod
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Get the options flow for this handler."""
        return OptionsFlow(config_entry)


class BatterySubentryFlow(config_entries.ConfigSubentryFlow):
    """Add and reconfigure batteries."""

    def __init__(self) -> None:
        self._original_data: dict[str, Any] | None = None

    async def async_step_user(self, user_input: dict[str, Any] | None = None):
        """Validate a battery before adding it to the system."""
        entry = self._get_entry()
        if not entry.data.get(MIGRATION_KEY):
            return self.async_abort(reason="entry_not_ready")
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                info = await validate_input(self.hass, user_input)
            except CannotConnect:
                errors["base"] = "cannot_connect"
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Failed to validate added battery")
                errors["base"] = "cannot_connect"
            else:
                if self.hass.config_entries.async_get_entry(entry.entry_id) is not entry:
                    return self.async_abort(reason="configuration_changed")
                mac = info.get("ble_mac") or info.get("wifi_mac")
                if not _valid_reported_mac(mac) or any(
                    info.get(key) and not _valid_reported_mac(info[key])
                    for key in ("ble_mac", "wifi_mac")
                ):
                    errors["base"] = "cannot_identify"
                else:
                    device = {
                        **user_input,
                        "ble_mac": info.get("ble_mac"),
                        "wifi_mac": info.get("wifi_mac"),
                        "device": info.get("device") or "Marstek Device",
                        "firmware": info.get("firmware") or 0,
                    }
                    if _device_conflicts(self.hass, device):
                        errors["base"] = "device_already_configured"
                    elif conflict := _historical_registry_conflict(self.hass, entry, device):
                        errors["base"] = conflict
                    else:
                        return self.async_create_entry(
                            title=f"{device['device']} ({mac})",
                            data=device,
                            unique_id=mac,
                        )

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST): vol.All(cv.string, str.strip, vol.Length(min=1)),
                    vol.Required(CONF_PORT, default=DEFAULT_PORT):
                        vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
                    vol.Required(
                        "scan_interval",
                        default=entry.options.get("scan_interval", DEFAULT_SCAN_INTERVAL),
                    ): vol.All(vol.Coerce(int), vol.Range(min=15, max=900)),
                }
            ),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ):
        """Validate endpoint and identity before updating the battery."""
        entry = self._get_entry()
        subentry = entry.subentries.get(self._reconfigure_subentry_id)
        if subentry is None:
            return self.async_abort(reason="configuration_changed")
        if self._original_data is None:
            self._original_data = deepcopy(dict(subentry.data))
        original = self._original_data
        errors: dict[str, str] = {}
        if user_input is not None:
            if dict(subentry.data) != original:
                return self.async_abort(reason="configuration_changed")
            try:
                info = await validate_input(self.hass, user_input)
            except CannotConnect:
                errors["base"] = "cannot_connect"
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Failed to validate reconfigured battery")
                errors["base"] = "cannot_connect"
            else:
                current = entry.subentries.get(subentry.subentry_id)
                if current is None or dict(current.data) != original:
                    return self.async_abort(reason="configuration_changed")
                identity_key = "ble_mac" if original.get("ble_mac") else "wifi_mac"
                if not (
                    _device_macs({identity_key: original.get(identity_key)})
                    & _device_macs({identity_key: info.get(identity_key)})
                ):
                    errors["base"] = "identity_mismatch"
                elif _device_conflicts(
                    self.hass,
                    {**original, **user_input},
                    exclude_entry_id=entry.entry_id,
                    exclude_subentry_id=subentry.subentry_id,
                ):
                    errors["base"] = "device_already_configured"
                else:
                    return self.async_update_and_abort(
                        entry,
                        current,
                        data={**original, **user_input},
                    )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST, default=original[CONF_HOST]):
                        vol.All(cv.string, str.strip, vol.Length(min=1)),
                    vol.Required(CONF_PORT, default=original.get(CONF_PORT, DEFAULT_PORT)):
                        vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
                    vol.Required(
                        "scan_interval",
                        default=original.get(
                            "scan_interval",
                            entry.options.get("scan_interval", DEFAULT_SCAN_INTERVAL),
                        ),
                    ): vol.All(vol.Coerce(int), vol.Range(min=15, max=900)),
                }
            ),
            errors=errors,
        )


class OptionsFlow(config_entries.OptionsFlow):
    """Handle options flow for Marstek Local API."""

    def __init__(self, config_entry: ConfigEntry) -> None:
        """Initialise the options flow."""
        self._data_snapshot = deepcopy(dict(config_entry.data))
        self._options_snapshot = deepcopy(dict(config_entry.options))
        self._subentry_snapshot = self._snapshot_subentries(config_entry)
        self._devices: list[dict[str, Any]] = deepcopy(config_entry.data.get("devices", []))
        self._discovered_devices: list[dict[str, Any]] = []

    @staticmethod
    def _snapshot_subentries(entry: ConfigEntry) -> dict[str, tuple]:
        return {
            subentry_id: (
                deepcopy(dict(subentry.data)),
                subentry.title,
                subentry.unique_id,
            )
            for subentry_id, subentry in entry.subentries.items()
        }

    def _configuration_changed(self) -> bool:
        """Avoid overwriting another flow's changes with an old snapshot."""
        return (
            self.config_entry.data != self._data_snapshot
            or self.config_entry.options != self._options_snapshot
            or self._snapshot_subentries(self.config_entry) != self._subentry_snapshot
        )

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Entry-point for options flow; present available actions."""
        actions: dict[str, str] = {
            "scan_interval": "Adjust update interval",
        }

        if self._devices and not self.config_entry.data.get(MIGRATION_KEY):
            actions.update(
                {
                    "rename_device": "Rename a device",
                    "remove_device": "Remove a device",
                    "add_device": "Add a device",
                }
            )

        if user_input is not None:
            action = user_input["action"]
            if action == "scan_interval":
                return await self.async_step_scan_interval()
            if action == "rename_device":
                return await self.async_step_rename_device()
            if action == "remove_device":
                return await self.async_step_remove_device()
            if action == "add_device":
                return await self.async_step_add_device()

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required("action"): vol.In(actions),
                }
            ),
        )

    async def async_step_scan_interval(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Adjust polling interval."""
        if user_input is not None:
            if self._configuration_changed():
                return self.async_abort(reason="configuration_changed")
            return self.async_create_entry(
                title="", data={**self.config_entry.options, **user_input}
            )

        return self.async_show_form(
            step_id="scan_interval",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        "scan_interval",
                        default=self.config_entry.options.get(
                            "scan_interval", DEFAULT_SCAN_INTERVAL
                        ),
                    ): vol.All(vol.Coerce(int), vol.Range(min=15, max=900)),
                }
            ),
        )

    async def async_step_rename_device(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Rename an existing device in a multi-device configuration."""
        if self.config_entry.data.get(MIGRATION_KEY):
            return self.async_abort(reason="membership_locked")
        if not self._devices:
            return self.async_abort(reason="unknown")

        errors: dict[str, str] = {}

        device_options = {
            idx: f"{device.get('device', f'Device {idx + 1}')} ({device.get('host')}:{device.get('port')})"
            for idx, device in enumerate(self._devices)
        }

        if user_input is not None:
            if self._configuration_changed():
                return self.async_abort(reason="configuration_changed")
            device_index = user_input["device"]
            new_name: str = user_input["name"].strip()

            if not new_name:
                errors["name"] = "invalid_name"
            elif device_index >= len(self._devices):
                errors["base"] = "device_not_found"
            else:
                current_device = self._devices[device_index]
                if current_device.get("device") == new_name:
                    return self.async_create_entry(title="", data=dict(self.config_entry.options))

                updated_devices = list(self._devices)
                updated_device = dict(updated_devices[device_index])
                updated_device["device"] = new_name
                updated_devices[device_index] = updated_device

                new_data = {**self.config_entry.data, "devices": updated_devices}
                self.hass.config_entries.async_update_entry(
                    self.config_entry,
                    data=new_data,
                )
                self._devices = updated_devices
                return self.async_create_entry(title="", data=dict(self.config_entry.options))

        default_index = 0
        default_name = (
            self._devices[default_index].get("device", f"Device {default_index + 1}")
            if self._devices
            else ""
        )

        return self.async_show_form(
            step_id="rename_device",
            data_schema=vol.Schema(
                {
                    vol.Required("device", default=default_index): vol.In(device_options),
                    vol.Required("name", default=default_name): cv.string,
                }
            ),
            errors=errors,
        )

    async def async_step_remove_device(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Remove a device from a multi-device configuration."""
        if self.config_entry.data.get(MIGRATION_KEY):
            return self.async_abort(reason="membership_locked")
        if not self._devices:
            return self.async_abort(reason="unknown")

        errors: dict[str, str] = {}

        if len(self._devices) <= 1:
            errors["base"] = "cannot_remove_last_device"

        device_options = {
            idx: f"{device.get('device', f'Device {idx + 1}')} ({device.get('host')}:{device.get('port')})"
            for idx, device in enumerate(self._devices)
        }

        if user_input is not None:
            if self._configuration_changed():
                return self.async_abort(reason="configuration_changed")
            if errors:
                return self.async_show_form(
                    step_id="remove_device",
                    data_schema=vol.Schema(
                        {
                            vol.Required("device"): vol.In(device_options),
                        }
                    ),
                    errors=errors,
                )

            device_index = user_input["device"]
            if device_index >= len(self._devices):
                errors["base"] = "device_not_found"
            else:
                updated_devices = [
                    device
                    for idx, device in enumerate(self._devices)
                    if idx != device_index
                ]
                if not updated_devices:
                    errors["base"] = "cannot_remove_last_device"
                else:
                    new_data = {**self.config_entry.data, "devices": updated_devices}
                    self.hass.config_entries.async_update_entry(
                        self.config_entry,
                        data=new_data,
                    )
                    self._devices = updated_devices
                    return self.async_create_entry(title="", data=dict(self.config_entry.options))

        return self.async_show_form(
            step_id="remove_device",
            data_schema=vol.Schema(
                {
                    vol.Required("device"): vol.In(device_options),
                }
            ),
            errors=errors,
        )

    async def async_step_add_device(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Discover and add a new device to the configuration."""
        if self.config_entry.data.get(MIGRATION_KEY):
            return self.async_abort(reason="membership_locked")
        if not self._devices:
            return self.async_abort(reason="unknown")

        errors: dict[str, str] = {}

        if user_input is None:
            await self._async_discover_devices()

        existing_macs = {
            device.get("ble_mac") or device.get("wifi_mac")
            for device in self._devices
            if device.get("ble_mac") or device.get("wifi_mac")
        }
        discovered_options: dict[str, str] = {}

        for device in self._discovered_devices:
            mac = device.get("ble_mac") or device.get("wifi_mac") or device.get("mac")
            if mac and mac in existing_macs:
                continue
            discovered_options[device["mac"]] = f"{device['name']} ({device['ip']})"

        discovered_options["manual"] = "Manual IP entry"

        if user_input is not None:
            if self._configuration_changed():
                return self.async_abort(reason="configuration_changed")
            selection = user_input["device"]

            if selection == "manual":
                return await self.async_step_add_device_manual()

            device = next(
                (item for item in self._discovered_devices if item["mac"] == selection),
                None,
            )
            if not device:
                errors["base"] = "device_not_found"
            else:
                try:
                    info = await validate_input(
                        self.hass, {CONF_HOST: device["ip"], CONF_PORT: DEFAULT_PORT}
                    )
                except CannotConnect:
                    errors["base"] = "cannot_connect"
                    info = None
                except Exception:  # pylint: disable=broad-except
                    _LOGGER.exception("Failed to validate discovered device")
                    errors["base"] = "unknown"
                    info = None
                if self._configuration_changed():
                    return self.async_abort(reason="configuration_changed")
                if info is None:
                    pass
                elif not _device_macs({"ble_mac": info.get("ble_mac")}) or not (
                    _device_macs({"ble_mac": info.get("ble_mac")})
                    & _device_macs({"ble_mac": device.get("ble_mac")})
                ):
                    errors["base"] = "cannot_identify"
                elif _device_conflicts(
                    self.hass, {**info, CONF_HOST: device["ip"], CONF_PORT: DEFAULT_PORT}
                ):
                    errors["base"] = "device_already_configured"
                else:
                    updated_devices = list(self._devices)
                    updated_devices.append(
                        {
                            CONF_HOST: device["ip"],
                            CONF_PORT: DEFAULT_PORT,
                            "wifi_mac": info.get("wifi_mac"),
                            "ble_mac": info.get("ble_mac"),
                            "device": info["device"],
                            "firmware": info["firmware"],
                        }
                    )
                    new_data = {**self.config_entry.data, "devices": updated_devices}
                    self.hass.config_entries.async_update_entry(
                        self.config_entry,
                        data=new_data,
                    )
                    self._devices = updated_devices
                    return self.async_create_entry(title="", data=dict(self.config_entry.options))

        return self.async_show_form(
            step_id="add_device",
            data_schema=vol.Schema(
                {
                    vol.Required("device"): vol.In(discovered_options),
                }
            ),
            errors=errors,
        )

    async def async_step_add_device_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Add a device via manual IP entry."""
        if self.config_entry.data.get(MIGRATION_KEY):
            return self.async_abort(reason="membership_locked")
        if not self._devices:
            return self.async_abort(reason="unknown")

        errors: dict[str, str] = {}

        if user_input is not None:
            if self._configuration_changed():
                return self.async_abort(reason="configuration_changed")
            try:
                info = await validate_input(
                    self.hass,
                    user_input,
                )

                if self._configuration_changed():
                    return self.async_abort(reason="configuration_changed")
                if not _device_macs(info):
                    errors["base"] = "cannot_identify"
                elif _device_conflicts(self.hass, {**info, **user_input}):
                    errors["base"] = "device_already_configured"
                else:
                    updated_devices = list(self._devices)
                    updated_devices.append(
                        {
                            CONF_HOST: user_input[CONF_HOST],
                            CONF_PORT: user_input.get(CONF_PORT, DEFAULT_PORT),
                            "wifi_mac": info.get("wifi_mac"),
                            "ble_mac": info.get("ble_mac"),
                            "device": info.get("device"),
                            "firmware": info.get("firmware"),
                        }
                    )
                    new_data = {**self.config_entry.data, "devices": updated_devices}
                    self.hass.config_entries.async_update_entry(
                        self.config_entry,
                        data=new_data,
                    )
                    self._devices = updated_devices
                    return self.async_create_entry(title="", data=dict(self.config_entry.options))

            except CannotConnect:
                errors["base"] = "cannot_connect"
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Unexpected exception during manual device addition")
                errors["base"] = "unknown"

        return self.async_show_form(
            step_id="add_device_manual",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST): cv.string,
                    vol.Optional(
                        CONF_PORT, default=DEFAULT_PORT
                    ): vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
                }
            ),
            errors=errors,
        )

    async def _async_discover_devices(self) -> None:
        """Discover devices using the same strategy as the config flow."""
        paused_clients: list[MarstekUDPClient] = []
        self._discovered_devices = []

        if DOMAIN in self.hass.data:
            for _entry_id, entry_data in self.hass.data[DOMAIN].items():
                coordinator = entry_data.get(DATA_COORDINATOR)
                if not coordinator:
                    continue

                if hasattr(coordinator, "device_coordinators"):
                    for device_coordinator in coordinator.device_coordinators.values():
                        if device_coordinator.api:
                            await device_coordinator.api.disconnect()
                            paused_clients.append(device_coordinator.api)
                elif hasattr(coordinator, "api") and coordinator.api:
                    await coordinator.api.disconnect()
                    paused_clients.append(coordinator.api)

        await asyncio.sleep(1)

        api = MarstekUDPClient(self.hass, port=DEFAULT_PORT, remote_port=DEFAULT_PORT)
        try:
            await api.connect()
            self._discovered_devices = await api.discover_devices()
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.error("Discovery failed during options flow: %s", err, exc_info=True)
        finally:
            try:
                await api.disconnect()
            except Exception:  # pylint: disable=broad-except
                pass

        await asyncio.sleep(1)

        for client in paused_clients:
            try:
                await client.connect()
            except Exception as err:  # pylint: disable=broad-except
                _LOGGER.warning("Failed to resume client during options flow: %s", err)


class CannotConnect(HomeAssistantError):
    """Error to indicate we cannot connect."""
