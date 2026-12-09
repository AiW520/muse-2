"""Exercise the actual oss2 SDK against a local HTTP emulator, no cloud account."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import threading
from urllib.parse import urlsplit, unquote

import pytest

from app.storage_clients import OSSClient
from app.object_storage import StorageError


@pytest.fixture
def oss_server():
    state = {'objects':{}, 'versioning':'', 'acl':'public-read', 'worm':False, 'headers':{}}
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def respond(self, status=200, body=b'', **headers):
            self.send_response(status)
            self.send_header('Content-Length', str(len(body)))
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            if self.command != 'HEAD':
                self.wfile.write(body)
        def do_GET(self):
            self.path = unquote(self.path)
            query = urlsplit(self.path).query.split('=')[0]
            if query == 'versioning':
                self.respond(body=f'<VersioningConfiguration><Status>{state["versioning"]}</Status></VersioningConfiguration>'.encode())
            elif query == 'acl':
                self.respond(body=f'<AccessControlPolicy><Owner><ID>owner</ID><DisplayName>test</DisplayName></Owner><AccessControlList><Grant>{state["acl"]}</Grant></AccessControlList></AccessControlPolicy>'.encode())
            elif query == 'worm':
                if state['worm']:
                    self.respond(body=b'<WormConfiguration><WormId>id</WormId><State>Locked</State><CreationDate>2026-12-09T00:00:00Z</CreationDate><RetentionPeriodInDays>1</RetentionPeriodInDays></WormConfiguration>')
                else:
                    self.respond(404, b'<Error><Code>NoSuchWORMConfiguration</Code><Message>none</Message></Error>')
            elif self.path in state['objects']:
                self.respond(body=state['objects'][self.path])
            else:
                self.respond(404, b'<Error><Code>NoSuchKey</Code></Error>')
        def do_HEAD(self):
            self.path = unquote(self.path)
            if self.path in state['objects']:
                self.respond(body=state['objects'][self.path])
            else:
                self.respond(404, **{'x-oss-error-code':'NoSuchKey'})
        def do_PUT(self):
            self.path = unquote(self.path)
            state['headers'][self.path] = dict(self.headers)
            state['objects'][self.path] = self.rfile.read(int(self.headers['Content-Length']))
            self.respond(200, ETag='"fake-etag"')
        def do_DELETE(self):
            self.path = unquote(self.path)
            state['objects'].pop(self.path, None)
            self.respond(204)
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f'http://127.0.0.1:{server.server_port}', state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)


def make_client(endpoint):
    return OSSClient({'endpoint':endpoint,'bucket':'offline-bucket','access_key':'test-id','secret_key':'test-secret'})


def test_actual_sdk_http_put_head_anonymous_get_and_delete(oss_server, tmp_path):
    endpoint, state = oss_server
    client = make_client(endpoint)
    try:
        client.validate_bucket()
        path = tmp_path/'image.png'
        path.write_bytes(b'image-content-for-emulator')
        client.put('generated/image.png', path, 'image/png')
        assert client.head('generated/image.png') == path.stat().st_size
        from app.object_storage import _anonymous_check
        _anonymous_check(endpoint+'/offline-bucket/generated/image.png', path.read_bytes())
        headers = next(iter(state['headers'].values()))
        assert headers['Content-Type'] == 'image/png'
        assert headers['Cache-Control'] == 'no-store'
        assert headers['x-oss-object-acl'] == 'default'
        client.delete('generated/image.png')
        client.delete('generated/image.png')  # idempotent cleanup
        assert not state['objects']
    finally:
        client.close()


@pytest.mark.parametrize('field,value', [('versioning','Enabled'),('versioning','Suspended'),('acl','public-read-write'),('acl','private'),('worm',True)])
def test_sdk_rejects_unsafe_bucket_properties(oss_server, field, value):
    endpoint, state = oss_server
    state[field] = value
    client = make_client(endpoint)
    try:
        with pytest.raises(StorageError):
            client.validate_bucket()
    finally:
        client.close()
