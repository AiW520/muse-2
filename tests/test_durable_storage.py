import json
import os
import subprocess
import sys
from functools import lru_cache
from concurrent.futures import ThreadPoolExecutor

import pytest

from app import config, task_repository as tasks
from app.db import init_db, get_db


@pytest.fixture
def storage(database_url,monkeypatch):
    cfg=config.Settings(_env_file=None,database_url=database_url)
    monkeypatch.setattr(config,'_base_settings',lru_cache(maxsize=1)(lambda:cfg))
    init_db()
    return cfg


def test_atomic_identity_and_conflicting_payload(storage):
    def create(_):return tasks.create('image','prompt',request_key='same',request_hash='hash')
    with ThreadPoolExecutor(max_workers=8) as workers: results=list(workers.map(create,range(20)))
    assert sum(new for _,new in results)==1
    assert len({task['id'] for task,_ in results})==1
    with pytest.raises(ValueError,match='Idempotency-Key'):
        tasks.create('image','different',request_key='same',request_hash='other')


def test_transactional_updates_preserve_independent_fields(storage):
    task,_=tasks.create('image','prompt')
    with ThreadPoolExecutor(max_workers=8) as workers:
        list(workers.map(lambda i:tasks.update(task['id'],**{f'field{i}':i}),range(20)))
    result=tasks.get(task['id'])
    assert all(result[f'field{i}']==i for i in range(20))


def test_only_one_process_can_claim_and_state_survives_process(storage):
    task,_=tasks.create('video','prompt')
    env={**os.environ,'DATABASE_URL':storage.database_url}
    code="from app.task_repository import claim; import sys; print(int(claim(sys.argv[1],sys.argv[2])))"
    def claim(i):
        r=subprocess.run([sys.executable,'-c',code,task['id'],str(i)],env=env,capture_output=True,text=True,timeout=15)
        assert r.returncode==0,r.stderr
        return int(r.stdout)
    with ThreadPoolExecutor(max_workers=6) as workers: answers=list(workers.map(claim,range(6)))
    assert sum(answers)==1
    assert tasks.get(task['id'])['status']=='processing'
    assert tasks.update(task['id'],worker_id='wrong-owner',status='completed') is None


def test_import_corruption_rolls_back_and_original_file_is_preserved(storage,tmp_path):
    path=tmp_path/'legacy.json'
    data={'good':{'id':'good','kind':'image','status':'completed'},'bad':None}
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError):tasks.import_legacy(path)
    assert not tasks.list_tasks()
    assert json.loads(path.read_text())==data
    path.write_text(json.dumps({'good':data['good']}))
    assert tasks.import_legacy(path)==1
    assert tasks.import_legacy(path)==0
    path.write_text('no longer valid JSON')
    assert tasks.import_legacy(path)==0  # Committed DB history is now authoritative.


def test_schema_migration_is_repeatable(storage):
    init_db();init_db()
    with get_db() as conn:
        assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]=='14'
        assert conn.execute('SELECT COUNT(*) FROM schema_migrations WHERE version=14').fetchone()[0]==1


def test_future_sqlite_version_refuses_downgrade_before_writes(tmp_path, monkeypatch):
    cfg = config.Settings(_env_file=None, database_url='sqlite:///'+str(tmp_path/'future.db'))
    monkeypatch.setattr(config, '_base_settings', lru_cache(maxsize=1)(lambda:cfg))
    init_db()
    with get_db() as conn:
        conn.execute("UPDATE meta SET value='15' WHERE key='schema_version'")
    with pytest.raises(RuntimeError, match='禁止降级'):
        init_db()
    with get_db() as conn:
        assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == '15'


def test_postgres_instance_lock_is_cross_process(storage):
    if not storage.database_url.startswith('postgres'):pytest.skip('PostgreSQL advisory lock')
    from app.postgres import DatabaseInstanceLock
    lock=DatabaseInstanceLock(storage.database_url).acquire()
    code="import os; from app.postgres import DatabaseInstanceLock; DatabaseInstanceLock(os.environ['DATABASE_URL']).acquire()"
    env={**os.environ,'DATABASE_URL':storage.database_url}
    try:
        r=subprocess.run([sys.executable,'-c',code],env=env,capture_output=True,text=True,timeout=10)
        assert r.returncode!=0 and 'already in use' in r.stderr
    finally:lock.release()
    assert subprocess.run([sys.executable,'-c',code],env=env,capture_output=True,text=True,timeout=10).returncode==0


def test_postgres_lock_connection_loss_quarantines_scheduler(storage):
    if not storage.database_url.startswith('postgres'): pytest.skip('PostgreSQL guard')
    import psycopg
    from app.postgres import DatabaseInstanceLock
    from app.muse_engine.scheduler import GenerationScheduler, LeaseUnavailable
    from tests.test_generation_scheduler import wait_for
    scheduler = GenerationScheduler()
    lock = DatabaseInstanceLock(storage.database_url).acquire()
    pid = lock.raw.execute('SELECT pg_backend_pid()').fetchone()[0]
    lock.start_monitor(scheduler._lost_lease, interval=0.02)
    try:
        with psycopg.connect(storage.database_url, autocommit=True) as control:
            assert control.execute('SELECT pg_terminate_backend(%s)', (pid,)).fetchone()[0]
        wait_for(lambda: not scheduler.snapshot()['accepting'])
        assert lock.lost.is_set()
        with pytest.raises(LeaseUnavailable): scheduler.submit(lambda: None, wait_sec=1)
    finally: lock.release(); scheduler.close()


def test_sqlite_to_postgres_preserves_keys_ciphertext_and_sequences(storage,tmp_path,monkeypatch):
    if not storage.database_url.startswith('postgres'):pytest.skip('PostgreSQL import target')
    from app import api_keys, proxies
    from app.pool import store
    from scripts.migrate_postgres import migrate
    from app.account_management import configure
    target=storage.database_url
    source=tmp_path/'source.db'
    sqlite_cfg=config.Settings(_env_file=None,database_url='sqlite:///'+str(source))
    monkeypatch.setattr(config,'_base_settings',lru_cache(maxsize=1)(lambda:sqlite_cfg))
    init_db()
    key=api_keys.create_key(name='retained',quota_total=9)
    aid=store.add_account(cookies={'hatch_sess':'retain-cookie'})['id']
    pid=proxies.create('retained',{'server':'http://proxy.invalid:80','password':'retain-proxy-password'})
    configure([aid],proxy_id=pid,change_proxy=True)
    task,_=tasks.create('image','retained-task')
    from app import object_storage
    oss = object_storage.save_config({'endpoint':'https://oss-cn-hangzhou.aliyuncs.com', 'bucket':'retained-bucket', 'access_key':'retain-oss-id', 'secret_key':'retain-oss-key'})
    object_storage._register('retained.png', oss['id'], object_storage._config(object_storage.get_config(oss['id'])), 12, 'image/png')
    before=source.read_bytes()
    assert migrate(source,target)['applied'] is False
    assert migrate(source,target,apply=True)['applied'] is True
    assert source.read_bytes()==before
    monkeypatch.setattr(config,'_base_settings',lru_cache(maxsize=1)(lambda:storage))
    assert api_keys.lookup_by_token(key['token'])['id']==key['id']
    assert api_keys.create_key(name='next')['id']>key['id']
    assert store.get_cookies(aid)[0]['hatch_sess']=='retain-cookie'
    assert store.get_proxy(aid)['password']=='retain-proxy-password'
    assert tasks.get(task['id'])['prompt']=='retained-task'
    assert object_storage.lookup('retained.png')['config_id'] == oss['id']
    assert object_storage._config(object_storage.get_config(oss['id']))['secret_key'] == 'retain-oss-key'
    with pytest.raises(ValueError,match='业务数据'):migrate(source,target,apply=True)
