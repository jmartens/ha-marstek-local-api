# Marstek Local API - Test Suite

## Overview

This test suite validates the integration components in isolation without requiring a full Home Assistant installation.

## Test Scripts

### `test_tool.py`

Standalone test tool that:
- Discovers Marstek devices on the local network
- Tests all API methods (device info, WiFi, BLE, battery, energy system, etc.)
- Provides commands to apply/clear manual schedules, set passive mode, and switch operating modes
- Applies firmware-specific value scaling
- Calculates derived sensors (power in/out, battery state, available capacity)
- Displays all sensor data in a formatted terminal output

## Requirements

- Python 3.10+
- No additional dependencies required (uses only stdlib)
- Marstek device with Local API enabled

## Running Tests

### Home Assistant coordinator tests

`test_ha_per_device_polling.py` runs against the installed Home Assistant Core
coordinator classes. It mocks UDP device communication and verifies independent
poll schedules, aggregate listeners, safe handling of missing or stale energy
counters, partial-startup system identities, and config-entry unload cleanup.
Run it
with a Python environment containing Home Assistant Core:

```bash
python -m unittest -v test.test_ha_per_device_polling
```

### Home Assistant subentry registry safety

`test_ha_subentry_registry.py` exercises the real Core registries without
hardware or persistent storage. It checks that explicitly moving a device and
re-registering an entity preserve their IDs, but removing that subentry deletes
both records. It also checks that records left associated only with the parent
entry survive native subentry removal:

```bash
python -m unittest -v test.test_ha_subentry_registry
```

In Core 2026.11.3, the native subentry-delete websocket command calls
`async_remove_subentry` directly, without an integration deletion hook.
Core then clears the associated device and entity records. Parent-owned
records are not cleared by subentry removal. Removing the parent entry is a
different operation and may remove its registry records.

`test_ha_migration.py` tests the real config-entry and registry APIs with
mocked communications: offline single/multi migration, interrupted migration,
ambiguous or conflicting identities, preserved IDs and options, validated add
and reconfiguration flows, runtime setup, and registry-safe native deletion
followed by reload. It also checks service routing through real registry splits
of legacy composite-device IDs, DHCP address changes and endpoint conflicts,
and rejects ambiguous active splits. Full Core
platform setup and reload tests verify that entity/device IDs survive a
single-to-multi transition, and that an offline member can recover without
recreating the aggregate entity.

```bash
python -m unittest -v test.test_ha_migration
```

### Standalone stub tests

`test_per_device_polling.py` uses the standalone tool's Home Assistant stubs;
it does not validate Home Assistant's real timer or listener behavior. Run it
from the `test` directory:

```bash
python -m unittest -v test_per_device_polling
```

### Hardware-independent regression tests

```bash
python3 -m unittest discover -s test -p 'test_*regressions.py' -v
python3 -m unittest discover -s test -p 'test_udp_concurrency.py' -v
```

These use Home Assistant stubs and mocked or loopback UDP endpoints; they do
not validate Home Assistant integration or behavior on physical devices.

With Home Assistant Core 2026.11.3 and the integration's DHCP dependencies
installed, run the real coordinator and loopback UDP test separately:

```bash
python3 -m unittest discover -s test -p 'test_ha_venus_udp.py' -v
```

### Quick Test

```bash
cd marstek-local-api
python3 test/test_tool.py discover
```

### Expected Output

If devices are found:
```
================================================================================
Marstek Local API Integration - Standalone Test
================================================================================

Step 1: Discovering devices on network...
Broadcasting on port 30000...

✅ Found 1 device(s):

Device 1:
  Model:       VenusE
  IP Address:  192.168.1.10
  MAC:         AABBCCDDEEFF
  Firmware:    v111

================================================================================
Testing Device 1: VenusE (192.168.1.10)
================================================================================

📋 Device Information
--------------------------------------------------------------------------------
  Device Model:      VenusE
  Firmware Version:  111
  BLE MAC:           AABBCCDDEEFF
  WiFi MAC:          AABBCCDDEEFF
  WiFi Name:         MY_WIFI
  IP Address:        192.168.1.10

📶 WiFi Status
--------------------------------------------------------------------------------
  SSID:              MY_WIFI
  Signal Strength:   -45 dBm
  IP Address:        192.168.1.10
  Gateway:           192.168.1.1
  Subnet Mask:       255.255.255.0
  DNS Server:        192.168.1.1

🔋 Battery Status
--------------------------------------------------------------------------------
  State of Charge:        98%
  Temperature:            25.0°C
  Remaining Capacity:     2508.0 Wh
  Rated Capacity:         2560.0 Wh
  Available Capacity:     51.2 Wh
  Charging Enabled:       True
  Discharging Enabled:    True

⚡ Energy System Status
--------------------------------------------------------------------------------
  Battery Power:          -150 W
  Battery State:          discharging
  Battery Power In:       0 W
  Battery Power Out:      150 W
  Grid Power:             100 W
  Total Grid Import:      1607 Wh
  Total Grid Export:      844 Wh

[... more sections ...]
```

If no devices found:
```
❌ No devices found!

Troubleshooting:
  1. Ensure Marstek device is powered on
  2. Check Local API is enabled in Marstek app
  3. Verify device and computer are on same network
  4. Check firewall allows UDP port 30000
```

## How It Works

The test script:

1. **Loads Integration Components Directly**
   - Uses `importlib.util` to load integration modules without Home Assistant
   - Creates fake package structure in `sys.modules` to support relative imports
   - Mocks Home Assistant framework modules (homeassistant.core, etc.)
   - Loads actual integration code: `api.py`, `const.py`, `coordinator.py`, `sensor.py`
   - No Home Assistant installation required

2. **Discovers Devices**
   - Broadcasts UDP discovery message on port 30000
   - Waits 9 seconds for responses
   - Parses device information from responses

3. **Tests All API Methods**
   - Connects to each discovered device
   - Calls all API methods (GetDevice, WiFi, BLE, Battery, ES, EM, PV)
   - Uses **actual coordinator scaling logic** (no duplication)
   - Uses **actual sensor value_fn lambdas** for calculated sensors (no duplication)

4. **Displays Results**
   - Formatted terminal output with sections
   - Shows all sensor values with units
   - Handles missing/null values gracefully

## Testing Strategy

This test script validates:
- ✅ UDP communication and discovery protocol
- ✅ API method implementations
- ✅ Firmware version detection and value scaling (using real coordinator code)
- ✅ Calculated sensor logic (using real sensor definitions)
- ✅ Error handling and graceful degradation

**Key Principle**: The test imports and uses the actual integration code - no logic duplication. This ensures:
- Changes to scaling logic are automatically reflected in tests
- Changes to sensor calculations are automatically reflected in tests
- Tests validate the real implementation, not a reimplementation

## Integration with HACS

While this test runs standalone, it uses the **actual integration components** from:
- `custom_components/marstek_local_api/api.py` - UDP client and API methods
- `custom_components/marstek_local_api/const.py` - Constants and thresholds
- `custom_components/marstek_local_api/coordinator.py` - Firmware scaling logic
- `custom_components/marstek_local_api/sensor.py` - Sensor definitions and calculated values

This ensures the test validates the real code that will run in Home Assistant.

## Troubleshooting

### Import Errors

If you get import errors, ensure you're running from the repository root:
```bash
cd /path/to/marstek-local-api
python3 test/test_tool.py discover
```

### No Devices Found

- Check device is powered on and connected to WiFi
- Verify Local API is enabled in Marstek mobile app
- Ensure computer and device are on same network
- Check firewall allows UDP port 30000

### Timeout Errors

- Discovery timeout is 9 seconds (configurable in code)
- API command timeout is 15 seconds per method
- Network congestion may cause delays

## Future Tests

Planned additions:
- Unit tests for value scaling logic
- Mock device responses for CI/CD
- Performance tests for concurrent device polling
- Integration tests with Home Assistant test framework
