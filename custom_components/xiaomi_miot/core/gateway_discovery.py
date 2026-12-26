"""Discover Xiaomi central gateways without relying on another integration."""

import asyncio
import base64
from dataclasses import dataclass
import logging
import time

from zeroconf import IPVersion, ServiceStateChange
from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo
from .scene_gateway import home_group_id


SERVICE_TYPE = '_miot-central._tcp.local.'
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class GatewayAddress:
    """A central gateway's advertised identity and endpoint."""

    did: str
    group_id: str
    host: str
    port: int


def parse_gateway_service(info) -> GatewayAddress | None:
    """Accept only a central gateway advertising MQTT capability."""
    encoded = info.properties.get(b'profile')
    if not encoded:
        return None
    try:
        profile = base64.b64decode(encoded, validate=True)
    except (ValueError, base64.binascii.Error):
        return None
    if len(profile) < 23 or profile[20] >> 4 != 1 or not profile[22] & 2:
        return None
    addresses = info.parsed_addresses(IPVersion.V4Only)
    if not addresses or not info.port:
        return None
    return GatewayAddress(
        did=str(int.from_bytes(profile[1:9], 'big')),
        group_id=profile[9:17][::-1].hex(),
        host=addresses[0],
        port=info.port,
    )


class GatewayDiscovery:
    """Maintain a read-only registry of visible LAN gateway advertisements."""

    def __init__(self, zeroconf):
        self._zeroconf = zeroconf
        self._browser = None
        self._by_service = {}
        self._changed = asyncio.Event()
        self._tasks = {}
        self._closed = False
        self._watchers = {}

    def watch(self, group_id, callback):
        listeners = self._watchers.setdefault(group_id, set())
        listeners.add(callback)

        def unsubscribe():
            listeners.discard(callback)
            if not listeners and self._watchers.get(group_id) is listeners:
                self._watchers.pop(group_id)

        return unsubscribe

    def _notify(self, group_id=None):
        self._changed.set()
        groups = list(self._watchers) if group_id is None else [group_id]
        for group in groups:
            for callback in list(self._watchers.get(group, ())):
                callback()

    async def start(self):
        self._closed = False
        if self._browser is None:
            self._browser = AsyncServiceBrowser(
                self._zeroconf, SERVICE_TYPE,
                handlers=[self._service_changed],
            )

    async def close(self):
        self._closed = True
        if self._browser is not None:
            await self._browser.async_cancel()
            self._browser = None
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._by_service.clear()
        self._notify()
        self._watchers.clear()

    def _service_changed(self, zeroconf, service_type, name, state_change):
        if self._closed:
            return
        if task := self._tasks.pop(name, None):
            task.cancel()
        if state_change == ServiceStateChange.Removed:
            self._set_address(name, None)
            return
        info = AsyncServiceInfo(service_type, name)
        task = asyncio.create_task(info.async_request(self._zeroconf, timeout=3000))
        self._tasks[name] = task
        task.add_done_callback(lambda done: self._refresh_done(name, info, done))

    def _refresh_done(self, name, info, task):
        # A superseded resolver may complete despite cancellation.
        current = self._tasks.get(name) is task
        if current:
            self._tasks.pop(name, None)
        if task.cancelled():
            return
        if error := task.exception():
            _LOGGER.debug('Gateway discovery failed: %s', type(error).__name__)
        elif current and not self._closed and task.result():
            self._set_address(name, parse_gateway_service(info))

    def _set_address(self, name, address):
        """Revoke a withdrawn endpoint, including loss of the MQTT capability."""
        old = self._by_service.get(name)
        if old == address:
            return
        if address is None:
            self._by_service.pop(name)
        else:
            self._by_service[name] = address
        if old and (not address or old.group_id != address.group_id):
            self._notify(old.group_id)
        if address:
            self._notify(address.group_id)

    def for_group(self, group_id: str) -> GatewayAddress | None:
        """Find a gateway for one exact home group."""
        return next((item for item in self._by_service.values()
                     if item.group_id == group_id), None)

    async def wait_for_group(self, group_id: str, timeout: float = 2
                             ) -> GatewayAddress | None:
        """Allow a newly started browser time to receive an advertisement."""
        deadline = time.monotonic() + timeout
        while True:
            if self._closed:
                return None
            self._changed.clear()
            if address := self.for_group(group_id):
                return address
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                await asyncio.wait_for(self._changed.wait(), remaining)
            except TimeoutError:
                return None

    @property
    def gateways(self) -> tuple[GatewayAddress, ...]:
        return tuple(self._by_service.values())
