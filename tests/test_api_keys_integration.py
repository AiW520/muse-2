"""Real SQLite/API lifecycle and admission limits, with no upstream requests."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware

from app import api_keys, config, task_repository
from app.db import get_db, init_db
from app.muse_engine import service, tasks
from app.muse_engine.scheduler import QueueFull
from app.routers import admin_auth, v1
from app.routers import settings as settings_router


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


@pytest.mark.parametrize("change", [{"response_format": "b64_json"}, {"timeout": 12}])
def test_idempotency_rejects_changed_delivery_parameters(client, monkeypatch, change):
    from concurrent.futures import Future
    monkeypatch.setattr(service, "_submit_generation", lambda *args, **kwargs: Future())
    key = api_keys.create_key()
    headers = {**auth(key["token"]), "Idempotency-Key": "delivery-parameters"}
    first = client.post("/v1/images/tasks", json={"prompt": "offline"}, headers=headers)
    replay = client.post("/v1/images/tasks", json={"prompt": "offline", **change}, headers=headers)
    assert first.status_code == 202
    assert replay.status_code == 409
    assert api_keys.get_key(key["id"])["quota_used"] == 1


@pytest.mark.parametrize("path,kind", [("/v1/images/generations", "image"), ("/v1/videos", "video")])
def test_async_acceptance_log_commits_with_owner_and_follows_terminal_state(
    client, monkeypatch, path, kind,
):
    from concurrent.futures import Future
    future = Future()
    monkeypatch.setattr(service, "_submit_generation", lambda *args, **kwargs: future)
    key = api_keys.create_key()
    headers = auth(key["token"])
    accepted = client.post(path, json={"prompt": "offline", "async": True}, headers=headers)
    assert accepted.status_code == (202 if kind == "image" else 200)
    task_id = accepted.json()["id"]
    with get_db() as conn:
        log = conn.execute(
            "SELECT * FROM call_logs WHERE upstream_task_id=?", (task_id,),
        ).fetchone()
    assert log is not None and log["status"] is None
    task = task_repository.get(task_id)
    assert task["owner_id"] == f"key:{key['id']}"
    future.set_exception(RuntimeError("offline executor failed"))
    with get_db() as conn:
        log = conn.execute(
            "SELECT status,error FROM call_logs WHERE upstream_task_id=?", (task_id,),
        ).fetchone()
    task = task_repository.get(task_id)
    assert task["status"] == "failed"
    assert log["status"] == 503
    assert "offline executor failed" in log["error"]
    assert api_keys.get_key(key["id"])["quota_used"] == 1


def test_new_task_and_media_are_scoped_and_public_task_hides_internal_fields(
    client, monkeypatch, tmp_path,
):
    from concurrent.futures import Future

    from app import media_access
    from app.muse_engine import service

    monkeypatch.setattr(service, "_submit_generation", lambda *args, **kwargs: Future())
    first, second = api_keys.create_key(), api_keys.create_key()
    headers = auth(first["token"])
    created = client.post("/v1/images/tasks", json={"prompt": "offline"}, headers=headers)
    task_id = created.json()["id"]
    assert client.get(f"/v1/images/tasks/{task_id}", headers=auth(second["token"])).status_code == 404
    assert client.get(f"/v1/images/tasks/{task_id}", headers=headers).status_code == 200

    legacy, _ = task_repository.create("video", "legacy task", status="queued")
    assert client.get(f"/v1/videos/{legacy['id']}", headers=auth(second["token"])).status_code == 200

    media = "m15-private.png"
    media_access.register(media, f"key:{first['id']}")
    media_path = tmp_path / media
    media_path.write_bytes(b"private")
    monkeypatch.setattr(service, "media_path", lambda _: str(media_path))
    assert client.get(f"/v1/media/{media}", headers=auth(second["token"])).status_code == 404
    own = client.get(f"/v1/media/{media}", headers=headers)
    assert own.status_code == 200 and own.content == b"private"

    completed, _ = task_repository.create(
        "image", "private task", owner_id=f"key:{first['id']}",
        result={"filename": media, "path": "/private/local/path", "url": "/v1/media/" + media},
        account="private account", log=[{"msg": "private trace"}],
        attempts=[{"accountId": "private account"}], status="completed",
    )
    task_repository.update(completed["id"], status="completed")
    response = client.get(f"/v1/images/tasks/{completed['id']}", headers=headers)
    assert response.status_code == 200
    assert "/private/" not in response.text and "private account" not in response.text
    assert "attempts" not in response.json() and "log" not in response.json()


def test_zero_quota_and_environment_key_compatibility(client, monkeypatch):
    k = api_keys.create_key(quota_total=0)
    assert client.get('/v1/models', headers=auth(k['token'])).status_code == 200
    assert client.post('/v1/chat/completions', headers=auth(k['token']), json={}).status_code == 429
    assert client.get('/v1/models', headers=auth(client.cfg.muse_proxy_key)).status_code == 200


def test_concurrent_retries_create_one_task_one_log_and_one_charge(client, monkeypatch):
    from concurrent.futures import Future

    submissions = []

    def accept(*args, **kwargs):
        future = Future()
        submissions.append(future)
        return future

    monkeypatch.setattr(service, "_submit_generation", accept)
    key = api_keys.create_key(quota_total=1)
    headers = {**auth(key["token"]), "Idempotency-Key": "same-delivery"}

    async def exercise():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=client.test_app), base_url="http://test",
        ) as api:
            return await asyncio.gather(*[
                api.post("/v1/images/tasks", json={"prompt": "offline"}, headers=headers)
                for _ in range(50)
            ])

    responses = asyncio.run(exercise())
    assert {response.status_code for response in responses} == {202}
    assert len({response.json()["id"] for response in responses}) == 1
    assert len(submissions) == 1
    assert api_keys.get_key(key["id"])["quota_used"] == 1
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM call_logs").fetchone()[0] == 1
    assert task_repository.recover_interrupted() == 1
    with get_db() as conn:
        assert conn.execute("SELECT status FROM call_logs").fetchone()[0] == 503


def test_legacy_idempotent_image_preserves_identity_after_upgrade(client, monkeypatch):
    import hashlib
    import json

    from app.muse_engine.prompts import build_image_prompt

    key = api_keys.create_key(quota_total=0)
    raw = "historic-retry"
    key_hash = hashlib.sha256(json.dumps([str(key["id"]), raw]).encode()).hexdigest()
    prompt = build_image_prompt("legacy", kinds=[], ref_count=0)
    digest = hashlib.sha256(json.dumps(
        {"prompt": prompt, "references": [], "size": None},
        sort_keys=True, ensure_ascii=False,
    ).encode()).hexdigest()
    legacy, _ = task_repository.create(
        "image", "legacy", request_key=key_hash, request_hash=digest,
        image_request_key=key_hash, image_request_hash=digest, response_format="url",
    )
    headers = {**auth(key["token"]), "Idempotency-Key": raw}
    same = client.post("/v1/images/tasks", headers=headers, json={"prompt": "legacy"})
    assert same.status_code == 202 and same.json()["id"] == legacy["id"]
    changed = client.post("/v1/images/tasks", headers=headers,
                          json={"prompt": "legacy", "response_format": "b64_json"})
    assert changed.status_code == 409
    assert api_keys.get_key(key["id"])["quota_used"] == 0


def test_async_status_consistent_during_acceptance_and_failure(client, monkeypatch):
    from concurrent.futures import Future

    from app.routers import generate, records

    client.test_app.include_router(records.router, prefix="/api")
    client.test_app.include_router(generate.router, prefix="/api")
    key = api_keys.create_key()
    future = Future()
    monkeypatch.setattr(service, "_submit_generation", lambda *args, **kwargs: future)
    login(client)
    response = client.post("/v1/images/generations", headers=auth(key["token"]),
                           json={"prompt": "offline", "async": True})
    tid = response.json()["id"]
    pending = client.get("/api/records?status=running").json()["items"]
    assert len(pending) == 1 and pending[0]["upstream_task_id"] == tid
    assert client.get("/api/generate/gallery").json()["items"][0]["running"]
    future.set_exception(RuntimeError("offline failure"))
    assert not client.get("/api/records?status=running").json()["items"]
    assert not client.get("/api/records?status=success").json()["items"]
    assert client.get("/api/records?status=failed").json()["items"][0]["status"] == 503
    item = client.get("/api/generate/gallery").json()["items"][0]
    assert item["upstream_task_id"] == tid and not item["running"] and item["error"]


def test_async_edit_and_video_record_lifecycle(client, monkeypatch):
    from concurrent.futures import Future

    futures = []
    def accept(*args, **kwargs):
        futures.append(Future())
        return futures[-1]

    monkeypatch.setattr(service, '_submit_generation', accept)
    monkeypatch.setattr(service, 'prepare_reference_images', lambda refs: [])
    key = api_keys.create_key()
    other = api_keys.create_key()
    for path, query in [
        ('/v1/images/edits', '/v1/images/tasks/'),
        ('/v1/videos/generations', '/v1/videos/'),
    ]:
        result = client.post(path, json={'prompt': 'offline', 'async': True, 'image': 'offline'},
                             headers=auth(key['token']))
        assert result.status_code in (200, 202)
        tid = result.json()['id']
        assert client.get(query + tid, headers=auth(other['token'])).status_code == 404
        assert client.get(query + tid, headers=auth(key['token'])).status_code == 200
        with get_db() as conn:
            assert conn.execute("SELECT path FROM call_logs WHERE upstream_task_id=?", (tid,)).fetchone()[0] == path
        futures[-1].cancel()
        assert task_repository.get(tid)['status'] == 'failed'


def test_owned_reference_and_media_before_publish(client, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from app import media_access
    from app.muse_engine.engine import MuseEngine

    key = api_keys.create_key()
    other = api_keys.create_key()
    filename = 'm15-sample.png'
    (tmp_path / filename).write_bytes(b'\x89PNG\r\n\x1a\n' + b'\x00' * 32)
    monkeypatch.setattr(service, "media_path", lambda name: str(tmp_path / name))
    url = '/v1/media/' + filename
    assert client.get(url, headers=auth(key['token'])).status_code == 404
    media_access.register(filename, 'key:' + str(key['id']))
    with pytest.raises(ValueError):
        media_access.register(filename, 'key:' + str(other['id']))
    engine = SimpleNamespace(cfg=SimpleNamespace(media_dir=str(tmp_path)))
    engine._normalize_image = lambda ref: MuseEngine._normalize_image(engine, ref)
    monkeypatch.setattr(service, 'get_engine', lambda: engine)
    response = client.post('/v1/images/edits', headers=auth(other['token']),
                           json={'prompt': 'test', 'image': 'https://gateway.invalid' + url})
    assert response.status_code == 404
    assert api_keys.get_key(other['id'])['quota_used'] == 0
    assert client.get(url, headers=auth(key['token'])).content == (tmp_path / filename).read_bytes()


def test_public_media_flag_keeps_task_isolation(client, monkeypatch, tmp_path):
    from app import media_access

    a, b = api_keys.create_key(), api_keys.create_key()
    task, _ = task_repository.create('image', 'owned', owner_id=f"key:{a['id']}")
    filename = 'm15-public.png'
    path = tmp_path / filename
    path.write_bytes(b'public')
    monkeypatch.setattr(service, 'media_path', lambda _: str(path))
    media_access.register(filename, task['owner_id'])
    assert client.get('/v1/media/' + filename).status_code == 401
    client.cfg.media_auth_required = False
    monkeypatch.setattr(media_access, 'owner', lambda _: pytest.fail('public downloads must skip ownership lookup'))
    assert client.get('/v1/media/' + filename).content == b'public'
    assert client.get('/v1/images/tasks/' + task['id'], headers=auth(b['token'])).status_code == 404


def test_success_accounting_last_slot_and_cross_day(client, monkeypatch):
    from concurrent.futures import Future

    client.cfg.success_accounting_enabled = True
    monkeypatch.setattr(service, '_submit_generation', lambda *a, **kw: Future())
    monkeypatch.setattr(api_keys, '_today', lambda: '2026-12-13')
    key = api_keys.create_key(quota_total=2, daily_limit=1)
    headers = auth(key['token'])

    async def exercise():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=client.test_app), base_url="http://test",
        ) as api:
            return await asyncio.gather(*[
                api.post('/v1/videos', json={'prompt': str(i)}, headers=headers) for i in range(50)
            ])

    results = asyncio.run(exercise())
    assert sum(r.status_code == 429 for r in results) == 49
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM call_logs WHERE status=429").fetchone()[0] == 49
    tid = next(r.json()['id'] for r in results if r.status_code == 200)
    assert api_keys.list_keys()[0]['reserved'] == 1
    assert api_keys.get_key(key['id'])['quota_used'] == 0
    assert client.post('/v1/chat/completions', headers=headers, json={'stream': True, 'prompt': 'x'}).status_code == 429
    client.cfg.success_accounting_enabled = False
    assert client.post('/v1/chat/completions', headers=headers, json={}).status_code == 429
    monkeypatch.setattr(api_keys, '_today', lambda: '2026-12-14')
    api_keys.reserve_call(key['id'], key['token'], 'muse-spark')
    with ThreadPoolExecutor(max_workers=6) as workers:
        list(workers.map(lambda _: task_repository.update(tid, status='completed', log_status=200,
                                                        log_urls=['/v1/media/result.mp4']), range(12)))
    item = api_keys.list_keys()[0]
    assert (item['quota_used'], item['daily_used'], item['reserved']) == (2, 1, 0)
    with get_db() as conn:
        row = conn.execute("SELECT * FROM usage_reservations").fetchone()
        assert row['accounting_day'] == '2026-12-13' and row['state'] == 'settled'

    assert client.post('/v1/videos', headers=headers, json={'prompt': 'over limit'}).status_code == 429


def test_success_accounting_late_completion_before_first_new_day_request(client, monkeypatch):
    from concurrent.futures import Future

    client.cfg.success_accounting_enabled = True
    monkeypatch.setattr(service, '_submit_generation', lambda *a, **kw: Future())
    monkeypatch.setattr(api_keys, '_today', lambda: '2026-12-14')
    key = api_keys.create_key(quota_total=3, daily_limit=2)
    headers = auth(key['token'])
    api_keys.reserve_call(key['id'], key['token'], 'muse-spark')
    response = client.post('/v1/videos', headers=headers, json={'prompt': 'late'})
    assert response.status_code == 200
    tid = response.json()['id']
    assert api_keys.get_key(key['id'])['quota_used'] == 1

    monkeypatch.setattr(api_keys, '_today', lambda: '2026-12-15')
    task_repository.update(tid, status='completed', log_status=200)
    # list_keys also rolls counters forward. Check the persisted value before any such read.
    item = api_keys.get_key(key['id'])
    assert (item['quota_used'], item['daily_used'], item['daily_reset_on']) == (2, 0, '2026-12-15')
    with get_db() as conn:
        row = conn.execute('SELECT accounting_day,state FROM usage_reservations WHERE operation_id=?', (tid,)).fetchone()
        assert row['accounting_day'] == '2026-12-14' and row['state'] == 'settled'
    api_keys.reserve_call(key['id'], key['token'], 'muse-spark')
    assert api_keys.get_key(key['id'])['daily_used'] == 1


def test_success_accounting_recovery_and_resolution(client, monkeypatch):
    from concurrent.futures import Future

    client.cfg.success_accounting_enabled = True
    monkeypatch.setattr(service, '_submit_generation', lambda *a, **kw: Future())
    key = api_keys.create_key(quota_total=2)
    headers = {**auth(key['token']), 'Idempotency-Key': 'unique'}
    ids = [client.post('/v1/images/tasks', headers=headers, json={'prompt': 'test'}).json()['id']
           for _ in range(3)]
    assert len(set(ids)) == 1
    tid = ids[0]
    assert task_repository.claim(tid, 'worker')
    queued = client.post('/v1/images/generations', headers=headers,
                         json={'async': True, 'prompt': 'queued'}).json()['id']
    assert api_keys.list_keys()[0]['reserved'] == 2
    assert task_repository.recover_interrupted() == 2
    assert task_repository.recover_interrupted() == 0
    with get_db() as conn:
        assert conn.execute("SELECT state FROM usage_reservations WHERE operation_id=?", (queued,)).fetchone()[0] == 'released'
    assert api_keys.list_keys()[0]['unresolved'] == 1
    path = f"/api/settings/usage/{tid}/resolve"
    action = {'outcome': 'settled', 'note': 'confirmed in test'}
    assert client.post(path, json=action).status_code == 401
    login(client)
    kp = f"/api/settings/keys/{key['id']}"
    assert client.delete(kp).status_code == 409
    assert client.patch(kp, json={'reset_quota_used': True}).status_code == 409
    assert client.post(kp + '/rotate').status_code == 200
    pending = client.get('/api/settings/usage/unresolved', params={'key_id': key['id']}).json()
    assert [r['operation_id'] for r in pending['items']] == [tid]
    assert client.post(path, json=action).status_code == 200
    assert client.post(path, json=action).status_code == 409
    assert api_keys.list_keys()[0]['quota_used'] == 1
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM audit_logs WHERE action='usage.settled'").fetchone()[0] == 1
    assert client.delete(kp).status_code == 200


@pytest.mark.parametrize('scenario,expected', [
    ('success', 'settled'), ('error', 'released'), ('empty', 'released'), ('timeout', 'unknown'),
])
def test_success_accounting_stream_terminal(client, monkeypatch, scenario, expected):
    client.cfg.success_accounting_enabled = True
    client.cfg.charge_on_upstream_error = True
    key = api_keys.create_key(quota_total=1)

    def upstream(*args, **kwargs):
        assert api_keys.get_key(key['id'])['quota_used'] == 0
        if scenario != 'empty':
            yield 'partial'
        if scenario == 'error':
            raise RuntimeError('stream failed')
        if scenario == 'timeout':
            raise TimeoutError('timeout')

    monkeypatch.setattr(service, '_sync_chat_stream', upstream)
    with ThreadPoolExecutor(max_workers=1) as workers:
        monkeypatch.setattr(service, '_submit_generation', lambda work, **kw: workers.submit(work))
        response = client.post('/v1/chat/completions', headers=auth(key['token']),
                               json={'stream': True, 'messages': [{'role': 'user', 'content': 'hi'}]})
    assert response.status_code == 200 and '[DONE]' in response.text
    assert ('"error"' in response.text) == (scenario != 'success')
    assert api_keys.get_key(key['id'])['quota_used'] == int(expected == 'settled')
    with get_db() as conn:
        rows = conn.execute('SELECT * FROM usage_reservations').fetchall()
        assert len(rows) == 1 and rows[0]['state'] == expected
        logs = conn.execute('SELECT * FROM call_logs').fetchall()
        assert len(logs) == 1 and logs[0]['upstream_task_id'] == rows[0]['operation_id']
        assert logs[0]['status'] == {'settled': 200, 'released': 502, 'unknown': 503}[expected]


def test_success_accounting_queue_rejection_and_failure(client, monkeypatch):
    client.cfg.success_accounting_enabled = True
    client.cfg.charge_on_upstream_error = True
    key = api_keys.create_key(quota_total=1)
    headers = auth(key['token'])

    def reject(*a, **kw):
        raise QueueFull('full')

    monkeypatch.setattr(service, '_submit_generation', reject)
    assert client.post('/v1/images/tasks', headers=headers, json={'prompt': 'test'}).status_code == 429
    assert not task_repository.list_tasks()
    assert client.post('/v1/chat/completions', headers=headers, json={'stream': True, 'prompt': 'test'}).status_code == 429
    assert api_keys.list_keys()[0]['reserved'] == 0

    def fail(*args, **kwargs):
        raise RuntimeError('explicit failure')

    with ThreadPoolExecutor(max_workers=1) as workers:
        monkeypatch.setattr(service, '_submit_generation', lambda work, **kw: workers.submit(work))
        monkeypatch.setattr(service, 'run_generation', fail)
        tid = client.post('/v1/videos', headers=headers, json={'prompt': 'test'}).json()['id']
    assert task_repository.get(tid)['status'] == 'failed'
    assert api_keys.list_keys()[0]['quota_used'] == api_keys.list_keys()[0]['reserved'] == 0


def test_overview_windows_and_backend(client, monkeypatch):
    from datetime import datetime

    from app.routers import overview

    client.test_app.include_router(overview.router, prefix='/api')
    client.cfg.engine_backend = 'local'
    login(client)
    start = datetime.fromisoformat("2026-12-12T16:00:00+00:00")
    monkeypatch.setattr(overview, '_window_start', lambda _: start)
    monkeypatch.setattr(overview, '_today_start_shanghai', lambda: start)
    with get_db() as conn:
        conn.executemany("INSERT INTO call_logs(path,api_type,status,created_at) VALUES('/test','image',?,?)", [
            (200, '2026-12-12 15:59:59'), (200, '2026-12-12 16:00:00'),
            (502, '2026-12-13T01:10:00+08:00'), (None, '2026-12-12 17:00:00'),
        ])
    data = client.get('/api/overview?range=7d').json()
    assert data['upstream']['health']['backend'] == client.get('/api/me').json()['engine_backend'] == 'cdp'
    assert data['upstream']['health']['ok'] is False
    assert data['cumulative']['total'] == 3
    assert data['today'] == data['range_stats']
    assert data['today']['by_type']['image'] == {'total': 2, 'ok': 1, 'fail': 1}
    series = client.get('/api/stats/series?range=7d').json()
    assert series['bucket_minutes'] == 360 and len(series['points']) == 1
    assert series['points'][0]['total'] == 2


@pytest.mark.parametrize('completed', [True, False])
def test_stream_disconnect_before_or_after_producer_completion(client, monkeypatch, completed):
    import threading

    from app import usage

    key = api_keys.create_key(quota_total=1)
    row = api_keys.lookup_by_token(key['token'])
    resume = threading.Event()
    upstream_waiting = threading.Event()

    def reserve(conn, op):
        usage.reserve(conn, row, 'muse-spark', op, 'stream')

    def upstream(*args, **kwargs):
        yield 'first'
        upstream_waiting.set()
        assert resume.wait(5)
        if not completed:
            yield 'second'

    async def run():
        with ThreadPoolExecutor(max_workers=1) as workers:
            monkeypatch.setattr(service, '_submit_generation', lambda work, **kw: workers.submit(work))
            monkeypatch.setattr(service, '_sync_chat_stream', upstream)
            stream = await service.chat_completions({'stream': True, 'prompt': 'test'}, on_stream_create=reserve)
            assert b'first' in await anext(stream.body_iterator)
            assert await asyncio.to_thread(upstream_waiting.wait, 5)
            await stream.body_iterator.aclose()
            resume.set()

    asyncio.run(run())
    item = api_keys.list_keys()[0]
    assert item['quota_used'] == int(completed)
    assert item['unresolved'] == int(not completed)


def test_multipart_file_limits_release_quota(client, monkeypatch):
    from app.muse_engine import engine

    monkeypatch.setattr(engine, 'MAX_REFERENCE_IMAGE_BYTES', 4)
    monkeypatch.setattr(engine, 'MAX_REFERENCE_TOTAL_BYTES', 6)
    key = api_keys.create_key(quota_total=1)
    for parts in [[b'12345'], [b'1234', b'567']]:
        response = client.post('/v1/images/edits', data={'prompt': 'test'}, headers=auth(key['token']),
                               files=[('image', ('file.png', part, 'image/png')) for part in parts])
        assert response.status_code == 413
    assert api_keys.get_key(key['id'])['quota_used'] == 0


@pytest.mark.parametrize('path', [
    '/v1/images/generations', '/v1/images/tasks', '/v1/images/edits', '/v1/videos/generations',
])
def test_success_accounting_media_worker_and_replay(client, monkeypatch, path):
    client.cfg.success_accounting_enabled = True
    key = api_keys.create_key(quota_total=1)
    headers = {**auth(key['token']), 'Idempotency-Key': 'media-delivery'}
    body = {'prompt': 'offline', 'async': True, 'image': 'offline'}

    def generate(*args, **kwargs):
        assert api_keys.list_keys()[0]['reserved'] == 1
        assert api_keys.list_keys()[0]['quota_used'] == 0
        return {'filename': 'result.png', 'size': 4}, 'test-account'

    monkeypatch.setattr(service, 'prepare_reference_images', lambda refs: [])
    monkeypatch.setattr(service, 'run_generation', generate)
    with ThreadPoolExecutor(max_workers=1) as workers:
        monkeypatch.setattr(service, '_submit_generation', lambda work, **kw: workers.submit(work))
        result = client.post(path, headers=headers, json=body)
        assert result.status_code in (200, 202)
        tid = result.json()['id']
    assert task_repository.get(tid)['status'] == 'completed'
    if path.endswith('/tasks'):
        assert client.post(path, headers=headers, json=body).json()['id'] == tid
    item = api_keys.list_keys()[0]
    assert (item['quota_used'], item['daily_used'], item['reserved']) == (1, 1, 0)
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM usage_reservations WHERE state='settled'").fetchone()[0] == 1
        assert conn.execute("SELECT status FROM call_logs WHERE upstream_task_id=?", (tid,)).fetchone()[0] == 200


def test_success_accounting_rolls_back_on_log_failure(client, monkeypatch):
    from concurrent.futures import Future

    from app import call_log

    client.cfg.success_accounting_enabled = True
    key = api_keys.create_key(quota_total=1)
    monkeypatch.setattr(service, '_submit_generation', lambda *a, **kw: Future())
    response = client.post('/v1/images/tasks', headers=auth(key['token']), json={'prompt': 'offline'})
    tid = response.json()['id']

    def interrupt(*args, **kwargs):
        raise RuntimeError('log write interrupted')

    with monkeypatch.context() as patch:
        patch.setattr(call_log, 'finish_task_log', interrupt)
        with pytest.raises(RuntimeError, match='log write interrupted'):
            task_repository.update(tid, status='completed', log_status=200)
    assert task_repository.get(tid)['status'] == 'queued'
    item = api_keys.list_keys()[0]
    assert (item['quota_used'], item['reserved']) == (0, 1)
    task_repository.update(tid, status='completed', log_status=200)
    assert api_keys.list_keys()[0]['quota_used'] == 1


def test_protocol_success_after_disconnect_before_first_chunk(client, monkeypatch):
    import threading
    from types import SimpleNamespace

    from app import usage
    from app.muse_engine import protocol_engine, protocol_pool

    key = api_keys.create_key(quota_total=1)
    row = api_keys.lookup_by_token(key['token'])
    ready, proceed = threading.Event(), threading.Event()

    def reserve(conn, op):
        usage.reserve(conn, row, 'muse-spark', op, 'stream')

    async def upstream(*args, **kwargs):
        yield {'type': 'text', 'text': 'first'}
        ready.set()
        assert proceed.wait(5)
        yield {'type': 'result', 'text': 'first', 'timings': {}}

    engine = protocol_engine.ProtocolEngine(SimpleNamespace())
    monkeypatch.setattr(engine, 'start', lambda: None)
    monkeypatch.setattr(engine, '_stream', upstream)
    monkeypatch.setattr(service, 'get_engine', lambda: engine)
    monkeypatch.setattr(service, '_acquire_account', lambda **kw: {'id': 'offline'})
    monkeypatch.setattr(service, '_renew_if_needed', lambda *a, **kw: ({}, {}))
    monkeypatch.setattr(service, '_account_proxy', lambda *a: None)
    monkeypatch.setattr(service, 'engine_backend', lambda: 'protocol')
    worker = SimpleNamespace(call=lambda coro, timeout: asyncio.run(coro))
    monkeypatch.setattr(protocol_pool, 'get_worker', lambda aid: worker)

    async def run():
        with ThreadPoolExecutor(max_workers=1) as workers:
            monkeypatch.setattr(service, '_submit_generation', lambda work, **kw: workers.submit(work))
            stream = await service.chat_completions({'stream': True, 'prompt': 'test'}, on_stream_create=reserve)
            read = asyncio.create_task(anext(stream.body_iterator))
            try:
                assert await asyncio.to_thread(ready.wait, 5)
                read.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await read
            finally:
                proceed.set()

    asyncio.run(run())
    item = api_keys.list_keys()[0]
    assert (item['quota_used'], item['reserved'], item['unresolved']) == (1, 0, 0)


def test_stale_settlement_clock_does_not_erase_newer_daily_usage(client, monkeypatch):
    from app import usage

    monkeypatch.setattr(api_keys, '_today', lambda: '2026-12-13')
    key = api_keys.create_key(daily_limit=1)
    row = api_keys.lookup_by_token(key['token'])
    usage.start_stream(lambda conn, op: usage.reserve(conn, row, 'muse-spark', op, 'stream'), 'old')
    monkeypatch.setattr(api_keys, '_today', lambda: '2026-12-14')
    api_keys.reserve_call(key['id'], key['token'], 'muse-spark')

    # Simulate a date sampled before waiting on the key lock at midnight.
    monkeypatch.setattr(api_keys, '_today', lambda: '2026-12-13')
    usage.finish_stream('old', 'settled', 'completed')
    item = api_keys.list_keys()[0]
    assert (item['quota_used'], item['daily_used'], item['daily_reset_on']) == (2, 1, '2026-12-14')
    monkeypatch.setattr(api_keys, '_today', lambda: '2026-12-14')
    with pytest.raises(HTTPException) as exc:
        api_keys.reserve_call(key['id'], key['token'], 'muse-spark')
    assert exc.value.status_code == 429


@pytest.mark.parametrize('field,value', [('size', ('file.txt', b'x')), ('timeout', (None, 'bad'))])
def test_multipart_invalid_metadata_is_logged_and_refunded(client, field, value):
    key = api_keys.create_key(quota_total=1)
    response = client.post('/v1/images/edits', headers=auth(key['token']), data={'prompt': 'test'},
                           files=[('image', ('file.png', b'data', 'image/png')), (field, value)])
    assert response.status_code == 400
    assert api_keys.get_key(key['id'])['quota_used'] == 0
    with get_db() as conn:
        assert conn.execute('SELECT status FROM call_logs').fetchone()[0] == 400


def test_media_log_retry_failure_keeps_usage_unknown(client, monkeypatch):
    from app import call_log

    client.cfg.success_accounting_enabled = True
    key = api_keys.create_key(quota_total=1)
    headers = auth(key['token'])

    def fail_generation(*args, **kwargs):
        return {'filename': 'confirmed.mp4'}, 'offline'

    attempts = 0
    original = call_log.finish_task_log

    def flaky(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts <= 3:
            raise RuntimeError('temporary database failure')
        return original(*args, **kwargs)

    monkeypatch.setattr(service, 'run_generation', fail_generation)
    monkeypatch.setattr(call_log, 'finish_task_log', flaky)
    with ThreadPoolExecutor(max_workers=1) as workers:
        monkeypatch.setattr(service, '_submit_generation', lambda work, **kw: workers.submit(work))
        response = client.post('/v1/videos', json={'prompt': 'test'}, headers=headers)
    assert response.status_code == 200
    item = api_keys.list_keys()[0]
    # Unknown operations still hold quota until the administrator resolves them.
    assert (item['quota_used'], item['reserved'], item['unresolved']) == (0, 1, 1)
    tid = response.json()['id']
    with get_db() as conn:
        reservation = conn.execute('SELECT state,reason FROM usage_reservations').fetchone()
        assert conn.execute('SELECT status FROM tasks WHERE id=?', (tid,)).fetchone()[0] == 'failed'
        assert conn.execute('SELECT status FROM call_logs WHERE upstream_task_id=?', (tid,)).fetchone()[0] == 503
    assert client.post('/v1/videos', json={'prompt': 'second'}, headers=headers).status_code == 429
    assert reservation['state'] == 'unknown' and reservation['reason'] == 'scheduler_error'


def test_unstarted_stream_release_write_failure_still_ends_sse(client, monkeypatch):
    from concurrent.futures import Future

    from app.muse_engine.scheduler import QueueTimeout

    client.cfg.success_accounting_enabled = True
    key = api_keys.create_key(quota_total=1)
    future = Future()
    monkeypatch.setattr(service, '_submit_generation', lambda *a, **kw: future)

    def fail(*args, **kwargs):
        raise RuntimeError('temporary database failure')

    monkeypatch.setattr('app.usage.finish_stream', fail)

    async def run():
        stream = await service.chat_completions(
            {'stream': True, 'prompt': 'test'},
            on_stream_create=lambda conn, op: __import__('app.usage', fromlist=['reserve']).reserve(
                conn, api_keys.lookup_by_token(key['token']), 'muse-spark', op, 'stream'),
        )
        future.set_exception(QueueTimeout('scheduler offline'))
        frame = await asyncio.wait_for(anext(stream.body_iterator), 1)
        assert b'usage_write_failed' in frame and b'[DONE]' not in frame
        await stream.body_iterator.aclose()

    asyncio.run(run())
    assert api_keys.list_keys()[0]['unresolved'] == 1


def test_stream_log_failure_rolls_back_charge_and_allows_one_resolution(client, monkeypatch):
    from app import call_log, usage

    client.cfg.success_accounting_enabled = True
    key = api_keys.create_key(quota_total=1)

    def fail_log(*args, **kwargs):
        raise RuntimeError('test terminal log failure')

    def upstream(*args, **kwargs):
        yield 'content'

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as workers:
        patch.setattr(call_log, 'finish_task_log', fail_log)
        patch.setattr(service, '_sync_chat_stream', upstream)
        patch.setattr(service, '_submit_generation', lambda work, **kw: workers.submit(work))
        response = client.post('/v1/chat/completions', headers=auth(key['token']),
                               json={'stream': True, 'prompt': 'test'})
    assert '"error"' in response.text and '[DONE]' in response.text
    assert 'test terminal log failure' not in response.text
    with get_db() as conn:
        row = conn.execute('SELECT operation_id,state FROM usage_reservations').fetchone()
    assert row['state'] == 'unknown'
    assert api_keys.get_key(key['id'])['quota_used'] == 0
    usage.resolve(row['operation_id'], 'settled', 'admin', 'confirmed')
    assert not usage.mark_unknown(row['operation_id'], 'late_callback')
    item = api_keys.list_keys()[0]
    assert (item['quota_used'], item['reserved'], item['unresolved']) == (1, 0, 0)
    with get_db() as conn:
        assert conn.execute('SELECT status FROM call_logs').fetchone()[0] == 200
