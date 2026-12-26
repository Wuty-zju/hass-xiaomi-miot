"""Small shared scene-gateway contracts, without an MQTT or OAuth dependency."""

import hashlib
import json

SNAPSHOT_TTL = 600


class GatewayUnavailable(Exception):
    """Execution was not submitted to a transport."""


class GatewayResultUnknown(Exception):
    """A submitted request has no trustworthy completion result; never replay."""


class GatewayRejected(GatewayResultUnknown):
    """An explicitly rejected dispatch must not be replayed either."""


def gateway_id(value) -> str:
    """Validate a local route identifier before dispatch, preserving leading zeros."""
    if type(value) not in (str, int) or not str(value).strip():
        raise GatewayUnavailable('invalid gateway identifier')
    return str(value)


def home_scope(scene) -> tuple[str, str]:
    if not isinstance(scene, dict):
        raise GatewayUnavailable('invalid gateway home scope')
    return gateway_id(scene.get('owner_uid')), gateway_id(scene.get('home_id'))


def parse_gateway_reply(payload) -> dict:
    """Check the transport envelope separately from the action result."""
    try:
        reply = json.loads(payload)
    except (TypeError, ValueError) as exc:
        raise GatewayResultUnknown('invalid gateway reply') from exc
    if (not isinstance(reply, dict) or 'error' in reply
            or ('code' in reply and (type(reply['code']) is not int or reply['code'] != 0))):
        raise GatewayResultUnknown('invalid gateway reply envelope')
    return reply


def action_result(result) -> dict:
    """Both transports use the same nested MIPS action acknowledgment."""
    if (not isinstance(result, dict) or 'error' in result
            or type(result.get('code')) is not int):
        raise GatewayResultUnknown('invalid gateway action result')
    if result['code'] not in (0, 1):
        raise GatewayRejected('gateway rejected scene execution')
    return result


def home_group_id(owner_uid, home_id):
    return hashlib.sha1(f'{owner_uid}central_service{home_id}'.encode()).hexdigest()[:16]


def scene_gateway_enabled(entry):
    """Missing connection mode retains Miot's default cloud-only behavior."""
    return (entry.get_config('conn_mode', 'cloud') in ('auto', 'local')
            and entry.get_config('scene_gateway_mode', 'off') in ('reuse', 'independent')
            and not entry.get_config('disable_manual_scenes', False))
