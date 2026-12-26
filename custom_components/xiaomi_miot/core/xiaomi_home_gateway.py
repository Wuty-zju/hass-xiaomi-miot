"""Version-scoped borrowing of Xiaomi Home's live scene transport.

No Xiaomi Home source, credentials or connection ownership is imported. The
private request entry is deliberately isolated and fingerprint-gated: its
generation fence is required, so unknown/older implementations fail closed.
"""

import asyncio
from dataclasses import dataclass
import hashlib
import json
import secrets

from homeassistant.config_entries import ConfigEntryState
from homeassistant.loader import IntegrationNotFound, async_get_integration

from .scene_gateway import (
    SNAPSHOT_TTL, GatewayResultUnknown, GatewayUnavailable, action_result,
    gateway_id, home_group_id, home_scope, parse_gateway_reply,
)

# Reviewed Wuty-zju/ha_xiaomi_home d740f351, not a promise about all v0.6.x.
VERIFIED_VERSION = 'v0.6.4.3'
VERIFIED_FILES = {
    'miot/miot_mips.py': '4fab9957ee4fb3ff4e89a30ce212695dd2c101a5a348906963f1b96e5f7590cd',
    'miot/miot_client.py': '061bd9f4c51a29893a468797d278eda77f94ce58c529e438ce9869ce4e8a7395',
}


def _fingerprint(path):
    return all(hashlib.sha256((path / name).read_bytes()).hexdigest() == expected
               for name, expected in VERIFIED_FILES.items())


def configured_home_account(hass, uid, region):
    """Configuration hint only; offline selection never grants execution."""
    entries = hass.config_entries.async_entries('xiaomi_home')
    if not entries:
        return None, 'not_configured'
    for entry in entries:
        if str(entry.data.get('uid')) == str(uid) and entry.data.get('cloud_server') == region:
            return entry, None
    return None, 'account_mismatch'


def _route(client, group):
    routes = getattr(client, '_scene_routes', None)
    return routes.get(group) if isinstance(routes, dict) else None


def _session(local):
    generation = getattr(local, '_reply_generation', None)
    ready_generation = getattr(local, '_reply_ready_generation', None)
    ready = getattr(local, '_reply_ready', None)
    if (type(generation) is int and getattr(local, 'mips_state', False) is True
            and type(ready_generation) is int and generation == ready_generation
            and isinstance(ready, asyncio.Event) and ready.is_set()):
        return generation
    return None


@dataclass(frozen=True)
class HomeSceneSnapshot:
    backend: 'XiaomiHomeGateway'
    entry: object
    client: object
    local: object
    group: str
    route: object
    scope: tuple
    generation: int
    groups: frozenset
    expires: float

    def available(self, scene):
        try:
            scope = home_scope(scene)
            scene_id = gateway_id(scene.get('scene_id'))
        except GatewayUnavailable:
            return False
        if (scope != self.scope or scene_id not in self.groups
                or self.backend._closed or not self.backend._compatible
                or self.backend.hass.loop.time() >= self.expires):
            return False
        current = self.backend._match(*scope)
        route = _route(self.client, self.group)
        return (current is not None and current[0] is self.entry
                and current[1] is self.client and current[2] is self.local
                and route is self.route and getattr(route, 'client', None) is self.local
                and isinstance(getattr(route, 'scene_ids', None), frozenset) and scene_id in route.scene_ids
                and _session(self.local) == self.generation)

    def watch(self, callback):
        key = f'xiaomi_miot-scene-{secrets.token_hex(12)}'
        self.client.sub_manual_scene_state(key, callback)

        async def state_changed(group, connected):
            callback()

        self.local.sub_mips_state(key, state_changed)
        stop_entry = self.entry.async_on_state_change(callback)

        def unsubscribe():
            self.client.unsub_manual_scene_state(key)
            try:
                self.local.unsub_mips_state(key)
            except KeyError:
                pass  # The owning integration may already have removed it.
            stop_entry()

        return unsubscribe

    async def run(self, scene):
        if not self.available(scene):
            raise GatewayUnavailable('borrowed scene qualification is no longer current')
        # The reviewed transport checks this exact generation again on its
        # worker before publication. Its public exec method cannot accept it.
        reply = await self.backend._request(
            self.local, self.generation, 'proxy/execMijiaActionGroup',
            {'id': str(scene['scene_id'])},
        )
        action_result(reply.get('result'))
        return True


class XiaomiHomeGateway:
    def __init__(self, hass, uid, region):
        self.hass = hass
        self.uid = gateway_id(uid)
        self.region = region
        self._compatible = False
        self._closed = False

    def _match(self, owner, home):
        runtime = self.hass.data.get('xiaomi_home')
        clients = runtime.get('miot_clients') if isinstance(runtime, dict) else None
        if not isinstance(clients, dict):
            return None
        group = home_group_id(owner, home)
        matches = []
        for entry in self.hass.config_entries.async_entries('xiaomi_home'):
            data = entry.data
            if (entry.state != ConfigEntryState.LOADED or str(data.get('uid')) != self.uid
                    or data.get('cloud_server') != self.region):
                continue
            homes = data.get('home_selected')
            selected = homes.get(home) if isinstance(homes, dict) else None
            if (not isinstance(selected, dict) or selected.get('group_id') != group
                    or str(selected.get('uid')) != owner):
                continue
            client = clients.get(entry.entry_id)
            locals_ = getattr(client, '_mips_local', {})
            local = locals_.get(group) if isinstance(locals_, dict) else None
            if (local and _session(local) is not None
                    and callable(getattr(local, '_MipsLocalClient__request_external', None))
                    and all(callable(getattr(local, name, None)) for name in (
                        'sub_mips_state', 'unsub_mips_state'))
                    and all(callable(getattr(client, name, None)) for name in (
                        'sub_manual_scene_state', 'unsub_manual_scene_state'))):
                matches.append((entry, client, local, group))
        return matches[0] if len(matches) == 1 else None

    async def qualify(self, home, timeout=15):
        if self._closed:
            raise GatewayUnavailable('borrowed gateway is closed')
        scope = home_scope(home)
        try:
            async with asyncio.timeout(timeout):
                integration = await async_get_integration(self.hass, 'xiaomi_home')
                if str(integration.version) != VERIFIED_VERSION or not await self.hass.async_add_executor_job(
                        _fingerprint, integration.file_path):
                    self._compatible = False
                    raise GatewayUnavailable('unverified Xiaomi Home gateway implementation')
        except (IntegrationNotFound, ImportError, OSError, TimeoutError) as exc:
            self._compatible = False
            raise GatewayUnavailable('Xiaomi Home compatibility cannot be verified') from exc
        if self._closed:
            raise GatewayUnavailable('borrowed gateway is closed')
        self._compatible = True
        match = self._match(*scope)
        if not match:
            raise GatewayUnavailable('no unique matching live Xiaomi Home gateway')
        entry, client, local, group = match
        route = _route(client, group)
        groups = getattr(route, 'scene_ids', None)
        if (getattr(route, 'client', None) is not local or not isinstance(groups, frozenset)
                or any(type(value) is not str or not value.strip() for value in groups)):
            raise GatewayUnavailable('Xiaomi Home has no confirmed scene qualification')
        return HomeSceneSnapshot(self, entry, client, local, group, route, scope,
                                 _session(local), groups, self.hass.loop.time() + SNAPSHOT_TTL)

    async def _request(self, local, generation, topic, payload, timeout=10):
        future = self.hass.loop.create_future()

        def complete(value):
            if not future.done():
                future.set_result(value)

        def received(value, context):
            self.hass.loop.call_soon_threadsafe(complete, value)

        try:
            submitted = local._MipsLocalClient__request_external(
                topic, json.dumps(payload, separators=(',', ':')), received,
                on_reply_ctx=future, timeout_ms=int(timeout * 1000), generation=generation,
            )
            if submitted is not True:
                raise GatewayResultUnknown('borrowed gateway submission outcome unknown')
            return parse_gateway_reply(await asyncio.wait_for(future, timeout))
        except (OSError, TimeoutError, ValueError, TypeError, RuntimeError) as exc:
            raise GatewayResultUnknown('borrowed gateway result unknown') from exc
        finally:
            if not future.done():
                future.cancel()

    async def close(self):
        # Only revoke this adapter. Never close or change the borrowed client.
        self._closed = True
        self._compatible = False
