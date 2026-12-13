"""Exercise a local image in two fresh Compose projects, with disposable data only."""
from __future__ import annotations

import argparse
import os
import secrets
import shutil
import socket
import subprocess
import tempfile
from pathlib import Path

import httpx

from scripts.init_deployment import create

ROOT = Path(__file__).resolve().parents[1]
NAME = "m15-release-test.png"

# Run inside the test container so fixtures use the image's own schema and repositories.
SEED = """
import sys
from pathlib import Path
from PIL import Image
from app import api_keys, media_access, task_repository, usage
from app.db import get_db
from app.runtime_settings import set_overrides

kid = int(sys.argv[1])
image = Path('/app/data/media/m15-release-test.png')
image.parent.mkdir(exist_ok=True)
Image.new('RGB', (2, 2), 'blue').save(image)
owner = f'key:{kid}'
media_access.register(image.name, owner)
task, _ = task_repository.create('image', 'release test', owner_id=owner)
task_repository.update(task['id'], status='completed', result={'filename': image.name})
with get_db() as conn:
    key = conn.execute('SELECT * FROM api_keys WHERE id=?', (kid,)).fetchone()
    usage.reserve(conn, key, 'muse-spark', 'stream_release_test', 'stream')
set_overrides({'proxies': 'offline-test-value'})
print(task['id'])
"""


def require(ok: bool, message: str) -> None:
    if not ok:
        raise RuntimeError(message)


def verify(image: str, postgres: str, redis: str) -> None:
    # No inherited Compose file, deployment credentials, .env or published database ports.
    env = {k: os.environ[k] for k in ('PATH', 'HOME', 'TMPDIR') if k in os.environ}
    context = subprocess.check_output(['docker', 'context', 'inspect', '--format',
                                       '{{.Endpoints.docker.Host}}'], env=env, text=True)
    require(context.strip().startswith('unix://'), 'Run with a local Unix Docker context')
    env.update(GATEWAY_IMAGE=image, POSTGRES_IMAGE=postgres, REDIS_IMAGE=redis,
               MEDIA_AUTH_REQUIRED='true', SUCCESS_ACCOUNTING_ENABLED='false')
    for ref in (image, postgres, redis):
        subprocess.run(['docker', 'image', 'inspect', ref], env=env,
                       stdout=subprocess.DEVNULL, check=True)
    with tempfile.TemporaryDirectory(prefix='muse-release-') as folder:
        root = Path(folder)
        config = create(root / 'source.env')
        values = dict(line.split('=', 1) for line in config.read_text().splitlines())
        restore = root / 'restore.env'
        shutil.copy2(config, restore)
        # Compose creates a separate network per random project. Use its standard
        # loopback publication so this drill also checks the host HTTP endpoint.
        projects = []
        project = 'muse-check-' + secrets.token_hex(8)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        base = f'http://127.0.0.1:{port}'
        env.update(GATEWAY_PORT=str(port), PUBLIC_BASE=base)

        def compose(*args: str, payload: bytes | None = None) -> bytes:
            cmd = ['docker', 'compose', '-p', projects[-1], '--env-file', str(config),
                   '-f', str(ROOT / 'docker-compose.yml'), *args]
            return subprocess.run(cmd, env=env, input=payload, check=True, timeout=180,
                                  stdout=subprocess.PIPE).stdout

        def start() -> None:
            compose('up', '--wait', '--wait-timeout', '120', '--no-build', '--pull', 'never')

        def login(client: httpx.Client) -> None:
            require(client.get('/readyz').json()['ok'], 'readiness failed')
            require(client.get('/healthz').json()['database_backend'] == 'postgresql', 'wrong DB')
            client.post('/api/login', json={'user': 'admin', 'password': values['ADMIN_PASSWORD']}).raise_for_status()
            cfg = client.get('/api/settings/summary').raise_for_status().json()
            require(cfg['coordination_backend'] == 'redis' and cfg['media_auth_required'], 'bad runtime')
            require(cfg['success_accounting_enabled'] == (env['SUCCESS_ACCOUNTING_ENABLED'] == 'true'),
                    'unexpected accounting policy')

        def check_readback(client: httpx.Client) -> None:
            headers = {'Authorization': 'Bearer ' + key['token']}
            client.get('/v1/models', headers=headers).raise_for_status()
            task = client.get('/v1/images/tasks/' + tid, headers=headers).raise_for_status().json()
            require(task['status'] == 'completed', 'missing completed task')
            media = client.get('/v1/media/' + NAME, headers=headers).raise_for_status()
            require(media.content == original, 'media bytes differ')

        def stop_project() -> None:
            compose('down', '--volumes', '--timeout', '45')
            projects.pop()

        try:
            projects.append(project + '-source')
            start()
            with httpx.Client(base_url=base, trust_env=False, timeout=20) as client:
                login(client)
                key = client.post('/api/settings/keys', json={'name': 'release-test', 'quota_total': 2}
                                  ).raise_for_status().json()['item']
                tid = compose('exec', '-T', 'gateway', 'python', '-c', SEED, str(key['id'])).decode().strip()
                original = client.get('/v1/media/' + NAME).raise_for_status().content
                require(original.startswith(b'\x89PNG'), 'missing PNG')
                check_readback(client)
            print('PASS fresh deployment, Key, task, media and default policy', flush=True)
            compose('stop', 'gateway')
            dump = compose('exec', '-T', 'postgres', 'pg_dump', '-U', 'muse', '-d', 'muse', '-Fc')
            tar = ('run', '--rm', '--no-deps', '-T', '--entrypoint', 'tar', 'gateway', '-C', '/app/data')
            media_archive = compose(*tar, '-cf', '-', '.')
            require(dump.startswith(b'PGDMP') and bool(media_archive), 'empty backup')
            stop_project()
            config = restore
            projects.append(project + '-restored')
            env['SUCCESS_ACCOUNTING_ENABLED'] = 'true'
            compose('up', '--wait', '--no-build', '--pull', 'never', 'postgres', 'redis')
            compose('exec', '-T', 'postgres', 'pg_restore', '-U', 'muse', '-d', 'muse',
                    '--exit-on-error', '--single-transaction', payload=dump)
            compose(*tar, '-xmf', '-', payload=media_archive)
            start()
            compose('exec', '-T', 'gateway', 'python', '-c',
                    "from app.runtime_settings import load_overrides; "
                    "raise SystemExit(load_overrides()['proxies'] != 'offline-test-value')")
            with httpx.Client(base_url=base, trust_env=False, timeout=20) as client:
                check_readback(client)
                login(client)
                item = client.get('/api/settings/keys').raise_for_status().json()['items'][0]
                require(item['id'] == key['id'] and item['reserved'] == item['unresolved'] == 1,
                        'interrupted stream was not recovered')
                client.post('/api/settings/usage/stream_release_test/resolve',
                            json={'outcome': 'released', 'note': 'offline drill'}).raise_for_status()
            env['SUCCESS_ACCOUNTING_ENABLED'] = 'false'
            start()
            with httpx.Client(base_url=base, trust_env=False, timeout=20) as client:
                login(client)
                check_readback(client)
                item = client.get('/api/settings/keys').raise_for_status().json()['items'][0]
                require(item['reserved'] == item['quota_used'] == item['unresolved'] == 0,
                        'reconciliation did not persist')
            print('PASS clean restore, settings decryption, reconciliation and switch rollback', flush=True)
        finally:
            if projects:
                stop_project()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', required=True)
    parser.add_argument('--postgres', default='postgres:15')
    parser.add_argument('--redis', default='redis:7-alpine')
    args = parser.parse_args()
    verify(args.image, args.postgres, args.redis)
