"""Explicit per-account network configuration, encrypted at rest."""
import json
import time
import uuid

from fastapi import HTTPException
from app.db import get_db
from app.credentials import encrypt_dict, decrypt_dict
from app.muse_engine.browser_proxy import normalize_proxy_dict, request_proxy_context
from app.muse_engine.engine import MuseProxyError


def public(row):
    item = dict(row)
    cfg = decrypt_dict(item.pop('config_enc'))
    item['username'] = cfg.get('username', '')
    item['has_password'] = bool(cfg.get('password'))
    item['enabled'] = bool(item['enabled'])
    return item


def list_proxies():
    with get_db() as conn:
        rows = conn.execute('SELECT p.*, (SELECT COUNT(*) FROM pool_accounts a WHERE a.proxy_id=p.id) AS account_count FROM proxies p ORDER BY p.created_at DESC').fetchall()
    return [public(r) for r in rows]


def get_public(pid):
    with get_db() as conn:
        row = conn.execute('SELECT * FROM proxies WHERE id=?', (pid,)).fetchone()
    return public(row) if row else None


def get_config(pid, *, allow_failed=False):
    with get_db() as conn:
        row = conn.execute('SELECT * FROM proxies WHERE id=?', (pid,)).fetchone()
    if not row or not row['enabled'] or (row['health'] == 'failed' and not allow_failed):
        raise MuseProxyError('绑定代理不可用，账号已暂停；请检测或修复代理')
    config = decrypt_dict(row['config_enc'])
    if not config.get('server'):
        raise MuseProxyError('代理配置无法解密或无效；未回退直连')
    return config


def validate_config(config):
    result = normalize_proxy_dict(config)
    if not result or not result.get('server'):
        raise ValueError('代理地址不能为空')
    if any('{' in str(v) or '}' in str(v) for v in result.values()):
        raise ValueError('不支持动态代理占位符，请填写固定网络配置')
    for value in result.values():
        if any(ord(c) < 32 for c in str(value)):
            raise ValueError('代理配置不可含控制字符')
    return result


def create(name, config, enabled=True):
    config = validate_config(config)
    pid = uuid.uuid4().hex
    with get_db() as conn:
        conn.execute('INSERT INTO proxies(id,name,server,config_enc,enabled) VALUES(?,?,?,?,?)',
                     (pid, name[:120], config['server'], encrypt_dict(config), int(enabled)))
    return pid


def linked_accounts(pid):
    with get_db() as conn:
        return [r[0] for r in conn.execute('SELECT id FROM pool_accounts WHERE proxy_id=?', (pid,))]


def update(pid, fields):
    from app.muse_engine.service import scheduler
    from app.muse_engine.protocol_pool import drop_worker
    ids = linked_accounts(pid)
    with scheduler.maintenance(ids):
        with get_db() as conn:
            row = conn.execute('SELECT * FROM proxies WHERE id=?', (pid,)).fetchone()
            if not row:
                raise HTTPException(404, '代理不存在')
            config = decrypt_dict(row['config_enc'])
            config.update({k: fields[k] for k in ('server', 'username', 'password') if k in fields and fields[k] is not None})
            config = validate_config(config)
            conn.execute("UPDATE proxies SET name=?,server=?,config_enc=?,enabled=?,health='unknown',last_error=NULL,version=version+1,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                         (fields.get('name', row['name']), config['server'], encrypt_dict(config), int(fields.get('enabled', row['enabled'])), pid))
            conn.execute("UPDATE pool_accounts SET auth_state='pending',auth_error='代理配置已修改，请重新检测授权',credential_version=credential_version+1 WHERE proxy_id=?", (pid,))
        for aid in ids:
            drop_worker(aid)


def delete(pid):
    with get_db() as conn:
        if conn.execute('SELECT 1 FROM pool_accounts WHERE proxy_id=? LIMIT 1', (pid,)).fetchone():
            raise HTTPException(409, '代理仍绑定账号，请先手动更换网络配置')
        if not conn.execute('DELETE FROM proxies WHERE id=?', (pid,)).rowcount:
            raise HTTPException(404, '代理不存在')


def mark_failed(pid, reason='代理连接失败，请修复后检测'):
    with get_db() as conn:
        conn.execute("UPDATE proxies SET health='failed',last_error=?,checked_at=CURRENT_TIMESTAMP WHERE id=?", (reason, pid))
        conn.execute("UPDATE pool_accounts SET auth_state='proxy_error',auth_error=? WHERE proxy_id=?", (reason, pid))


def check(pid):
    import requests
    config = get_config(pid, allow_failed=True)
    start = time.monotonic()
    try:
        with requests.Session() as session, request_proxy_context(config) as options:
            session.trust_env = False
            # A fixed unauthenticated endpoint; account cookies never leave here.
            result = session.get('https://muse.ai/', timeout=12, allow_redirects=False, stream=True, **options)
            try:
                if result.status_code >= 400:
                    raise MuseProxyError('代理检测返回非成功状态')
            finally:
                result.close()
        latency = round((time.monotonic() - start) * 1000)
        with get_db() as conn:
            conn.execute("UPDATE proxies SET health='healthy',latency_ms=?,last_error=NULL,checked_at=CURRENT_TIMESTAMP WHERE id=?", (latency, pid))
        return {'ok': True, 'latency_ms': latency, 'message': '出口连通；账号仍需单独检测授权'}
    except (requests.RequestException, MuseProxyError):
        mark_failed(pid)
        return {'ok': False, 'error': '代理检测失败，关联账号已暂停；未回退直连'}
