"""Offline checks for independent gateway credentials."""

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
from cryptography import x509
from cryptography.x509.oid import NameOID

from custom_components.xiaomi_miot.core import gateway_auth
from custom_components.xiaomi_miot.core.gateway_auth import (
    GatewayAuthorizationError,
    authorize_url,
    callback_authorization_code,
    exchange_token,
    generate_certificate_request,
    issue_gateway_certificate,
    oauth_account_uid,
    oauth_device_id,
)


class _Response:
    status = 200

    def __init__(self, payload, headers=None):
        self.payload = payload
        self.headers = headers or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def text(self):
        return self.payload if isinstance(self.payload, str) else json.dumps(self.payload)


def test_authorize_url_has_unique_state_and_no_password():
    url, state = authorize_url('123', 'http://homeassistant.local:8123/hook',
                               'virtual-id')
    params = parse_qs(urlparse(url).query)

    assert params['state'] == [state]
    assert params['client_id'] == ['123']
    assert params['device_id'] == ['ha.virtual-id']
    assert params['skip_confirm'] == ['False']
    assert 'password' not in params


def test_oauth_device_id_matches_xiaomi_home_derivation():
    expected = hashlib.sha256(b'ha-instance.12345.cn').hexdigest()[:32]
    assert oauth_device_id('ha-instance', '12345', 'cn') == expected
    with pytest.raises(GatewayAuthorizationError):
        oauth_device_id('', '12345', 'cn')


async def test_authorization_and_token_exchange_share_device_and_redirect():
    redirect = 'http://homeassistant.local:8123/api/webhook/12345'
    device = oauth_device_id('ha-instance', '12345', 'cn')
    auth_url, _ = authorize_url('123', redirect, device)
    auth = parse_qs(urlparse(auth_url).query)
    captured = {}

    response = _Response({'code': 0, 'result': {
        'access_token': 'access', 'refresh_token': 'refresh', 'expires_in': 3600,
    }})

    def get(url, **kwargs):
        captured.update(json.loads(kwargs['params']['data']))
        return response

    await exchange_token(
        SimpleNamespace(get=get), 'cn', '123', redirect, device, code='fresh',
    )
    assert captured['client_id'] == int(auth['client_id'][0])
    assert captured['redirect_uri'] == auth['redirect_uri'][0]
    assert captured['device_id'] == auth['device_id'][0]


def test_copied_callback_works_without_browser_access_to_local_host():
    redirect = 'http://homeassistant.local:8123/api/webhook/secret-path'
    callback = f'{redirect}?state=expected&code=one-time-code'
    assert callback_authorization_code(callback, redirect, 'expected') == 'one-time-code'
    with pytest.raises(GatewayAuthorizationError):
        callback_authorization_code(callback, redirect, 'different')
    with pytest.raises(GatewayAuthorizationError):
        callback_authorization_code(
            callback.replace('secret-path', 'other-path'), redirect, 'expected',
        )


def test_certificate_request_binds_uid_and_did():
    key, csr_pem = generate_certificate_request('1000', 'virtual-id')
    csr = x509.load_pem_x509_csr(csr_pem.encode())
    common_name = csr.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value

    assert csr.is_signature_valid
    assert common_name.startswith('mips.1000.')
    assert common_name.endswith('.2')
    assert generate_certificate_request('1000', 'virtual-id', key)[0] == key


def test_bundled_gateway_ca_is_pinned():
    pem = Path(gateway_auth.__file__).with_name('mijia_gateway_ca.pem').read_bytes()
    assert hashlib.sha256(pem).hexdigest() == (
        '8b7bf306be3632e08b0ead308249e5f2b2520dc921ad143872d5fcc7c68d6759'
    )


@pytest.mark.parametrize('token', [
    {}, {'access_token': 1, 'refresh_token': 'r', 'expires_in': 3600},
    {'access_token': 'a', 'refresh_token': 'r', 'expires_in': -1},
    {'access_token': 'a', 'refresh_token': 'r', 'expires_in': True},
    {'access_token': 'a', 'refresh_token': 'r', 'expires_in': 'invalid'},
])
async def test_oauth_token_exchange_rejects_malformed_result(token):
    response = _Response({'code': 0, 'result': token})

    session = SimpleNamespace(get=lambda *args, **kwargs: response)
    with pytest.raises(GatewayAuthorizationError):
        await exchange_token(
            session, 'cn', '123', 'http://homeassistant.local:8123/hook',
            'virtual-id', code='code',
        )


async def test_oauth_error_logs_only_numeric_fields():
    response = _Response({
        'code': -6, 'error': 96002, 'error_description': 'secret authorization data',
    })

    session = SimpleNamespace(get=lambda *args, **kwargs: response)
    with pytest.raises(GatewayAuthorizationError) as raised:
        await exchange_token(
            session, 'cn', '123', 'http://homeassistant.local:8123/hook',
            'virtual-id', code='code',
        )
    assert 'Xiaomi code -6, error 96002' in str(raised.value)
    assert 'secret' not in str(raised.value)


@pytest.mark.parametrize('payload', [
    {'code': False}, {'code': 0, 'error': 'secret'},
    {'code': 'secret'}, 'bad response',
])
async def test_oauth_invalid_status_never_echoes_arbitrary_text(payload):
    response = _Response(payload, {'X-Xiaomi-Status-Code': 'secret'})
    with pytest.raises(GatewayAuthorizationError) as raised:
        await gateway_auth._read_api_response(response, 'lookup')
    assert 'secret' not in str(raised.value)


async def test_certificate_endpoint_uses_bearer_grant():
    calls = []

    response = _Response({'code': 0, 'result': {'cert': '-----BEGIN CERTIFICATE-----\nTEST'}})

    def post(url, **kwargs):
        calls.append((url, kwargs))
        return response

    certificate = await issue_gateway_certificate(
        SimpleNamespace(post=post), 'cn', '123', 'token', 'csr',
    )
    assert certificate.startswith('-----BEGIN CERTIFICATE-----')
    assert calls[0][1]['headers']['Authorization'] == 'Bearertoken'


@pytest.mark.parametrize('payload', [None, {'code': 0, 'result': None},
                                           {'code': 0, 'result': {'homelist': [None]}}])
async def test_account_lookup_rejects_malformed_response(payload):
    response = _Response(payload)

    session = SimpleNamespace(post=lambda *args, **kwargs: response)
    with pytest.raises(GatewayAuthorizationError):
        await oauth_account_uid(session, 'cn', '123', 'token')


async def test_oauth_accepts_json_with_text_plain_media_type():
    response = _Response({'code': 0, 'result': {
        'access_token': 'access', 'refresh_token': 'refresh', 'expires_in': '3600',
        'uid': 'other', 'region': 'other', 'certificate': 'other',
    }}, {'Content-Type': 'text/plain; charset=utf-8'})

    token = await exchange_token(
        SimpleNamespace(get=lambda *args, **kwargs: response),
        'cn', '123', 'http://homeassistant.local:8123/hook',
        'virtual-id', code='one-time-code',
    )
    assert token['access_token'] == 'access'
    assert not {'uid', 'region', 'certificate'} & token.keys()


async def test_oauth_rejects_plain_text_without_exposing_code():
    response = _Response('one-time-secret-code', {'X-Xiaomi-Status-Code': '400'})

    with pytest.raises(GatewayAuthorizationError, match='Xiaomi status 400') as exc:
        await exchange_token(
            SimpleNamespace(get=lambda *args, **kwargs: response),
            'cn', '123', 'http://homeassistant.local:8123/hook',
            'virtual-id', code='one-time-secret-code',
        )
    assert 'one-time-secret-code' not in str(exc.value)
