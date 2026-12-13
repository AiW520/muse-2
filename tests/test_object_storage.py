"""Real DB/HTTP routes; storage failures and clock changes use controlled fakes."""
import base64
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware

from app import config, object_storage as storage
from app.db import get_db, init_db
from app.muse_engine import service
from app.routers import storage as routes, admin_auth, v1


class Backend:
    def __init__(self):
        self.objects = {}
        self.puts = self.deletes = 0
        self.put_fail = self.delete_fail = self.invalid = False
        self.block = None
    def validate_bucket(self):
        if self.invalid:
            raise storage.StorageError('Bucket 版本控制不允许')
    validate_retention = validate_bucket
    def put(self, key, path, mime):
        self.puts += 1
        self.objects[key] = Path(path).read_bytes()
        if self.block:
            self.block[0].set()
            assert self.block[1].wait(10)
        if self.put_fail:
            raise RuntimeError('SECRET-provider-error-with-url')
    def head(self, key):
        return len(self.objects[key])
    def delete(self, key):
        self.deletes += 1
        if self.delete_fail:
            raise RuntimeError('SECRET-delete-provider-error')
        self.objects.pop(key, None)
    def close(self):
        pass


@pytest.fixture
def runtime(database_url, tmp_path, monkeypatch):
    cfg = config.Settings(_env_file=None, database_url=database_url, admin_password='test-password')
    monkeypatch.setattr(config, '_base_settings', lru_cache(maxsize=1)(lambda:cfg))
    init_db()
    clock = [1800000000]
    monkeypatch.setattr(storage, '_now', lambda:clock[0])
    media = tmp_path / 'media'
    media.mkdir()
    monkeypatch.setattr(service, 'media_path', lambda name:str(media/name))
    backends = {}
    @contextmanager
    def client(c):
        yield backends.setdefault(c['bucket'], Backend())
    monkeypatch.setattr(storage, '_client', client)
    def anonymous(url, expected):
        assert any(expected in b.objects.values() for b in backends.values())
    monkeypatch.setattr(storage, '_anonymous_check', anonymous)
    return clock, media, backends


def configure(bucket='test-bucket', **extra):
    return storage.save_config({'endpoint':'https://oss-cn-hangzhou.aliyuncs.com',
        'bucket':bucket, 'access_key':'SECRET-access-id', 'secret_key':'SECRET-access-password', **extra})


def enable(bucket='test-bucket'):
    c = configure(bucket)
    storage.activate(c['id'])
    return c


def result(media, name='image.png'):
    path = media / name
    path.write_bytes(b'generated-media-bytes')
    return {'filename':name, 'path':str(path), 'size':path.stat().st_size, 'kind':'video' if name.endswith('.mp4') else 'image'}


def test_write_only_secrets_immutable_config_and_unchecked_not_active(runtime):
    c = configure()
    assert 'SECRET' not in str(c) and not storage.status()['enabled']
    with get_db() as conn:
        cipher = conn.execute('SELECT config_enc FROM object_storage_configs').fetchone()[0]
        assert 'SECRET' not in cipher
    second = configure(source_id=c['id'], access_key='', secret_key='', prefix='new-prefix')
    assert c['id'] != second['id']
    assert storage._config(storage.get_config(second['id']))['secret_key'] == 'SECRET-access-password'
    assert storage._config(storage.get_config(c['id']))['prefix'] != 'new-prefix'
    assert 'SECRET' not in str(storage.status())


@pytest.mark.parametrize('changes', [
    {'endpoint':'http://oss-cn-hangzhou.aliyuncs.com'}, {'endpoint':'https://example.com'},
    {'endpoint':'https://user:password@oss-cn-hangzhou.aliyuncs.com'},
    {'bucket':'bad/path'}, {'prefix':'../'}, {'public_base':'https://cdn.example/path'},
    {'public_base':'https://user:secret@cdn.example'}, {'access_key':''}, {'secret_key':''}])
def test_invalid_configuration(runtime, changes):
    with pytest.raises(ValueError):
        configure(**changes)


def test_probe_failure_never_activates_and_ambiguous_upload_is_cleaned(runtime):
    clock, media, backends = runtime
    good = enable('good-bucket')
    bad = configure('bad-bucket')
    backend = backends.setdefault('bad-bucket', Backend())
    backend.put_fail = True
    with pytest.raises(storage.StorageError) as error:
        storage.activate(bad['id'])
    assert 'SECRET' not in str(error.value)
    assert [c['id'] for c in storage.status()['configs'] if c['active']] == [good['id']]
    assert storage.status()['pending_cleanup'] == 1
    assert backend.objects
    assert storage.cleanup_once()['deleted'] == 1
    assert not backend.objects


@pytest.mark.parametrize('filename', ['image.png', 'video.mp4'])
def test_publish_real_record_url_expiry_and_both_copies_deleted(runtime, filename):
    clock, media, backends = runtime
    enable()
    res = result(media, filename)
    storage.publish(res)
    item = storage.delivery(filename)
    assert item['url'].startswith('https://test-bucket.oss-cn-hangzhou.aliyuncs.com/muse-generated/')
    assert item['expires_at'] == clock[0] + 43200
    assert storage.cleanup_once()['deleted'] == 0
    clock[0] += 43200
    with pytest.raises(storage.MediaExpired):
        storage.delivery(filename)
    assert storage.cleanup_once()['deleted'] == 1
    assert not (media/filename).exists() and not backends['test-bucket'].objects
    assert storage.lookup(filename)['state'] == 'deleted'


def test_base64_and_video_views_do_not_extend_expiry(runtime):
    clock, media, _ = runtime
    enable()
    res = result(media)
    storage.publish(res)
    response = service.image_response('prompt', res, response_format='b64_json')['data'][0]
    assert base64.b64decode(response['b64_json']) == (media/'image.png').read_bytes()
    assert 'url' not in response and response['expires_at'] == clock[0] + 43200
    from app import task_repository
    task, _ = task_repository.create('video', 'prompt', result=res, status='completed')
    # create takes initial state separately; mark completed explicitly.
    task_repository.update(task['id'], status='completed', result=res)
    video = service.get_video_task_view(task['id'])
    assert video['url'] == video['video']['url'] == video['result']['url'] == storage.delivery('image.png')['url']
    clock[0] += 43200
    with pytest.raises(storage.MediaExpired):
        service.image_response('prompt', res, response_format='b64_json')
    with pytest.raises(storage.MediaExpired):
        service.get_video_task_view(task['id'])


def test_failed_delete_retries_after_restart_and_disabling_upload(runtime):
    clock, media, backends = runtime
    enable()
    storage.publish(result(media))
    b = backends['test-bucket']
    b.delete_fail = True
    clock[0] += 43200
    assert storage.cleanup_once()['failed'] == 1
    row = storage.lookup('image.png')
    assert row['state'] == 'deleting' and 'SECRET' not in row['last_error']
    assert (media/'image.png').exists()
    storage.disable()
    init_db()  # persisted pending work survives migration/startup
    b.delete_fail = False
    clock[0] = row['next_cleanup_at']
    assert storage.cleanup_once()['deleted'] == 1
    assert not storage.status()['enabled']


def test_old_destination_retained_local_history_untouched(runtime):
    clock, media, backends = runtime
    enable('old-bucket')
    storage.publish(result(media, 'old.png'))
    (media/'historical.png').write_bytes(b'keep')
    enable('new-bucket')
    storage.publish(result(media, 'new.png'))
    assert storage.delivery('old.png')['url'].startswith('https://old-bucket.')
    clock[0] += 43200
    assert storage.cleanup_once()['deleted'] == 2
    assert (media/'historical.png').read_bytes() == b'keep'
    assert not backends['old-bucket'].objects and not backends['new-bucket'].objects


def test_upload_error_does_not_repeat_generation_or_invalidate_account(runtime, monkeypatch):
    _, media, backends = runtime
    enable()
    backends['test-bucket'].put_fail = True
    calls = []
    def generate(*args, **kwargs):
        calls.append('generate')
        return result(media), 'authorized-account'
    monkeypatch.setattr(service, '_run_generation', generate)
    monkeypatch.setattr(service, '_note_account_failure', lambda *args:calls.append('invalidated'))
    with pytest.raises(storage.StorageError, match='不会自动重复生成'):
        service.run_generation('prompt', 'image')
    assert calls == ['generate']
    assert storage.lookup('image.png')['state'] == 'upload_failed'
    with pytest.raises(storage.StorageError):
        storage.delivery('image.png')


def test_cleanup_does_not_race_inflight_upload_or_duplicate_delete(runtime):
    clock, media, backends = runtime
    enable()
    b = backends['test-bucket']
    entered, release = threading.Event(), threading.Event()
    b.block = entered, release
    with ThreadPoolExecutor(max_workers=4) as pool:
        uploading = pool.submit(storage.publish, result(media))
        assert entered.wait(5)
        clock[0] += 43200
        assert storage.cleanup_once()['deleted'] == 0
        release.set()
        uploading.result(timeout=5)
        results = list(pool.map(lambda _:storage.cleanup_once(), range(3)))
    assert sum(r['deleted'] for r in results) == 1
    assert storage.lookup('image.png')['cleanup_attempts'] == 1


def test_public_domain_and_legacy_disabled_behavior(runtime):
    _, media, _ = runtime
    res = result(media)
    assert storage.publish(res) == res and storage.lookup(res['filename']) is None
    c = configure(public_base='https://cdn.example.com')
    storage.activate(c['id'])
    storage.publish(res)
    assert storage.delivery(res['filename'])['url'].startswith('https://cdn.example.com/')


def test_http_admin_auth_and_media_redirect_expiry(runtime):
    clock, media, _ = runtime
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key='offline-test')
    app.include_router(routes.router, prefix='/api')
    app.include_router(admin_auth.router)
    app.include_router(v1.router)
    @app.exception_handler(HTTPException)
    async def exception(request, exc):
        return JSONResponse(status_code=exc.status_code, content=exc.detail)
    with TestClient(app) as client:
        assert client.get('/api/storage').status_code == 401
        assert client.post('/api/login', json={'user':'admin','password':'test-password'}).status_code == 200
        c = client.post('/api/storage/configs', json={'endpoint':'https://oss-cn-hangzhou.aliyuncs.com',
                'bucket':'test-bucket','access_key':'SECRET-ID','secret_key':'SECRET-key'})
        assert c.status_code == 200 and 'SECRET' not in c.text
        assert client.post(f"/api/storage/configs/{c.json()['id']}/activate").status_code == 200
        storage.publish(result(media))
        r = client.get('/v1/media/image.png', follow_redirects=False)
        assert r.status_code == 307 and r.headers['location'] == storage.delivery('image.png')['url']
        clock[0] += 43200
        expired = client.get('/v1/media/image.png', follow_redirects=False)
        assert expired.status_code == 410 and 'media_expired' in expired.text
        assert (media/'image.png').exists()  # no fallback before physical cleanup
        assert client.post('/api/storage/cleanup').json()['deleted'] == 1


def test_sqlite_v13_additive_migration(tmp_path, monkeypatch):
    cfg = config.Settings(_env_file=None, database_url='sqlite:///'+str(tmp_path/'old.db'))
    monkeypatch.setattr(config, '_base_settings', lru_cache(maxsize=1)(lambda:cfg))
    init_db()
    with get_db() as conn:
        conn.execute('DROP TABLE media_objects')
        conn.execute('DROP TABLE object_storage_configs')
        conn.execute('DROP TABLE media_owners')
        conn.execute('DELETE FROM schema_migrations WHERE version>=14')
        conn.execute("UPDATE meta SET value='13' WHERE key='schema_version'")
        conn.execute("INSERT INTO r2_accounts(id,name,bucket,created_at,updated_at) VALUES('old','preserved','old-bucket','2026-12-09','2026-12-09')")
    init_db()
    with get_db() as conn:
        assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == '16'
        assert conn.execute("SELECT name FROM r2_accounts WHERE id='old'").fetchone()[0] == 'preserved'
    assert not storage.status()['enabled']


def test_api_key_image_and_async_video_return_oss_urls(runtime, monkeypatch):
    import time
    import uuid
    from app import api_keys
    from app.muse_engine.scheduler import GenerationScheduler
    clock, media, _ = runtime
    enable()
    scheduler = GenerationScheduler(2, 10)
    monkeypatch.setattr(service, 'scheduler', scheduler)
    monkeypatch.setattr(service, 'prepare_reference_images', lambda refs:refs)
    def generate(prompt, expect, *args, **kwargs):
        if kwargs.get('on_acquired'):
            kwargs['on_acquired']()
        return result(media, uuid.uuid4().hex + ('.mp4' if expect == 'video' else '.png')), 'test-account'
    monkeypatch.setattr(service, '_run_generation', generate)
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key='test-only')
    app.include_router(v1.router)
    token = api_keys.create_key(name='oss-relay', models_allow=['muse-image','muse-video'])['token']
    try:
        with TestClient(app) as client:
            client.headers['Authorization'] = 'Bearer ' + token
            for fmt in ('url','b64_json'):
                response = client.post('/v1/images/generations', json={'model':'muse-image','prompt':'image','response_format':fmt})
                assert response.status_code == 200, response.text
                item = response.json()['data'][0]
                assert item['storage'] == 'aliyun_oss' and item['expires_at'] == clock[0] + 43200
                assert ('url' in item) == (fmt == 'url')
            for path, body, lookup in [
                ('/v1/images/generations',{'model':'muse-image','prompt':'image','async':True},'/v1/images/tasks/'),
                ('/v1/videos',{'model':'muse-video','prompt':'video'},'/v1/videos/'),
            ]:
                response = client.post(path, json=body)
                assert response.status_code in (200,202), response.text
                task_url = lookup + response.json()['id']
                for _ in range(100):
                    task = client.get(task_url)
                    assert task.status_code == 200, task.text
                    if task.json()['status'] == 'completed':
                        break
                    assert task.json()['status'] != 'failed', task.text
                    time.sleep(.02)
                data = task.json()
                assert data['status'] == 'completed'
                assert data['url'].startswith('https://test-bucket.oss-cn-hangzhou.aliyuncs.com/')
                assert data['result']['url'] == data['url']
            clock[0] += 43200
            assert client.get(task_url).status_code == 410
    finally:
        scheduler.close()
        scheduler.wait_idle(5)
