"""Marstek Local API UDP client."""
from __future__ import annotations

import asyncio
import json
import logging
import random
import socket
import time
from copy import deepcopy
from typing import Any

from .const import (
    ALL_API_METHODS,
    COMMAND_BACKOFF_BASE,
    COMMAND_BACKOFF_FACTOR,
    COMMAND_BACKOFF_JITTER,
    COMMAND_BACKOFF_MAX,
    COMMAND_MAX_ATTEMPTS,
    COMMAND_TIMEOUT,
    DEFAULT_PORT,
    DISCOVERY_BROADCAST_INTERVAL,
    DISCOVERY_TIMEOUT,
    ERROR_METHOD_NOT_FOUND,
    METHOD_BATTERY_STATUS,
    METHOD_BLE_STATUS,
    METHOD_EM_STATUS,
    METHOD_ES_MODE,
    METHOD_ES_SET_MODE,
    METHOD_ES_STATUS,
    METHOD_GET_DEVICE,
    METHOD_PV_STATUS,
    METHOD_WIFI_STATUS,
)

_LOGGER = logging.getLogger(__name__)

# Shared transports and protocols per port to ensure all clients on the same port
# share the same UDP socket and can receive all messages
_shared_transports = {}
_shared_protocols = {}
_transport_refcounts = {}
_clients_by_port = {}  # Map port -> list of clients


class MarstekUDPClient:
    """UDP client for Marstek Local API communication."""

    def __init__(self, hass, host: str | None = None, port: int = DEFAULT_PORT, remote_port: int | None = None) -> None:
        """Initialize the UDP client.

        Args:
            hass: Home Assistant instance
            host: Target host IP (None for broadcast)
            port: Local port to bind to (0 for ephemeral)
            remote_port: Remote port to send to (defaults to DEFAULT_PORT)
        """
        self.hass = hass
        self.host = host
        self.port = port
        self.remote_port = remote_port or DEFAULT_PORT
        self.transport: asyncio.DatagramTransport | None = None
        self.protocol: MarstekProtocol | None = None
        self._handlers: list = []
        self._connected = False
        self._command_stats: dict[str, dict[str, Any]] = {}

    async def connect(self) -> None:
        """Connect to the UDP socket."""
        if self._connected and self.transport:
            _LOGGER.debug("Already connected on port %s", self.port)
            return

        loop = asyncio.get_event_loop()
        self._loop = loop

        _LOGGER.info(
            "Connecting UDP socket: local_port=%s, remote_host=%s, remote_port=%s",
            self.port, self.host or "broadcast", self.remote_port
        )

        try:
            # Use shared transport/protocol for this port to ensure all clients
            # on the same port can receive all UDP messages
            if self.port not in _shared_transports:
                # Create shared UDP endpoint for this port
                import sys
                endpoint_kwargs = {
                    "local_addr": ("0.0.0.0", self.port),
                    "allow_broadcast": True,
                }
                # reuse_port is not supported on Windows
                if sys.platform != "win32":
                    endpoint_kwargs["reuse_port"] = True
                transport, protocol = await loop.create_datagram_endpoint(
                    lambda: MarstekProtocol(self.port),
                    **endpoint_kwargs,
                )
                _shared_transports[self.port] = transport
                _shared_protocols[self.port] = protocol
                _transport_refcounts[self.port] = 0

                _LOGGER.info(
                    "Created shared UDP socket on port %s",
                    self.port
                )

            # Use the shared transport/protocol
            self.transport = _shared_transports[self.port]
            self.protocol = _shared_protocols[self.port]
            _transport_refcounts[self.port] += 1

            # Register this client for message dispatching
            if self.port not in _clients_by_port:
                _clients_by_port[self.port] = []
            if self not in _clients_by_port[self.port]:
                _clients_by_port[self.port].append(self)

            self._connected = True
            sock = self.transport.get_extra_info('socket')
            _LOGGER.info(
                "UDP socket connected: local_port=%s, socket=%s, refcount=%d, clients=%d",
                self.port, sock.getsockname() if sock else "unknown",
                _transport_refcounts[self.port], len(_clients_by_port[self.port])
            )
        except Exception as err:
            _LOGGER.error(
                "Failed to connect UDP socket on port %s: %s",
                self.port, err, exc_info=True
            )
            raise

    async def disconnect(self) -> None:
        """Disconnect from the UDP socket."""
        if not self._connected:
            return

        if self.port in _transport_refcounts:
            # Unregister this client from message dispatching
            if self.port in _clients_by_port and self in _clients_by_port[self.port]:
                _clients_by_port[self.port].remove(self)

            _transport_refcounts[self.port] -= 1

            # Only close the shared transport when last client disconnects
            if _transport_refcounts[self.port] <= 0:
                if self.transport:
                    try:
                        self.transport.close()
                    except Exception as err:
                        _LOGGER.warning("Error closing transport: %s", err)

                if self.port in _shared_transports:
                    del _shared_transports[self.port]
                if self.port in _shared_protocols:
                    del _shared_protocols[self.port]
                if self.port in _transport_refcounts:
                    del _transport_refcounts[self.port]
                if self.port in _clients_by_port:
                    del _clients_by_port[self.port]
                _LOGGER.debug("Closed shared UDP socket on port %s", self.port)
            else:
                _LOGGER.debug(
                    "UDP socket disconnected, %d clients still connected on port %s",
                    _transport_refcounts[self.port], self.port
                )

        self.transport = None
        self.protocol = None
        self._connected = False

    def register_handler(self, handler) -> None:
        """Register a message handler."""
        if handler not in self._handlers:
            self._handlers.append(handler)

    def unregister_handler(self, handler) -> None:
        """Unregister a message handler."""
        if handler in self._handlers:
            self._handlers.remove(handler)

    def _handle_message(self, message: dict[str, Any], addr: tuple) -> None:
        """Dispatch one already-decoded message to this client's handlers."""
        handlers_called = 0
        for handler in tuple(self._handlers):
            try:
                result = handler(message, addr)
                if asyncio.iscoroutine(result):
                    if self.protocol is not None:
                        self.protocol.track_handler_task(result)
                    else:
                        result.close()
                        _LOGGER.error("Cannot run message handler after UDP disconnect")
                handlers_called += 1
            except Exception as err:
                _LOGGER.error("Error in message handler: %s", err, exc_info=True)

        _LOGGER.debug("Called %d handler(s) for message from %s", handlers_called, addr[0])

    async def send_command(
        self,
        method: str,
        params: dict | None = None,
        timeout: int | None = None,
        max_attempts: int | None = None,
    ) -> dict | None:
        """Send a command and wait for response."""
        if not self._connected:
            await self.connect()

        if params is None:
            params = {"id": 0}

        effective_timeout = timeout if timeout is not None else COMMAND_TIMEOUT
        attempt_limit = max_attempts if max_attempts is not None else COMMAND_MAX_ATTEMPTS

        if self.protocol is None:
            raise MarstekAPIError("Not connected")

        # The shared protocol allocates IDs so simultaneous clients cannot
        # claim each other's replies when they share a UDP socket.
        msg_id = self.protocol.allocate_message_id()
        payload = {
            "id": msg_id,
            "method": method,
            "params": params,
        }
        payload_str = json.dumps(payload)

        _LOGGER.debug(
            "Sending command: method=%s, id=%s, host=%s, port=%s, transport=%s",
            method, msg_id, self.host, self.remote_port, self.transport is not None
        )

        # Shared response tracking for all attempts
        response_future: asyncio.Future[dict[str, Any]] = (
            asyncio.get_running_loop().create_future()
        )
        last_exception: Exception | None = None

        # Allow the event loop to process any pending datagrams before we start
        await asyncio.sleep(0)

        self.protocol.register_pending_command(self.host, msg_id, response_future)

        try:
            loop = asyncio.get_running_loop()

            for attempt in range(1, attempt_limit + 1):
                attempt_started = loop.time()

                try:
                    _LOGGER.debug(
                        "Sending payload (attempt %d/%d) to %s:%s: %s",
                        attempt,
                        attempt_limit,
                        self.host or "broadcast",
                        self.remote_port,
                        payload_str,
                    )
                    # Yield once more to ensure pending packets are processed before sending
                    await asyncio.sleep(0)
                    await self._send_to_host(payload_str)

                    response_data = await asyncio.wait_for(
                        asyncio.shield(response_future),
                        timeout=effective_timeout,
                    )

                    if "error" in response_data:
                        error = response_data["error"]
                        error_code = error.get('code')
                        error_msg = error.get('message')
                        # Record the error with its code for diagnostics
                        self._record_command_result(
                            method,
                            success=False,
                            attempt=attempt,
                            latency=None,
                            timeout=False,
                            error=error_msg,
                            error_code=error_code,
                        )
                        raise MarstekAPIError(
                            f"API error {error_code}: {error_msg}"
                        )

                    latency = loop.time() - attempt_started
                    self._record_command_result(
                        method,
                        success=True,
                        attempt=attempt,
                        latency=latency,
                        timeout=False,
                        error=None,
                        error_code=None,
                        response=response_data,
                    )
                    _LOGGER.debug(
                        "Command %s completed successfully in %.2fs (attempt %d)",
                        method,
                        latency,
                        attempt,
                    )
                    return response_data.get("result")

                except asyncio.TimeoutError:
                    self._record_command_result(
                        method,
                        success=False,
                        attempt=attempt,
                        latency=None,
                        timeout=True,
                        error="timeout",
                    )
                    _LOGGER.warning(
                        "Command %s timed out after %ss (attempt %d/%d, host=%s)",
                        method,
                        effective_timeout,
                        attempt,
                        attempt_limit,
                        self.host,
                    )
                    last_exception = None
                except MarstekAPIError:
                    # Error already recorded in the if "error" block above
                    raise
                except Exception as err:
                    self._record_command_result(
                        method,
                        success=False,
                        attempt=attempt,
                        latency=None,
                        timeout=False,
                        error=str(err),
                    )
                    _LOGGER.error(
                        "Error sending command %s to %s on attempt %d/%d: %s",
                        method,
                        self.host,
                        attempt,
                        attempt_limit,
                        err,
                        exc_info=True,
                    )
                    last_exception = err

                if attempt < attempt_limit:
                    delay = self._compute_backoff_delay(attempt)
                    _LOGGER.debug(
                        "Waiting %.2fs before retrying %s (attempt %d/%d)",
                        delay,
                        method,
                        attempt + 1,
                        attempt_limit,
                    )
                    await asyncio.sleep(delay)

        finally:
            self.protocol.unregister_pending_command(
                self.host,
                msg_id,
                response_future,
            )

        if last_exception:
            raise last_exception

        _LOGGER.error(
            "Command %s failed after %d attempt(s); returning no result",
            method,
            attempt_limit,
        )
        return None

    async def _send_to_host(self, message: str) -> None:
        """Send message to specific host or broadcast."""
        if not self.transport:
            raise MarstekAPIError("Not connected")

        if self.host:
            # Send to specific host on remote port
            self.transport.sendto(
                message.encode(),
                (self.host, self.remote_port)
            )
        else:
            # Broadcast
            await self.broadcast(message)

    def _compute_backoff_delay(self, attempt: int) -> float:
        """Compute exponential backoff with jitter for retries."""
        base_delay = COMMAND_BACKOFF_BASE * (COMMAND_BACKOFF_FACTOR ** (attempt - 1))
        capped = min(base_delay, COMMAND_BACKOFF_MAX)
        if COMMAND_BACKOFF_JITTER > 0:
            return capped + random.uniform(0, COMMAND_BACKOFF_JITTER)
        return capped

    def _record_command_result(
        self,
        method: str,
        *,
        success: bool,
        attempt: int,
        latency: float | None,
        timeout: bool,
        error: str | None,
        error_code: int | None = None,
        response: dict[str, Any] | None = None,
    ) -> None:
        """Track command attempt statistics for diagnostics."""
        stats = self._command_stats.setdefault(
            method,
            {
                "total_attempts": 0,
                "total_success": 0,
                "total_timeouts": 0,
                "total_failures": 0,
                "last_success": None,
                "last_attempt": None,
                "last_latency": None,
                "last_timeout": False,
                "last_error": None,
                "last_error_code": None,
                "last_updated": None,
                "last_success_at": None,
                "last_success_payload": None,
                "unsupported_error_count": 0,
                "supported": None,  # None=unknown, True=supported, False=unsupported
            },
        )

        stats["total_attempts"] += 1
        if success:
            stats["total_success"] += 1
            stats["supported"] = True  # Command works on this device
        elif timeout:
            stats["total_timeouts"] += 1
        else:
            stats["total_failures"] += 1

        stats["last_success"] = success
        stats["last_attempt"] = attempt
        stats["last_latency"] = latency
        stats["last_timeout"] = timeout
        stats["last_error"] = error
        stats["last_error_code"] = error_code
        stats["last_updated"] = time.time()
        if success:
            stats["last_success_at"] = stats["last_updated"]
            stats["last_success_payload"] = deepcopy(response) if response is not None else None

        # Track "Method not found" errors to detect unsupported commands
        if error_code == ERROR_METHOD_NOT_FOUND:
            stats["unsupported_error_count"] = stats.get("unsupported_error_count", 0) + 1
            # Mark as unsupported after 2+ method-not-found errors
            if stats["unsupported_error_count"] >= 2:
                stats["supported"] = False

    def get_command_stats(self, method: str) -> dict[str, Any] | None:
        """Return snapshot of command statistics."""
        stats = self._command_stats.get(method)
        if stats is None:
            return None
        return dict(stats)

    def get_all_command_stats(self) -> dict[str, dict[str, Any]]:
        """Return snapshot of all command statistics including never-attempted commands."""
        all_stats = {}
        for method in ALL_API_METHODS:
            if method in self._command_stats:
                all_stats[method] = dict(self._command_stats[method])
            else:
                # Never attempted - return default structure
                all_stats[method] = {
                    "total_attempts": 0,
                    "total_success": 0,
                    "total_timeouts": 0,
                    "total_failures": 0,
                    "last_success": None,
                    "last_attempt": None,
                    "last_latency": None,
                    "last_timeout": False,
                    "last_error": None,
                    "last_error_code": None,
                    "last_updated": None,
                    "last_success_at": None,
                    "last_success_payload": None,
                    "unsupported_error_count": 0,
                    "supported": None,
                }
        return all_stats

    async def broadcast(self, message: str) -> None:
        """Broadcast a message."""
        if not self.transport:
            await self.connect()

        # Get broadcast address
        broadcast_addr = self._get_broadcast_address()

        self.transport.sendto(
            message.encode(),
            (broadcast_addr, self.remote_port)
        )
        _LOGGER.debug("Broadcast message: %s", message)

    def _get_broadcast_addresses(self) -> list[str]:
        """Get all broadcast addresses for available networks.

        Uses simple heuristic: broadcast on /24 of primary interface and global broadcast.
        This works for most home networks and avoids VPN interfaces.
        """
        import struct
        import subprocess

        broadcast_addrs = set()

        try:
            # Parse ifconfig to get all network interfaces and their IPs
            result = subprocess.run(['ifconfig'], capture_output=True, text=True, timeout=2)
            current_ip = None

            for line in result.stdout.split('\n'):
                # Parse inet lines
                if '\tinet ' in line:
                    parts = line.strip().split()
                    if len(parts) >= 2 and parts[0] == 'inet':
                        ip = parts[1]

                        # Skip loopback
                        if ip.startswith('127.'):
                            continue

                        # Parse netmask if present
                        netmask = None
                        if 'netmask' in parts:
                            idx = parts.index('netmask')
                            if idx + 1 < len(parts):
                                mask_hex = parts[idx + 1]
                                # Skip point-to-point /32 (VPN) interfaces
                                if mask_hex == '0xffffffff':
                                    continue

                                # Convert hex netmask to dotted decimal
                                try:
                                    mask_int = int(mask_hex, 16)
                                    netmask = socket.inet_ntoa(struct.pack('>I', mask_int))
                                except (ValueError, OSError):
                                    pass

                        # Check for explicit broadcast address
                        if 'broadcast' in parts:
                            idx = parts.index('broadcast')
                            if idx + 1 < len(parts):
                                broadcast_addrs.add(parts[idx + 1])
                        elif netmask:
                            # Calculate broadcast address
                            try:
                                ip_int = struct.unpack('>I', socket.inet_aton(ip))[0]
                                mask_int = struct.unpack('>I', socket.inet_aton(netmask))[0]
                                broadcast_int = ip_int | (~mask_int & 0xffffffff)
                                broadcast = socket.inet_ntoa(struct.pack('>I', broadcast_int))
                                broadcast_addrs.add(broadcast)
                            except (ValueError, OSError):
                                pass
                        else:
                            # Assume /24 network
                            parts_ip = ip.split(".")
                            if len(parts_ip) == 4:
                                broadcast_addrs.add(f"{parts_ip[0]}.{parts_ip[1]}.{parts_ip[2]}.255")

        except (subprocess.TimeoutExpired, FileNotFoundError, Exception) as err:
            _LOGGER.debug("Could not parse ifconfig: %s, using fallback", err)

        # If we found nothing, use global broadcast as fallback
        if not broadcast_addrs:
            broadcast_addrs.add("255.255.255.255")

        return list(broadcast_addrs)

    def _get_broadcast_address(self) -> str:
        """Get primary broadcast address (for backward compatibility)."""
        addrs = self._get_broadcast_addresses()
        return addrs[0] if addrs else "255.255.255.255"

    async def discover_devices(self, timeout: int = DISCOVERY_TIMEOUT) -> list[dict]:
        """Discover Marstek devices on the network."""
        devices = []
        discovered_macs = set()

        def handler(message, addr):
            """Handle discovery responses."""
            msg_id = message.get("id")
            has_result = "result" in message
            _LOGGER.debug("Discovery handler called: id=%s, expected=0, match=%s, has_result=%s",
                         msg_id, msg_id == 0, has_result)

            if msg_id == 0 and has_result:
                result = message["result"]
                wifi_mac = result.get("wifi_mac")
                ble_mac = result.get("ble_mac")
                ip = addr[0]

                if not ble_mac:
                    _LOGGER.debug(
                        "Skipping discovery response without BLE MAC: wifi_mac=%s ip=%s",
                        wifi_mac,
                        ip,
                    )
                    return

                if ble_mac in discovered_macs:
                    _LOGGER.debug(
                        "Discovery response for %s already processed (ip=%s)",
                        ble_mac,
                        ip,
                    )
                    return

                discovered_macs.add(ble_mac)
                device = {
                    "name": result.get("device", "Unknown"),
                    "ip": ip,
                    "mac": ble_mac,
                    "firmware": result.get("ver", 0),
                    "ble_mac": ble_mac,
                    "wifi_mac": wifi_mac,
                    "wifi_name": result.get("wifi_name"),
                }
                devices.append(device)
                _LOGGER.info("Added discovered device: %s", device)

        # Register handler
        self.register_handler(handler)

        try:
            # Get all broadcast addresses
            broadcast_addrs = self._get_broadcast_addresses()
            _LOGGER.debug("Broadcasting to networks: %s", broadcast_addrs)

            # Broadcast discovery message repeatedly on all networks
            end_time = asyncio.get_event_loop().time() + timeout
            message = json.dumps({
                "id": 0,
                "method": METHOD_GET_DEVICE,
                "params": {"ble_mac": "0"}
            })

            while asyncio.get_event_loop().time() < end_time:
                # Broadcast to all networks
                for broadcast_addr in broadcast_addrs:
                    if self.transport:
                        self.transport.sendto(
                            message.encode(),
                            (broadcast_addr, self.remote_port)
                        )
                await asyncio.sleep(DISCOVERY_BROADCAST_INTERVAL)

            # Wait a bit longer for any delayed responses
            _LOGGER.debug("Waiting for delayed responses...")
            await asyncio.sleep(2)

        finally:
            self.unregister_handler(handler)
            _LOGGER.info("Discovery complete - found %d device(s)", len(devices))

        return devices

    # API method helpers
    async def get_device_info(
        self,
        *,
        timeout: int | None = None,
        max_attempts: int | None = None,
    ) -> dict | None:
        """Get device information."""
        return await self.send_command(
            METHOD_GET_DEVICE,
            {"ble_mac": "0"},
            timeout=timeout,
            max_attempts=max_attempts,
        )

    async def get_wifi_status(
        self,
        *,
        timeout: int | None = None,
        max_attempts: int | None = None,
    ) -> dict | None:
        """Get WiFi status."""
        return await self.send_command(
            METHOD_WIFI_STATUS,
            timeout=timeout,
            max_attempts=max_attempts,
        )

    async def get_ble_status(
        self,
        *,
        timeout: int | None = None,
        max_attempts: int | None = None,
    ) -> dict | None:
        """Get Bluetooth status."""
        return await self.send_command(
            METHOD_BLE_STATUS,
            timeout=timeout,
            max_attempts=max_attempts,
        )

    async def get_battery_status(
        self,
        *,
        timeout: int | None = None,
        max_attempts: int | None = None,
    ) -> dict | None:
        """Get battery status."""
        return await self.send_command(
            METHOD_BATTERY_STATUS,
            timeout=timeout,
            max_attempts=max_attempts,
        )

    async def get_pv_status(
        self,
        *,
        timeout: int | None = None,
        max_attempts: int | None = None,
    ) -> dict | None:
        """Get PV (solar) status."""
        return await self.send_command(
            METHOD_PV_STATUS,
            timeout=timeout,
            max_attempts=max_attempts,
        )

    async def get_es_status(
        self,
        *,
        timeout: int | None = None,
        max_attempts: int | None = None,
    ) -> dict | None:
        """Get energy system status."""
        return await self.send_command(
            METHOD_ES_STATUS,
            timeout=timeout,
            max_attempts=max_attempts,
        )

    async def get_es_mode(
        self,
        *,
        timeout: int | None = None,
        max_attempts: int | None = None,
    ) -> dict | None:
        """Get energy system operating mode."""
        return await self.send_command(
            METHOD_ES_MODE,
            timeout=timeout,
            max_attempts=max_attempts,
        )

    async def get_em_status(
        self,
        *,
        timeout: int | None = None,
        max_attempts: int | None = None,
    ) -> dict | None:
        """Get energy meter (CT) status."""
        return await self.send_command(
            METHOD_EM_STATUS,
            timeout=timeout,
            max_attempts=max_attempts,
        )

    async def set_es_mode(self, config: dict) -> bool:
        """Set energy system operating mode."""
        result = await self.send_command(
            METHOD_ES_SET_MODE,
            {"id": 0, "config": config}
        )

        if result and result.get("set_result"):
            return True
        return False


class MarstekProtocol(asyncio.DatagramProtocol):
    """Protocol for handling UDP datagrams.

    This protocol is shared across all clients on the same port.
    It routes command replies and dispatches persistent handlers.
    """

    def __init__(self, port: int | None = None) -> None:
        """Initialize the protocol."""
        self.port = port
        self._message_id_counter = 0
        self._pending_commands: dict[
            tuple[str | None, int], asyncio.Future[dict[str, Any]]
        ] = {}
        self._handler_tasks: set[asyncio.Task[Any]] = set()

    def allocate_message_id(self) -> int:
        """Allocate an integer message ID unique to this shared socket."""
        self._message_id_counter = (self._message_id_counter + 1) % 1_000_000
        if self._message_id_counter == 0:
            self._message_id_counter = 1
        return self._message_id_counter

    def register_pending_command(
        self,
        host: str | None,
        message_id: int,
        response_future: asyncio.Future[dict[str, Any]],
    ) -> None:
        """Register a command response route before its datagram is sent."""
        route = (host, message_id)
        if route in self._pending_commands:
            raise MarstekAPIError(
                f"Pending command route already registered for host={host}, id={message_id}"
            )
        self._pending_commands[route] = response_future

    def unregister_pending_command(
        self,
        host: str | None,
        message_id: int,
        response_future: asyncio.Future[dict[str, Any]],
    ) -> None:
        """Remove a route when its command completes or gives up."""
        route = (host, message_id)
        if self._pending_commands.get(route) is response_future:
            del self._pending_commands[route]

    def track_handler_task(self, coroutine: Any) -> None:
        """Run an asynchronous persistent handler and log failures."""
        task = asyncio.create_task(coroutine)
        self._handler_tasks.add(task)
        task.add_done_callback(self._handler_tasks.discard)

        def log_failure(completed_task: asyncio.Task[Any]) -> None:
            try:
                completed_task.result()
            except Exception as err:
                _LOGGER.error("Error in message handler: %s", err, exc_info=True)

        task.add_done_callback(log_failure)

    def _route_pending_command(self, message: dict[str, Any], addr: tuple) -> bool:
        """Route a response to its command using source host and message ID."""
        message_id = message.get("id")
        if not isinstance(message_id, int):
            return False

        response_future = self._pending_commands.get((addr[0], message_id))
        if response_future is None:
            # Broadcast commands preserve their historical first-response behavior.
            response_future = self._pending_commands.get((None, message_id))
        if response_future is None or response_future.done():
            return False

        response_future.set_result(message)
        return True

    def datagram_received(self, data: bytes, addr: tuple) -> None:
        """Decode once, then route the parsed message to relevant consumers."""
        if self.port is None:
            for port, protocol in _shared_protocols.items():
                if protocol is self:
                    self.port = port
                    break

        if self.port and self.port in _clients_by_port:
            try:
                message = json.loads(data.decode())
            except (UnicodeDecodeError, json.JSONDecodeError) as err:
                _LOGGER.error(
                    "Failed to decode JSON message from %s: %s (data: %s)",
                    addr,
                    err,
                    data[:200],
                )
                return

            _LOGGER.debug(
                "Received UDP message from %s:%s (size=%d bytes): %s",
                addr[0],
                addr[1],
                len(data),
                message,
            )
            if self._route_pending_command(message, addr):
                _LOGGER.debug("Routed response id=%s from %s", message.get("id"), addr)
            for client in tuple(_clients_by_port[self.port]):
                client._handle_message(message, addr)
        else:
            _LOGGER.warning("Received message but no clients registered for port %s", self.port)

    def error_received(self, exc: Exception) -> None:
        """Handle protocol errors."""
        _LOGGER.error("Protocol error: %s", exc)


class MarstekAPIError(Exception):
    """Exception for Marstek API errors."""
