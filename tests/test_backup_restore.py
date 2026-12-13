"""Exercise a stopped SQLite snapshot and restore under a new data directory."""
import shutil
import sqlite3
from functools import lru_cache

import pytest

from app import api_keys, config, media_access, task_repository, usage
from app.db import db_path, get_db, init_db
from app.instance_lock import InstanceLock
from scripts import backup_local


def test_sqlite_release_restore(tmp_path, monkeypatch):
    source = tmp_path / 'source'
    source.mkdir()
    monkeypatch.setattr(backup_local, 'ROOT_DIR', source)
    monkeypatch.setattr(backup_local, 'DATA_DIR', source)

    def switch(directory):
        cfg = config.Settings(_env_file=None, database_url='sqlite:///' + str(directory / 'database.sqlite'))
        monkeypatch.setattr(config, '_base_settings', lru_cache(maxsize=1)(lambda: cfg))
        init_db()

    switch(source)
    key = api_keys.create_key(quota_total=3)
    api_keys.reserve_call(key['id'], key['token'], 'muse-spark')
    row = api_keys.lookup_by_token(key['token'])
    owner = f"key:{key['id']}"
    task, _ = task_repository.create('image', 'test', owner_id=owner)
    task_repository.update(task['id'], status='completed', result={'filename': 'm15-drill.png'})
    media_access.register('m15-drill.png', owner)
    with get_db() as conn:
        usage.reserve(conn, row, 'muse-spark', 'stream_test', 'stream')
    (source / 'media').mkdir()
    (source / 'media/m15-drill.png').write_bytes(b'offline-test')
    (source / '.env').write_text('TEST=offline\n')
    target = tmp_path / 'snapshot'
    lock = InstanceLock(db_path().with_suffix('.runtime.lock')).acquire()
    try:
        with pytest.raises(RuntimeError, match='already in use'):
            backup_local.backup(target)
    finally:
        lock.release()
    backup_local.backup(target)
    with pytest.raises(FileExistsError):
        backup_local.backup(target)
    restored = tmp_path / 'restored'
    shutil.copytree(target, restored)
    assert (restored / 'env.snapshot').read_bytes() == (source / '.env').read_bytes()
    assert (restored / 'media/m15-drill.png').read_bytes() == b'offline-test'
    switch(restored)
    assert db_path() == restored / 'database.sqlite'
    with sqlite3.connect(db_path()) as database:
        assert database.execute('PRAGMA integrity_check').fetchone() == ('ok',)
        assert not database.execute('PRAGMA foreign_key_check').fetchall()
    assert api_keys.lookup_by_token(key['token'])['quota_used'] == 1
    assert task_repository.get(task['id'])['owner_id'] == owner
    assert media_access.owner('m15-drill.png') == owner
    task_repository.recover_interrupted()
    assert api_keys.list_keys()[0]['unresolved'] == 1
    usage.resolve('stream_test', 'released', 'admin', 'drill')
    assert api_keys.list_keys()[0]['reserved'] == 0
    switch(source)
    assert api_keys.list_keys()[0]['reserved'] == 1
