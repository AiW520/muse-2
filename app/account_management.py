"""Administrative mutations share account leases with generation."""
import json
import sqlite3
import threading
from fastapi import HTTPException
from app.db import get_db, INTEGRITY_ERRORS
from app.pool import store

NETWORK_LOCK = threading.RLock()


def validate_metadata(proxy_id=None, group_ids=None, tags=None):
    if tags is not None and (not isinstance(tags, list) or len(tags) > 20 or any(not isinstance(t, str) or len(t) > 40 for t in tags)):
        raise ValueError('最多 20 个标签，每个标签最多 40 字符')
    if group_ids is not None and (not isinstance(group_ids, list) or len(group_ids) > 50 or any(not isinstance(g, str) for g in group_ids)):
        raise ValueError('分组 ID 格式错误')
    with get_db() as conn:
        if proxy_id is not None:
            row = conn.execute('SELECT id,enabled FROM proxies WHERE id=?', (proxy_id,)).fetchone()
            if not row or not row['enabled']:
                raise ValueError('绑定代理不存在或已停用')
        for gid in group_ids or []:
            if not conn.execute('SELECT id FROM account_groups WHERE id=?', (gid,)).fetchone():
                raise ValueError('分组不存在')


def configure(ids, *, proxy_id=None, change_proxy=False, group_ids=None, tags=None):
    from app.muse_engine.service import scheduler
    from app.muse_engine.protocol_pool import drop_worker
    with NETWORK_LOCK, scheduler.maintenance(ids):
        validate_metadata(proxy_id if change_proxy else None, group_ids, tags)
        with get_db() as conn:
            for aid in ids:
                if not conn.execute('SELECT id FROM pool_accounts WHERE id=?', (aid,)).fetchone():
                    raise ValueError('账号不存在')
                if change_proxy:
                    conn.execute("UPDATE pool_accounts SET proxy_id=?,proxy_json=NULL,auth_state='pending',auth_error='网络配置改变，请重新检测',credential_version=credential_version+1 WHERE id=?", (proxy_id, aid))
                if tags is not None:
                    conn.execute('UPDATE pool_accounts SET tags_json=? WHERE id=?', (json.dumps(tags, ensure_ascii=False), aid))
                if group_ids is not None:
                    conn.execute('DELETE FROM account_group_members WHERE account_id=?', (aid,))
                    for gid in set(group_ids):
                        conn.execute('INSERT INTO account_group_members(account_id,group_id) VALUES(?,?)', (aid, gid))
        if change_proxy:
            for aid in ids:
                drop_worker(aid)


def patch(aid, fields):
    from app.muse_engine.service import scheduler
    from app.muse_engine.protocol_pool import drop_worker
    with NETWORK_LOCK, scheduler.maintenance([aid]):
        if not store.get(aid):
            raise HTTPException(404, '账号不存在')
        try:
            item = store.update(aid, **fields)
        except INTEGRITY_ERRORS:
            raise HTTPException(409, '该凭证已绑定其他账号') from None
        if fields.get('cookie_header') is not None or fields.get('cookies') is not None or fields.get('enabled') is False:
            drop_worker(aid)
        return item


def delete(aid):
    from app.muse_engine.service import scheduler
    from app.muse_engine.protocol_pool import drop_worker
    with NETWORK_LOCK, scheduler.maintenance([aid]):
        if not store.delete(aid):
            raise HTTPException(404, '账号不存在')
        drop_worker(aid)


def public(aid):
    item = store.get_public(aid)
    if not item:
        return None
    with get_db() as conn:
        item['groups'] = [dict(r) for r in conn.execute('SELECT g.id,g.name FROM account_groups g JOIN account_group_members m ON m.group_id=g.id WHERE m.account_id=?', (aid,))]
        stats = conn.execute('SELECT COUNT(*) AS requests,SUM(CASE WHEN status>=200 AND status<300 THEN 1 ELSE 0 END) AS succeeded,SUM(CASE WHEN status>=400 THEN 1 ELSE 0 END) AS failed FROM call_logs WHERE account_id=?', (aid,)).fetchone()
        item['request_stats'] = dict(stats)
    from app.muse_engine.service import scheduler
    item['active_tasks'] = int(scheduler.account_active(aid))
    item['concurrency'] = 1
    return item
