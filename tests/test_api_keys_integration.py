"""Real SQLite/API lifecycle and admission limits, with no upstream requests."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from fastapi.responses import StreamingResponse
from starlette.middleware.sessions import SessionMiddleware

from app import api_keys, config
from app.db import init_db, get_db
from app.muse_engine import service, tasks
from app.muse_engine.scheduler import QueueFull
from app.routers import v1, settings as settings_router, admin_auth


@pytest.fixture
def client(tmp_path, monkeypatch, database_url):
    cfg = config.Settings(_env_file=None, database_url=database_url, admin_user='admin', admin_password='test-password', charge_on_upstream_error=False)
    monkeypatch.setattr(config, '_base_settings', lru_cache(maxsize=1)(lambda: cfg))
    init_db()
    monkeypatch.setattr(tasks, '_path', lambda: tmp_path / 'tasks.json')
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key='test-only')
    app.include_router(v1.router)
    app.include_router(settings_router.router, prefix='/api')
    app.include_router(admin_auth.router)
    with TestClient(app) as client:
        client.test_app = app
        client.cfg = cfg
        yield client


def auth(token):
    return {'Authorization': f'Bearer {token}'}


def login(client):
    assert client.post('/api/login', json={'user': 'admin', 'password': 'test-password'}).status_code == 200


def test_key_lifecycle_and_validation(client):
    assert client.post('/api/settings/keys', json={}).status_code == 401
    login(client)
    for payload in ({'quota_total': -1}, {'daily_limit': -1}, {'expires_at': 'invalid'}):
        assert client.post('/api/settings/keys', json=payload).status_code == 422
    r = client.post('/api/settings/keys', json={'name': 'relay', 'models_allow': ['muse-spark'], 'quota_total': 10})
    assert r.status_code == 200
    k = r.json()['item']; kid = k['id']; token = k['token']
    listing = client.get('/api/settings/keys').json()['items']
    assert all('token' not in x and 'token_hash' not in x for x in listing)
    assert token not in str(listing)
    assert [m['id'] for m in client.get('/v1/models', headers=auth(token)).json()['data']] == ['muse-spark']
    rotated = client.post(f'/api/settings/keys/{kid}/rotate').json()['item']
    assert rotated['quota_total'] == 10
    assert client.get('/v1/models', headers=auth(token)).status_code == 401
    token = rotated['token']
    assert client.patch(f'/api/settings/keys/{kid}', json={'enabled': False}).status_code == 200
    assert client.get('/v1/models', headers=auth(token)).status_code == 403
    client.patch(f'/api/settings/keys/{kid}', json={'enabled': True, 'expires_at': '2000-01-01T00:00:00Z'})
    assert client.get('/v1/models', headers=auth(token)).status_code == 403
    client.patch(f'/api/settings/keys/{kid}', json={'expires_at': None})
    assert client.get('/v1/models', headers=auth(token)).status_code == 200
    assert client.delete(f'/api/settings/keys/{kid}').status_code == 200
    assert client.get('/v1/models', headers=auth(token)).status_code == 401


@pytest.mark.parametrize('path,body,status', [
    ('/v1/chat/completions', {'messages': []}, 403),
    ('/v1/videos', {'prompt': 'x'}, 403),
    ('/v1/videos/generations', {'prompt': 'x', 'model': 'muse-image'}, 400),
    ('/v1/images/generations', {'prompt': 'x', 'model': 'muse-spark'}, 400),
    ('/v1/chat/completions', [], 400),
])
def test_whitelist_and_endpoint_model_cannot_be_bypassed(client, path, body, status):
    k = api_keys.create_key(models_allow=['muse-image'])
    r = client.post(path, json=body, headers=auth(k['token']))
    assert r.status_code == status
    assert api_keys.get_key(k['id'])['quota_used'] == 0


def test_multipart_checks_whitelist_before_processing_files(client):
    k = api_keys.create_key(models_allow=['muse-spark'])
    r = client.post('/v1/images/edits', headers=auth(k['token']), data={'prompt': 'x'}, files={'image': ('x.png', b'offline', 'image/png')})
    assert r.status_code == 403
    assert api_keys.get_key(k['id'])['quota_used'] == 0


def test_atomic_quota_under_parallel_http_requests(client, monkeypatch):
    k = api_keys.create_key(quota_total=3, daily_limit=2)
    calls = []
    async def fake_chat(body):
        calls.append(body)
        await asyncio.sleep(.02)
        return {'choices': []}
    monkeypatch.setattr(service, 'chat_completions', fake_chat)
    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client.test_app), base_url='http://test', headers=auth(k['token'])) as c:
            result = await asyncio.gather(*[c.post('/v1/chat/completions', json={'messages': [{'role': 'user', 'content': 'hi'}]}) for _ in range(30)])
            assert sum(r.status_code == 200 for r in result) == 2
            assert sum(r.status_code == 429 for r in result) == 28
            assert (await c.get('/v1/models')).status_code == 200
            # Exhaustion must not prevent looking up a task.
            assert (await c.get('/v1/images/tasks/unknown')).status_code == 404
    asyncio.run(exercise())
    assert len(calls) == 2
    assert api_keys.get_key(k['id'])['quota_used'] == 2


def test_database_atomic_reservations_and_daily_rollover(client, monkeypatch):
    k = api_keys.create_key(quota_total=100, daily_limit=5)
    stale = api_keys.lookup_by_token(k['token'])
    stale['daily_reset_on'] = '2000-01-01'
    def reserve(_):
        try:
            api_keys.reserve_call(k['id'], k['token'], 'muse-spark')
            api_keys._ensure_daily(stale)
            return True
        except HTTPException as exc:
            assert exc.status_code == 429
            return False
    with ThreadPoolExecutor(max_workers=16) as pool:
        assert sum(pool.map(reserve, range(40))) == 5
    assert api_keys.get_key(k['id'])['daily_used'] == 5
    yesterday = api_keys._today()
    monkeypatch.setattr(api_keys, '_today', lambda: '2099-01-01')
    api_keys.reserve_call(k['id'], k['token'], 'muse-spark')
    api_keys.refund_call(k['id'], yesterday)
    row = api_keys.get_key(k['id'])
    assert row['daily_used'] == 1 and row['quota_used'] == 5


def test_key_reservation_does_not_borrow_nested_connections(client, monkeypatch):
    # Fail immediately rather than waiting ten seconds for pool exhaustion.
    # Applies to both SQLite and the actual PostgreSQL adapter.
    from contextlib import contextmanager
    from app import runtime_settings
    original = api_keys.get_db
    inside = False

    @contextmanager
    def single_connection():
        nonlocal inside
        assert not inside, 'reservation borrowed another connection while holding its transaction'
        inside = True
        try:
            with original() as conn:
                yield conn
        finally:
            inside = False

    key = api_keys.create_key(quota_total=1)
    monkeypatch.setattr(api_keys, 'get_db', single_connection)
    # get_settings historically swallowed read errors and fell back to env,
    # so intercept hash_token itself to ensure this regression cannot hide.
    original_hash = api_keys.hash_token
    def checked_hash(token):
        assert not inside, 'key hash must resolve settings outside the reservation transaction'
        return original_hash(token)
    monkeypatch.setattr(api_keys, 'hash_token', checked_hash)
    monkeypatch.setattr(runtime_settings, 'get_db', single_connection)
    api_keys.reserve_call(key['id'], key['token'], 'muse-spark')
    assert api_keys.get_key(key['id'])['quota_used'] == 1


def test_many_reservations_share_a_small_postgres_pool(client):
    if not client.cfg.database_url.startswith(('postgresql://','postgres://')):
        pytest.skip('PostgreSQL pool regression')
    from app.postgres import pool
    pool(client.cfg.database_url).resize(min_size=0, max_size=2)
    key = api_keys.create_key(quota_total=50)
    with ThreadPoolExecutor(max_workers=50) as workers:
        futures = [workers.submit(api_keys.reserve_call, key['id'], key['token'], 'muse-spark')
                   for _ in range(50)]
        for future in futures:
            assert future.result(timeout=5)
    assert api_keys.get_key(key['id'])['quota_used'] == 50


@pytest.mark.parametrize('failure,expected', [(QueueFull('full'), 429), (RuntimeError('upstream'), 502)])
def test_rejected_calls_refund_quota(client, monkeypatch, failure, expected):
    k = api_keys.create_key(quota_total=1)
    async def fail(body):
        raise failure
    monkeypatch.setattr(service, 'chat_completions', fail)
    r = client.post('/v1/chat/completions', json={}, headers=auth(k['token']))
    assert r.status_code == expected
    assert api_keys.get_key(k['id'])['quota_used'] == 0
    if expected == 502:
        client.cfg.charge_on_upstream_error = True
        assert client.post('/v1/chat/completions', json={}, headers=auth(k['token'])).status_code == 502
        assert api_keys.get_key(k['id'])['quota_used'] == 1


def test_stream_counts_once(client, monkeypatch):
    k = api_keys.create_key(quota_total=1)
    async def fake_chat(body):
        async def chunks():
            yield 'data: hello\n\n'
            yield 'data: [DONE]\n\n'
        return StreamingResponse(chunks(), media_type='text/event-stream')
    monkeypatch.setattr(service, 'chat_completions', fake_chat)
    r = client.post('/v1/chat/completions', json={'stream': True}, headers=auth(k['token']))
    assert r.status_code == 200 and '[DONE]' in r.text
    assert api_keys.get_key(k['id'])['quota_used'] == 1


def test_idempotency_is_scoped_and_only_new_task_charges(client, monkeypatch):
    # Stop at queue admission: no engine or Muse account is used.
    monkeypatch.setattr(service, '_submit_generation', lambda *a, **kw: __import__('concurrent.futures').futures.Future())
    a, b = api_keys.create_key(quota_total=1), api_keys.create_key(quota_total=1)
    payload = {'prompt': 'offline'}
    def post(k, body=payload):
        return client.post('/v1/images/tasks', json=body, headers={**auth(k['token']), 'Idempotency-Key': 'same-id'})
    first = post(a)
    assert first.status_code == 202, first.text
    retry = post(a)
    assert retry.status_code == 202 and retry.json()['id'] == first.json()['id']
    other = post(b)
    assert other.status_code == 202 and other.json()['id'] != first.json()['id']
    assert post(a, {'prompt': 'different'}).status_code == 409
    assert api_keys.get_key(a['id'])['quota_used'] == 1
    assert api_keys.get_key(b['id'])['quota_used'] == 1


def test_zero_quota_and_environment_key_compatibility(client, monkeypatch):
    k = api_keys.create_key(quota_total=0)
    assert client.get('/v1/models', headers=auth(k['token'])).status_code == 200
    assert client.post('/v1/chat/completions', headers=auth(k['token']), json={}).status_code == 429
    assert client.get('/v1/models', headers=auth(client.cfg.muse_proxy_key)).status_code == 200
