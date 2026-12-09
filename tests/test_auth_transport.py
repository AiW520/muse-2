"""Offline transport tests; no real Muse credentials or upstream traffic."""
import asyncio
import json
import socket
import socketserver
import ssl
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest
import requests
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from app.muse_engine import protocol_client as pc
from app.muse_engine.browser_proxy import HTTPProxyRelay, normalize_proxy_dict, request_proxy_context
from app.muse_engine.engine import MuseEngine, MuseGenerationError
from app.upstream_errors import UpstreamHTTPError


@pytest.mark.parametrize('session', [
    {'status': 'unassigned'},
    {'status': 'assigned', 'vm_id': 'test', 'vm_state': 'STOPPED', 'endpoint_url': 'example.invalid'},
])
def test_probe_never_leases_or_wakes_workspace(session, monkeypatch):
    client = pc.HatchProtocolClient({'hatch_sess': 'offline'})
    calls = []
    def http(method, url, body=None):
        calls.append((method, url))
        return session
    monkeypatch.setattr(client, '_http', http)
    async def run():
        try:
            with pytest.raises(pc.WorkspaceNotReady) as error:
                await client.connect(allow_wake=False)
            assert error.value.code in ('workspace_unassigned', 'workspace_not_ready')
        finally:
            await client.close()
    asyncio.run(run())
    assert len(calls) == 1 and calls[0][0] == 'GET' and '/api/session' in calls[0][1]


@pytest.mark.parametrize('vm_state', ['RUNNING', 'UNKNOWN'])
def test_http_and_noise_use_same_proxy_and_never_environment(monkeypatch, vm_state):
    cfg = {'server': 'http://127.0.0.1:1', 'username': 'user', 'password': 'secret'}
    client = pc.HatchProtocolClient({'hatch_sess': 'offline'}, proxy=cfg)
    assert client._http_session.trust_env is False
    http_options, relay_configs, ws_options = [], [], []
    class Result:
        status_code = 200
        content = b'{}'
        headers = {}
        def __init__(self, value): self.value = value
        def json(self): return self.value
    def request(method, url, **options):
        http_options.append(options)
        if '/api/session' in url:
            return Result({'status':'assigned', 'vm_id':'offline', 'vm_state':vm_state, 'endpoint_url':'offline.invalid'})
        assert '/api/hatch/token' in url
        return Result({'token':'offline'})
    class Relay:
        url = 'http://127.0.0.1:2'
        def __init__(self, config): relay_configs.append(config)
        def close(self): pass
    async def ws(url, **options):
        ws_options.append(options)
        raise OSError('offline stop before handshake')
    monkeypatch.setattr(client._http_session, 'request', request)
    monkeypatch.setattr(pc, 'HTTPProxyRelay', Relay)
    monkeypatch.setattr(pc.websockets, 'connect', ws)
    async def run():
        try:
            with pytest.raises(MuseGenerationError):
                await client.connect(allow_wake=False)
        finally:
            await client.close()
    asyncio.run(run())
    assert len(http_options) == 2 and len(relay_configs) == 1
    assert all(o['proxies']['https'] == 'http://user:secret@127.0.0.1:1' for o in http_options)
    assert relay_configs[0] == cfg and ws_options[0]['proxy'] == Relay.url


def test_wake_429_propagates_instead_of_being_swallowed(monkeypatch):
    class Result:
        status_code = 200
        headers = {}
        cookies = []
        def json(self): return {'status':'assigned', 'vm_id':'offline', 'vm_state':'STOPPED'}
    class Limited(Result):
        status_code = 429
        headers = {'Retry-After':'123'}
    monkeypatch.setattr(requests, 'get', lambda *a, **kw: Result())
    monkeypatch.setattr(requests, 'post', lambda *a, **kw: Limited())
    with pytest.raises(UpstreamHTTPError) as raised:
        MuseEngine.renew_session_http({'hatch_sess':'offline'}, wake_vm=True)
    assert raised.value.status_code == 429 and raised.value.retry_after == 123


def read_exact(sock, size):
    return HTTPProxyRelay._read_exact(sock, size)


class ProxyHandler(socketserver.BaseRequestHandler):
    def handle(self):
        conn = self.request
        conn.settimeout(3)
        if self.server.tls:
            conn = self.server.tls.wrap_socket(conn, server_side=True)
        try:
            if self.server.socks:
                assert read_exact(conn, 3) == b'\x05\x01\x02'
                conn.sendall(b'\x05\x02')
                version, length = read_exact(conn, 2)
                user = read_exact(conn, length)
                password = read_exact(conn, read_exact(conn, 1)[0])
                self.server.seen.append((user, password))
                conn.sendall(b'\x01\x00')
                assert read_exact(conn, 4) == b'\x05\x01\x00\x03'
                host = read_exact(conn, read_exact(conn, 1)[0])
                port = int.from_bytes(read_exact(conn, 2), 'big')
                self.server.seen.append((host, port))
                conn.sendall(b'\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x50')
            head = bytearray()
            while not head.endswith(b'\r\n\r\n'):
                chunk = conn.recv(1)
                if not chunk: return
                head.extend(chunk)
            self.server.seen.append(bytes(head))
            if head.startswith(b'CONNECT'):
                conn.sendall(b'HTTP/1.1 200 Connection Established\r\n\r\n')
                conn.sendall(read_exact(conn, 4))
            else:
                conn.sendall(b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 11\r\nConnection: close\r\n\r\n{"ok":true}')
        except Exception as exc:
            self.server.errors.append(type(exc).__name__)
        finally:
            conn.close()


@contextmanager
def proxy_server(*, tls=None, socks=False):
    server = socketserver.ThreadingTCPServer(('127.0.0.1', 0), ProxyHandler)
    server.daemon_threads = True
    server.tls, server.socks, server.seen, server.errors = tls, socks, [], []
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval':0.01}, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown(); server.server_close(); thread.join(timeout=2)


@pytest.fixture
def tls_context(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'localhost')])
    import ipaddress
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now-timedelta(minutes=1))
            .not_valid_after(now+timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]), critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True).sign(key, hashes.SHA256()))
    certfile, keyfile = tmp_path/'cert.pem', tmp_path/'key.pem'
    certfile.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    keyfile.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certfile, keyfile)
    return context, certfile


@pytest.mark.parametrize('scheme', ['http', 'https', 'socks5'])
def test_real_proxy_http_route_authentication_and_no_direct(scheme, tls_context, monkeypatch):
    tls, certfile = tls_context
    original = ssl.create_default_context
    monkeypatch.setattr(ssl, 'create_default_context', lambda: original(cafile=str(certfile)))
    with proxy_server(tls=tls if scheme=='https' else None, socks=scheme=='socks5') as server:
        cfg = {'server':f'{scheme}://127.0.0.1:{server.server_address[1]}', 'username':'alice', 'password':'offline-password'}
        monkeypatch.setenv('HTTP_PROXY', 'http://127.0.0.1:1')
        with requests.Session() as session, request_proxy_context(cfg) as options:
            session.trust_env = False
            response = session.get('http://upstream.invalid/readonly', timeout=3, verify=str(certfile), **options)
            assert response.json() == {'ok':True}
        assert not server.errors
        if scheme == 'socks5':
            assert server.seen[:2] == [(b'alice', b'offline-password'), (b'upstream.invalid', 80)]
        else:
            assert b'Proxy-Authorization: Basic ' in server.seen[0]


@pytest.mark.parametrize('scheme', ['http', 'https'])
def test_real_websocket_connect_tunnel_preserves_proxy_tls(scheme, tls_context, monkeypatch):
    tls, certfile = tls_context
    original = ssl.create_default_context
    monkeypatch.setattr(ssl, 'create_default_context', lambda: original(cafile=str(certfile)))
    with proxy_server(tls=tls if scheme == 'https' else None) as server:
        relay = HTTPProxyRelay({'server':f'{scheme}://127.0.0.1:{server.server_address[1]}', 'username':'u', 'password':'p'})
        try:
            with socket.create_connection(relay.server.server_address, timeout=3) as conn:
                conn.sendall(b'CONNECT upstream.invalid:443 HTTP/1.1\r\nHost: upstream.invalid:443\r\n\r\n')
                head = b''
                while not head.endswith(b'\r\n\r\n'): head += read_exact(conn, 1)
                assert head.startswith(b'HTTP/1.1 200')
                conn.sendall(b'ping')
                assert read_exact(conn, 4) == b'ping'
            assert b'Proxy-Authorization: Basic dTpw' in server.seen[0]
            assert not server.errors
        finally:
            relay.close()
        assert not relay.thread.is_alive()


def test_https_default_port():
    assert normalize_proxy_dict({'server':'https://proxy.example'})['server'] == 'https://proxy.example:443'
