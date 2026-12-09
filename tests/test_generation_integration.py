"""Real API/store/scheduler with an offline engine; no Muse requests."""
import asyncio
import json
import threading
import time
from functools import lru_cache

import httpx
import pytest
from fastapi import FastAPI

from app import config
from app.db import init_db
from app.muse_engine import service, tasks
from app.muse_engine.engine import MuseGenerationError
from app.muse_engine.scheduler import GenerationScheduler, QueueFull, QueueTimeout
from app.pool import store
from app.routers import v1


class OfflineEngine:
    def __init__(self):
        self.guard = threading.Lock()
        self.busy = set()
        self.peak = 0
        self.calls = []
        self.delay = 0.05
        self.barrier = None
        self.failure = None

    def start(self):
        pass

    def enter(self, account_id, kind):
        with self.guard:
            assert account_id not in self.busy, "same account used concurrently"
            self.busy.add(account_id)
            self.calls.append((account_id, kind))
            self.peak = max(self.peak, len(self.busy))
        if self.barrier:
            self.barrier.wait(timeout=3)
        time.sleep(self.delay)

    def leave(self, account_id):
        with self.guard:
            self.busy.remove(account_id)

    def generate(self, cookies, prompt, *, account_id, expect, **kwargs):
        try:
            self.enter(account_id, expect)
            if self.failure:
                raise self.failure
            return {"filename": "offline.png", "kind": expect, "size": 10}
        finally:
            self.leave(account_id)

    def chat_stream(self, cookies, prompt, expires, *, account_id, **kwargs):
        try:
            self.enter(account_id, "chat")
            yield "offline"
            if self.failure:
                raise self.failure
            yield " response"
        finally:
            self.leave(account_id)


@pytest.fixture
def runtime(tmp_path, monkeypatch, database_url):
    settings = config.Settings(
        _env_file=None,
        database_url=database_url,
        engine_concurrency=4, max_concurrency=4,
        generation_queue_capacity=64, queue_wait_sec=3,
        acct_min_interval_sec=0, acct_daily_quota=0,
        acct_rotate_attempts=1, proxies="",
    )
    monkeypatch.setattr(config, "_base_settings", lru_cache(maxsize=1)(lambda: settings))
    init_db()
    dispatcher = GenerationScheduler(4, 64)
    monkeypatch.setattr(service, "scheduler", dispatcher)
    monkeypatch.setattr(service, "_sticky_id", None)
    engine = OfflineEngine()
    monkeypatch.setattr(service, "get_engine", lambda: engine)
    monkeypatch.setattr(service, "_renew_if_needed", lambda a, **kw: (a["cookies"], {}))
    monkeypatch.setattr(tasks, "_path", lambda: tmp_path / "tasks.json")
    yield settings, dispatcher, engine
    deadline = time.monotonic() + 5
    while dispatcher.snapshot()["running"] and time.monotonic() < deadline:
        time.sleep(0.005)
    dispatcher.close()
    assert dispatcher.snapshot()["running"] == 0
    assert dispatcher.snapshot()["busy_accounts"] == 0


def add_accounts(count):
    from app.account_security import save_validation
    ids = [store.add_account(cookies={"hatch_sess": f"offline-{i}"}, label=f"Test {i}", assigned=True)["id"] for i in range(count)]
    for aid in ids:
        save_validation(aid, 'valid', '', {'status': 'assigned', 'vm_state': 'RUNNING'})
    return ids


def test_real_routes_distribute_chat_image_video_to_three_accounts(runtime):
    settings, scheduler, engine = runtime
    accounts = add_accounts(3)
    engine.barrier = threading.Barrier(3)
    app = FastAPI()
    app.include_router(v1.router)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", headers={"Authorization": f"Bearer {settings.muse_proxy_key}"}) as client:
            chat, image, video = await asyncio.gather(
                client.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": "hi"}]}),
                client.post("/v1/images/generations", json={"prompt": "offline image"}),
                client.post("/v1/videos", json={"prompt": "offline video"}),
            )
            assert chat.status_code == image.status_code == video.status_code == 200
            assert chat.json()["choices"][0]["message"]["content"] == "offline response"
            assert image.json()["data"][0]["url"].endswith("offline.png")
            tid = video.json()["id"]
            for _ in range(200):
                result = await client.get(f"/v1/videos/{tid}")
                if result.json()["status"] == "completed":
                    break
                await asyncio.sleep(0.01)
            assert result.json()["status"] == "completed"

    asyncio.run(exercise())
    assert engine.peak == 3
    assert {aid for aid, _ in engine.calls} == set(accounts)
    assert all(store.get(aid)["use_count"] == 1 for aid in accounts)


def test_more_jobs_than_accounts_wait_and_all_complete(runtime):
    _, _, engine = runtime
    add_accounts(2)

    async def exercise():
        return await asyncio.gather(*(service.run_generation_async(str(i), "image") for i in range(12)))

    assert len(asyncio.run(exercise())) == 12
    assert engine.peak == 2
    assert len(engine.calls) == 12


def test_100_accounts_through_real_store_and_generation_service(runtime):
    settings, _, engine = runtime
    settings.max_concurrency = settings.engine_concurrency = 100
    # This test explicitly provisions 100 mock slots in every admission dimension.
    settings.per_key_concurrency = settings.image_concurrency = 100
    settings.queue_wait_sec = 10
    add_accounts(100)
    engine.barrier = threading.Barrier(100)

    async def exercise():
        return await asyncio.wait_for(
            asyncio.gather(*(service.run_generation_async(str(i), "image") for i in range(100))),
            timeout=15,
        )

    results = asyncio.run(exercise())
    assert len({aid for _, aid in results}) == 100
    assert engine.peak == 100


def test_console_generation_obeys_model_limit_without_request_context(runtime):
    settings, _, engine = runtime
    settings.image_concurrency = 1
    add_accounts(4)
    async def exercise():
        return await asyncio.gather(*(service.run_generation_async(prompt=str(i), expect='image') for i in range(4)))
    assert len(asyncio.run(exercise())) == 4
    assert engine.peak == 1


def test_http_aliases_share_model_capacity_across_independent_keys(runtime):
    from app import api_keys
    settings, _, engine = runtime
    settings.chat_concurrency = 1
    add_accounts(4)
    keys = [api_keys.create_key(name=f'limit-{i}')['token'] for i in range(4)]
    app = FastAPI()
    app.include_router(v1.router)
    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            return await asyncio.gather(*(client.post('/v1/chat/completions',
                headers={'Authorization': 'Bearer '+key},
                json={'model': 'gpt-4o-mini' if i % 2 else 'muse-spark',
                      'messages': [{'role': 'user', 'content': str(i)}]}) for i,key in enumerate(keys)))
    assert all(response.status_code == 200 for response in asyncio.run(exercise()))
    assert engine.peak == 1


def test_rejected_async_image_can_retry_same_idempotency_key(runtime):
    settings, scheduler, _ = runtime
    settings.max_concurrency = settings.engine_concurrency = 1
    settings.generation_queue_capacity = 0
    add_accounts(1)
    release = threading.Event()
    active = service._submit_generation(lambda: release.wait(3))
    arguments = dict(prompt="offline", api_prompt="offline", reference_images=[], idempotency_key="retry-me")
    try:
        with pytest.raises(QueueFull):
            service.queue_image_task(**arguments)
        assert tasks.list_tasks() == []
    finally:
        release.set()
        active.result(timeout=3)
    deadline = time.monotonic() + 3
    while scheduler.snapshot()["running"]:
        assert time.monotonic() < deadline
        time.sleep(0.005)
    result = service.queue_image_task(**arguments)
    assert result.status_code == 202


def test_warm_account_cannot_bypass_quota_cooldown_or_invalid_state(runtime, monkeypatch):
    settings, _, _ = runtime
    a, b = add_accounts(2)
    from app.muse_engine import protocol_pool
    monkeypatch.setattr(protocol_pool, "has_warm_worker", lambda aid: True)
    monkeypatch.setattr(protocol_pool, "warm_account_ids", lambda: [a, b])
    monkeypatch.setattr(service, "_sticky_id", a)
    settings.acct_daily_quota = 1
    store.note_use(a)
    assert service._pick()["id"] == b
    store.note_cooldown(b, 1)
    assert service._pick() is None
    store.reset_408(b)
    store.update(b, ok=False)
    assert service._pick() is None


def test_stream_error_after_first_token_does_not_replay_on_another_account(runtime):
    _, _, engine = runtime
    add_accounts(2)
    engine.failure = MuseGenerationError("upstream disconnected after output")

    async def exercise():
        response = await service.chat_completions({"stream": True, "prompt": "offline"})
        return b"".join([chunk async for chunk in response.body_iterator]).decode()

    stream = asyncio.run(exercise())
    assert stream.count('"content": "offline"') == 1
    assert "upstream disconnected" in stream
    assert len(engine.calls) == 1


def test_disconnect_releases_account_after_upstream_stops(runtime):
    _, scheduler, engine = runtime
    add_accounts(1)
    stopped = threading.Event()
    may_return = threading.Event()

    def stream(*args, account_id, **kwargs):
        try:
            yield "first"
            may_return.wait(3)
            yield "second"
        finally:
            stopped.set()

    engine.chat_stream = stream

    async def exercise():
        response = await service.chat_completions({"stream": True, "prompt": "offline"})
        await anext(response.body_iterator)
        await response.body_iterator.aclose()
        assert scheduler.snapshot()["busy_accounts"] == 1
        may_return.set()
        for _ in range(300):
            if scheduler.snapshot()["busy_accounts"] == 0:
                break
            await asyncio.sleep(0.01)
        assert stopped.is_set()
        assert scheduler.snapshot()["busy_accounts"] == 0

    try:
        asyncio.run(exercise())
    finally:
        may_return.set()


def test_full_queue_returns_429_before_starting_generation(runtime):
    settings, scheduler, engine = runtime
    settings.max_concurrency = settings.engine_concurrency = 1
    settings.generation_queue_capacity = 0
    add_accounts(1)
    release = threading.Event()
    active = service._submit_generation(lambda: release.wait(3))
    app = FastAPI()
    app.include_router(v1.router)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", headers={"Authorization": f"Bearer {settings.muse_proxy_key}"}) as client:
            for path, body in [("/v1/chat/completions", {"prompt": "hi"}), ("/v1/images/generations", {"prompt": "hi"}), ("/v1/videos", {"prompt": "hi"})]:
                response = await client.post(path, json=body)
                assert response.status_code == 429, response.text
                assert "queue_full" in response.text

    try:
        asyncio.run(exercise())
        assert engine.calls == []
    finally:
        release.set()
        active.result(timeout=3)


def test_restart_marks_old_tasks_failed_and_preserves_results(runtime):
    legacy = {
        "a": {"id": "a", "kind": "image", "status": "queued"},
        "b": {"id": "b", "kind": "image", "status": "processing"},
        "c": {"id": "c", "kind": "image", "status": "completed", "result": {"url": "old.png"}},
    }
    tasks._path().write_text(json.dumps(legacy))
    assert tasks.recover_interrupted() == 2
    persisted = {tid: tasks.get_task(tid) for tid in legacy}
    assert persisted["a"]["error_code"] == persisted["b"]["error_code"] == "server_restarted"
    assert persisted['c']['result'] == legacy['c']['result']
    assert json.loads(tasks._path().read_text()) == legacy  # Original history remains a backup.
    assert tasks.recover_interrupted() == 0  # Import marker prevents reloading stale states.


def test_new_queue_setting_has_legacy_default_and_roundtrips(runtime):
    settings, _, _ = runtime
    from app.runtime_settings import set_overrides
    from app.routers.settings import SettingsPatch, _public_config
    assert config.Settings(_env_file=None).generation_queue_capacity == 64
    set_overrides({"generation_queue_capacity": 17})
    assert config.get_settings().generation_queue_capacity == 17
    assert _public_config()["generation_queue_capacity"] == 17
    for field in ("generation_queue_capacity", "engine_concurrency", "max_concurrency", "queue_wait_sec"):
        with pytest.raises(ValueError):
            SettingsPatch(**{field: -1})


def test_slow_key_reservation_does_not_block_other_http_requests(runtime, monkeypatch):
    from app import auth_api, api_keys
    _, _, _ = runtime
    add_accounts(1)
    key = api_keys.create_key(name='slow-reservation')['token']
    entered, release = threading.Event(), threading.Event()
    original = auth_api.reserve_generation

    def reserve(request):
        entered.set()
        assert release.wait(5), 'HTTP event loop blocked by key reservation'
        original(request)

    monkeypatch.setattr(auth_api, 'reserve_generation', reserve)
    app = FastAPI()
    app.include_router(v1.router)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test',
                                     headers={'Authorization': 'Bearer '+key}) as client:
            pending = asyncio.create_task(client.post('/v1/chat/completions', json={'prompt': 'offline'}))
            try:
                assert await asyncio.to_thread(entered.wait, 2)
                response = await asyncio.wait_for(client.get('/v1/models'), timeout=2)
                assert response.status_code == 200
                assert not pending.done()
            finally:
                release.set()
                result = await pending
            assert result.status_code == 200

    asyncio.run(exercise())
    assert api_keys.list_keys()[0]['quota_used'] == 1


@pytest.mark.parametrize('capacity', [8, 20, 50])
def test_staged_mixed_models_with_database_keys_obey_account_limit(runtime, capacity):
    """Hold the first wave until every slot is occupied; mixed workloads share accounts."""
    from app import api_keys
    settings, dispatcher, engine = runtime
    settings.engine_concurrency = settings.max_concurrency = capacity
    settings.chat_concurrency = settings.image_concurrency = settings.video_concurrency = capacity
    settings.per_key_concurrency = capacity
    settings.queue_wait_sec = 20
    accounts = add_accounts(capacity)
    key = api_keys.create_key(name='mixed-stage')['token']
    engine.barrier = threading.Barrier(capacity, timeout=15)
    app = FastAPI()
    app.include_router(v1.router)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test',
                                     headers={'Authorization':'Bearer '+key}) as client:
            paths = ['/v1/chat/completions', '/v1/images/generations', '/v1/videos']
            results = await asyncio.wait_for(asyncio.gather(*(
                client.post(paths[i % 3], json={'prompt':f'offline-{i}'}) for i in range(capacity)
            )), timeout=25)
            assert all(r.status_code == 200 for r in results), [r.text for r in results if r.status_code != 200]
            assert await asyncio.to_thread(dispatcher.wait_idle, 5)
            for i, response in enumerate(results):
                if i % 3 == 2:
                    result = await client.get('/v1/videos/'+response.json()['id'])
                    assert result.json()['status'] == 'completed'

    asyncio.run(exercise())
    assert engine.peak == capacity
    assert {aid for aid, _ in engine.calls} == set(accounts)
    assert len(engine.calls) == capacity
    assert api_keys.list_keys()[0]['quota_used'] == capacity
    assert all(store.get(aid)['use_count'] == 1 for aid in accounts)
