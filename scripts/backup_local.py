"""Stopped-instance backup. Run: python -m scripts.backup_local [--output DIR]."""
import argparse
import json
import os
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from app.config import DATA_DIR, ROOT_DIR
from app.db import db_path
from app.instance_lock import InstanceLock


def backup(output: Path) -> Path:
    source = db_path()
    if not source.is_file():
        raise RuntimeError('数据库不存在')
    # Refuse a partial filesystem snapshot while this version is serving requests.
    lock = InstanceLock(source.with_suffix('.runtime.lock')).acquire()
    try:
        output.mkdir(parents=True, exist_ok=False, mode=0o700)
        os.chmod(output, 0o700)
        with sqlite3.connect(source.as_uri()+'?mode=ro', uri=True) as src:
            target = output/'database.sqlite'
            target.touch(mode=0o600)
            with sqlite3.connect(target) as dst:
                src.backup(dst)
                if dst.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                    raise RuntimeError('备份数据库完整性检查失败')
        env = ROOT_DIR/'.env'
        if env.is_file():
            shutil.copyfile(env, output/'env.snapshot')
            os.chmod(output/'env.snapshot', 0o600)
        for name in ('engine_tasks.json', 'media'):
            path = DATA_DIR/name
            if path.is_dir():
                shutil.copytree(path, output/name)
            elif path.is_file():
                shutil.copyfile(path, output/name)
        (output/'manifest.json').write_text(json.dumps({
            'database_path': str(source), 'created_at': datetime.now(timezone.utc).isoformat(),
            'includes': ['database.sqlite', 'env.snapshot if present', 'engine_tasks.json if present', 'media if present'],
            'excludes': ['browser profiles', 'temporary downloads', 'logs', 'external object storage'],
        }, indent=2))
        return output
    finally:
        lock.release()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    folder = args.output or DATA_DIR/'backups'/datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    print(backup(folder.resolve()))
