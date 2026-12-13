"""Durable task records with transactional updates and unique request identities."""
import json
import time
import uuid

from app import usage
from app.db import begin_write, get_db, lock_row_sql

SCHEMA = '''CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY, kind TEXT NOT NULL, status TEXT NOT NULL,
    created_at BIGINT NOT NULL, updated_at BIGINT NOT NULL,
    owner_id TEXT NOT NULL DEFAULT 'legacy-admin',
    request_key TEXT UNIQUE, request_hash TEXT,
    worker_id TEXT, version BIGINT NOT NULL DEFAULT 1,
    payload_json TEXT NOT NULL
)'''


def migrate(conn):
    conn.execute(SCHEMA)
    conn.execute('CREATE INDEX IF NOT EXISTS idx_tasks_status_created ON tasks(status,created_at)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_tasks_owner_created ON tasks(owner_id,created_at)')
    conn.execute("INSERT INTO schema_migrations(version) VALUES(13) ON CONFLICT(version) DO NOTHING")
    conn.execute("UPDATE meta SET value='13' WHERE key='schema_version'")


def decode(row):
    if not row: return None
    item = json.loads(row['payload_json'])
    item.update(id=row['id'], kind=row['kind'], status=row['status'], created_at=row['created_at'],
                updated_at=row['updated_at'], owner_id=row['owner_id'])
    return item


def create(kind, prompt, *, owner_id='legacy-admin', request_key=None, request_hash=None,
           on_create=None, **extra):
    now = int(time.time())
    item = {'id':'task_'+uuid.uuid4().hex[:20], 'object':'task', 'kind':kind, 'prompt':prompt,
            'status':'queued', 'progress':0, 'created_at':now, 'updated_at':now, 'result':None,
            'error':None, **extra}
    with get_db() as conn:
        result = conn.execute('''INSERT INTO tasks(id,kind,status,created_at,updated_at,owner_id,request_key,request_hash,payload_json)
            VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(request_key) DO NOTHING RETURNING *''',
            (item['id'],kind,'queued',now,now,owner_id,request_key,request_hash,json.dumps(item))).fetchone()
        if result:
            if on_create is not None:
                on_create(conn, item['id'])
            return decode(result), True
        row = conn.execute('SELECT * FROM tasks WHERE request_key=?', (request_key,)).fetchone()
        if row['request_hash'] != request_hash:
            raise ValueError('Idempotency-Key reused with different request')
        return decode(row), False


def update(tid, *, worker_id=None, log_status=None, log_urls=None, usage_uncertain=False, **changes):
    with get_db() as conn:
        begin_write(conn)
        row = conn.execute(lock_row_sql('SELECT * FROM tasks WHERE id=?'), (tid,)).fetchone()
        if not row or (worker_id is not None and row['worker_id'] != worker_id): return None
        item = decode(row)
        terminal = item["status"] in ("completed", "failed", "succeeded", "success", "done")
        if terminal and (log_status is not None or "status" in changes or "progress" in changes):
            return item
        # Identity, ownership and type cannot be changed by progress callbacks.
        changes = {k:v for k,v in changes.items() if k not in ('id','kind','created_at','owner_id')}
        item.update(changes); item['updated_at'] = int(time.time())
        conn.execute('UPDATE tasks SET status=?,updated_at=?,request_key=?,request_hash=?,payload_json=?,version=version+1 WHERE id=?',
                     (item['status'],item['updated_at'],item.get('image_request_key', row['request_key']),
                      item.get('image_request_hash', row['request_hash']),json.dumps(item),tid))
        if changes.get("status") in ("completed", "failed"):
            outcome = "settled" if item["status"] == "completed" else "released"
            if usage_uncertain:
                outcome = "unknown"
            usage.transition(conn, tid, outcome, changes.get("error_code") or item["status"])
        if log_status is not None:
            from app.call_log import finish_task_log
            finish_task_log(tid, media_urls=log_urls, status=log_status,
                            error=changes.get('error'), connection=conn)
        return item


def get(tid):
    with get_db() as conn: return decode(conn.execute('SELECT * FROM tasks WHERE id=?', (tid,)).fetchone())


def for_logs(conn, logs):
    """Fetch one bounded page of tasks without a query per log."""
    ids = list({str(row["upstream_task_id"]).strip() for row in logs if row["upstream_task_id"]})
    if not ids:
        return {}
    marks = ",".join("?" for _ in ids)
    rows = conn.execute(f"SELECT * FROM tasks WHERE id IN ({marks})", ids)
    return {row["id"]: decode(row) for row in rows}


def find_request(key):
    with get_db() as conn: return decode(conn.execute('SELECT * FROM tasks WHERE request_key=?', (key,)).fetchone())


def list_tasks(limit=200, *, owner_id=None):
    with get_db() as conn:
        if owner_id is None:
            rows = conn.execute('SELECT * FROM tasks ORDER BY created_at DESC,id DESC LIMIT ?', (limit,)).fetchall()
        else:
            rows = conn.execute('SELECT * FROM tasks WHERE owner_id=? ORDER BY created_at DESC,id DESC LIMIT ?', (owner_id,limit)).fetchall()
    return [decode(row) for row in rows]


def count_active(kind):
    with get_db() as conn:
        return conn.execute("SELECT COUNT(*) FROM tasks WHERE kind=? AND status IN ('queued','processing')", (kind,)).fetchone()[0]


def discard_unaccepted(tid):
    with get_db() as conn:
        deleted = conn.execute(
            "DELETE FROM tasks WHERE id=? AND status='queued' AND worker_id IS NULL", (tid,),
        ).rowcount
        if deleted:
            usage.transition(conn, tid, "released", "not_admitted")
            conn.execute("DELETE FROM call_logs WHERE upstream_task_id=? AND UPPER(method)='POST'", (tid,))


def claim(tid, worker_id):
    with get_db() as conn:
        return bool(conn.execute("UPDATE tasks SET worker_id=?,status='processing',version=version+1 WHERE id=? AND status='queued' AND worker_id IS NULL",
                                 (worker_id,tid)).rowcount)


def recover_interrupted():
    # Until a durable input/outbox is introduced, never replay an uncertain request.
    with get_db() as conn:
        interrupted = conn.execute("SELECT id,status FROM tasks WHERE status IN ('queued','processing')").fetchall()
    for row in interrupted:
        update(row["id"], status='failed', log_status=503, error_code='server_restarted',
               usage_uncertain=row["status"] != "queued",
               error='服务重启中断了任务；上游是否完成未知，请先核实后再提交')
    usage.recover_streams()
    return len(interrupted)


def import_legacy(path):
    """One-time, all-or-nothing import; malformed history must fail visibly."""
    if not path.is_file(): return 0
    with get_db() as conn:
        begin_write(conn)
        if conn.execute("SELECT 1 FROM meta WHERE key='tasks_json_migrated'").fetchone(): return 0
        records = json.loads(path.read_text())
        if not isinstance(records, dict): raise ValueError('旧任务 JSON 必须为对象')
        count = 0
        for tid, item in records.items():
            if not isinstance(item, dict) or item.get('id', tid) != tid or item.get('kind') not in ('image','video'):
                raise ValueError('旧任务记录无效；迁移未提交，请先修复或从备份恢复')
            created, updated = int(item.get('created_at') or time.time()), int(item.get('updated_at') or time.time())
            conn.execute('''INSERT INTO tasks(id,kind,status,created_at,updated_at,owner_id,request_key,request_hash,payload_json)
                VALUES(?,?,?,?,?,'legacy-admin',?,?,?) ON CONFLICT(id) DO NOTHING''',
                (tid,item['kind'],item.get('status','failed'),created,updated,item.get('image_request_key'),item.get('image_request_hash'),json.dumps(item)))
            count += 1
        conn.execute("INSERT INTO meta(key,value) VALUES('tasks_json_migrated','1')")
    return count
