"""Actual Uvicorn process, login, configuration, key authentication and restart."""
import os
import secrets
import signal
import socket
import subprocess
import sys
import time

import httpx


def test_service_process_restart_preserves_keys_and_recovers_tasks(database_url, tmp_path):
    with socket.socket() as reserved:
        reserved.bind(('127.0.0.1', 0))
        port = reserved.getsockname()[1]
    env = {**os.environ, 'DATABASE_URL': database_url, 'MUSE_DATA_DIR': str(tmp_path/'data'),
           'HOST': '127.0.0.1', 'PORT': str(port), 'ADMIN_USER': 'smoke-admin',
           'ADMIN_PASSWORD': secrets.token_hex(24), 'SESSION_SECRET': secrets.token_hex(32),
           'SIGNUP_CREDENTIALS_KEY': secrets.token_hex(32), 'LEGACY_MODULES_ENABLED': 'false',
           'PROXY_SCHEDULED_KEEPALIVE': 'false', 'ENGINE_BACKEND': 'protocol',
           'MUSE_PROXY_KEY': '', 'PROXY_API_KEYS': '',
           'REDIS_URL': os.environ.get('TEST_REDIS_URL', ''),
           'REDIS_NAMESPACE': 'smoke-'+secrets.token_hex(12)}
    client = httpx.Client(base_url=f'http://127.0.0.1:{port}', timeout=4)
    log = (tmp_path/'server.log').open('w')
    process = None
    def start():
        p = subprocess.Popen([sys.executable, '-m', 'app.main'], env=env, stdout=log, stderr=log)
        try:
            deadline = time.monotonic()+20
            readiness = None
            while time.monotonic() < deadline:
                assert p.poll() is None, 'Service failed to start; inspect isolated server.log'
                try:
                    response = client.get('/readyz')
                    readiness = response.json()
                    if response.status_code == 200: return p
                except httpx.TransportError: pass
                time.sleep(0.05)
            raise AssertionError(f'Service did not become ready: {readiness}')
        except BaseException:
            p.terminate(); p.wait(timeout=10)
            raise
    def stop(p):
        before = (tmp_path/'server.log').read_text()
        p.terminate()
        try: p.wait(timeout=10)
        except subprocess.TimeoutExpired: p.kill(); p.wait(); raise
        # Uvicorn re-raises SIGTERM after completing its shutdown handlers.
        assert p.returncode in (0, -signal.SIGTERM)
        assert 'Application shutdown complete.' in (tmp_path/'server.log').read_text()[len(before):]
    try:
        process = start()
        assert client.get('/healthz').status_code == 200
        assert client.get('/api/settings').status_code == 401
        assert client.post('/api/login', json={'user':'smoke-admin','password':env['ADMIN_PASSWORD']}).status_code == 200
        response = client.patch('/api/settings', json={'per_key_concurrency':3, 'image_concurrency':2})
        assert response.status_code == 200
        assert response.json()['config']['image_concurrency'] == 2
        key = client.post('/api/settings/keys', json={'name':'restart-test','quota_total':10}).json()['item']
        token = key['token']
        assert token not in client.get('/api/settings/keys').text
        assert client.get('/v1/models', headers={'Authorization':'Bearer '+token}).status_code == 200
        stop(process); process = None
        # Simulate an interrupted accepted task without calling any upstream.
        code = "from app.task_repository import create; print(create('image','restart-test')[0]['id'])"
        made = subprocess.run([sys.executable, '-c', code], env=env, capture_output=True, text=True, timeout=10)
        assert made.returncode == 0
        tid = made.stdout.strip()
        process = start()
        assert client.get('/v1/models', headers={'Authorization':'Bearer '+token}).status_code == 200
        assert client.get('/api/settings').json()['config']['per_key_concurrency'] == 3
        code = "import sys; from app.task_repository import get; t=get(sys.argv[1]); print(t['status'],t['error_code'])"
        checked = subprocess.run([sys.executable, '-c', code, tid], env=env, capture_output=True, text=True, timeout=10)
        assert checked.returncode == 0
        assert checked.stdout.strip() == 'failed server_restarted'
    finally:
        if process is not None: stop(process)
        client.close(); log.close()
