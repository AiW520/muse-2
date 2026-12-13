"""Account routes override a single optional default. Secrets stay in proxies."""
import asyncio
import json
import ssl
import time
import uuid

import requests
import websockets
from websockets.exceptions import InvalidProxy, InvalidStatus, ProxyError
from fastapi import HTTPException
from app.db import get_db
from app.credentials import encrypt_dict, decrypt_dict
from app.muse_engine.browser_proxy import HTTPProxyRelay, normalize_proxy_dict, request_proxy_context
from app.muse_engine.engine import MuseProxyError


_DEFAULT = 'global_egress_proxy_id'
_INHERITS = "(proxy_id IS NULL AND COALESCE(proxy_json, '')='')"


def default_id(conn):
    row = conn.execute('SELECT value FROM app_settings WHERE key=?', (_DEFAULT,)).fetchone()
    if row is None:
        return None
    try:
        pid = json.loads(row[0])
    except (ValueError, TypeError):
        pid = None
    if not isinstance(pid, str) or not pid.strip():
        raise MuseProxyError('全局出口配置损坏，已禁止直连')
    return pid


def effective_id(row):
    if row.get('proxy_id'):
        return row['proxy_id']
    if row.get('proxy_json'):
        raise MuseProxyError('账号代理尚未迁移，禁止直连')
    if '_default_proxy_id' in row:
        return row['_default_proxy_id']
    with get_db() as conn:
        return default_id(conn)


def _linked_filter(conn, pid):
    return 'proxy_id=? OR ' + _INHERITS if pid == default_id(conn) else 'proxy_id=?'


def default_route():
    with get_db() as conn:
        return {'proxy_id': default_id(conn),
                'inheriting': conn.execute('SELECT COUNT(*) FROM pool_accounts WHERE ' + _INHERITS).fetchone()[0]}


def set_default(pid):
    """Caller holds NETWORK_LOCK. Publish route and invalidate approvals atomically."""
    from app.muse_engine.service import scheduler
    from app.muse_engine.protocol_pool import drop_worker
    with get_db() as conn:
        if pid == default_id(conn):
            return 0
        ids = [r[0] for r in conn.execute('SELECT id FROM pool_accounts WHERE ' + _INHERITS)]
    if pid is not None:
        try:
            get_config(pid)
        except MuseProxyError:
            raise HTTPException(400, '请选择已启用且可用的代理') from None
    with scheduler.maintenance(ids):
        with get_db() as conn:
            if pid is None:
                conn.execute('DELETE FROM app_settings WHERE key=?', (_DEFAULT,))
            else:
                conn.execute('INSERT INTO app_settings(key,value,updated_at) VALUES(?,?,CURRENT_TIMESTAMP) '
                             'ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=CURRENT_TIMESTAMP',
                             (_DEFAULT, json.dumps(pid)))
            conn.execute("UPDATE pool_accounts SET auth_state='pending',auth_error='全局出口已修改，请重新检测',"
                         "credential_version=credential_version+1 WHERE " + _INHERITS)
        for aid in ids:
            drop_worker(aid)
    return len(ids)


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
        return [r[0] for r in conn.execute('SELECT id FROM pool_accounts WHERE ' + _linked_filter(conn, pid), (pid,))]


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
            conn.execute("UPDATE proxies SET name=?,server=?,config_enc=?,enabled=?,health='unknown',last_error=NULL,checked_at=NULL,latency_ms=NULL,version=version+1,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                         (fields.get('name', row['name']), config['server'], encrypt_dict(config), int(fields.get('enabled', row['enabled'])), pid))
            conn.execute("UPDATE pool_accounts SET auth_state='pending',auth_error='代理配置已修改，请重新检测授权',credential_version=credential_version+1 WHERE " + _linked_filter(conn, pid), (pid,))
        for aid in ids:
            drop_worker(aid)


def delete(pid):
    with get_db() as conn:
        if pid == default_id(conn):
            raise HTTPException(409, '全局出口正在使用该代理，请先更改全局出口')
        if conn.execute('SELECT 1 FROM pool_accounts WHERE proxy_id=? LIMIT 1', (pid,)).fetchone():
            raise HTTPException(409, '代理仍绑定账号，请先手动更换网络配置')
        if not conn.execute('DELETE FROM proxies WHERE id=?', (pid,)).rowcount:
            raise HTTPException(404, '代理不存在')


def mark_failed(pid, reason='代理连接失败，请修复后检测'):
    with get_db() as conn:
        conn.execute("UPDATE proxies SET health='failed',latency_ms=NULL,last_error=?,checked_at=CURRENT_TIMESTAMP WHERE id=?", (reason, pid))
        conn.execute("UPDATE pool_accounts SET auth_state='proxy_error',auth_error=? WHERE " + _linked_filter(conn, pid), (reason, pid))


async def _check_websocket(relay_url):
    # Anonymous probe. Never send account credentials or follow a redirect.
    class FixedEndpoint(websockets.connect):
        def process_redirect(self, exc):
            return exc

    try:
        async with FixedEndpoint('wss://hatch.metaaivm.com/', proxy=relay_url,
                                 open_timeout=10, close_timeout=2, ping_interval=None,
                                 max_size=0, user_agent_header=None):
            return 101
    except InvalidStatus as exc:
        return int(exc.response.status_code)


def _probe(name, config):
    if name == 'websocket':
        relay = HTTPProxyRelay(config)
        try:
            status = asyncio.run(_check_websocket(relay.url))
        finally:
            relay.close()
    else:
        url = 'https://muse.ai/' if name == 'site' else 'https://hatch.metaaivm.com/'
        with requests.Session() as session, request_proxy_context(config) as options:
            session.trust_env = False
            with session.get(url, timeout=10, allow_redirects=False, stream=True, **options) as response:
                status = response.status_code
    if status == 407:
        raise MuseProxyError()
    # Some realtime hosts require authorization even for /. A denial confirms
    # network reachability only. Never claim that a 4xx established a socket.
    if status >= 400 and not (name != 'site' and status in (400, 401, 403, 404, 405, 426)):
        raise requests.HTTPError(str(status))
    if name == 'websocket' and status != 101 and status < 400:
        raise requests.HTTPError(str(status))
    return status


def check(pid):
    """Check the configured route only, independent of any account."""
    try:
        config = get_config(pid, allow_failed=True)
    except MuseProxyError:
        raise HTTPException(400, '代理已停用或配置无效') from None
    start = time.monotonic()
    stages = {}
    for name, label in [('site', '官网'), ('realtime', '实时服务'), ('websocket', 'WebSocket')]:
        t0 = time.monotonic()
        try:
            status = _probe(name, config)
        except Exception as exc:
            proxy_failure = isinstance(exc, (requests.exceptions.ProxyError, MuseProxyError, InvalidProxy, ProxyError))
            if proxy_failure:
                reason = '代理连接或认证失败'
            elif isinstance(exc, (requests.exceptions.SSLError, ssl.SSLError)):
                reason = 'TLS 验证失败'
            elif isinstance(exc, (requests.Timeout, TimeoutError, asyncio.TimeoutError)):
                reason = '连接超时'
            elif isinstance(exc, requests.HTTPError) and str(exc).isdigit():
                reason = f'HTTP {exc}'
            else:
                reason = '网络连接未完成'
            error = f'{label}检测失败（{reason}）'
            stages[name] = {'ok': False, 'error': reason}
            if proxy_failure:
                mark_failed(pid, error)
            else:
                with get_db() as conn:
                    conn.execute("UPDATE proxies SET health=CASE WHEN health='failed' THEN health ELSE 'unknown' END,"
                                 "last_error=?,latency_ms=NULL,checked_at=CURRENT_TIMESTAMP WHERE id=?", (error, pid))
            return {'ok': False, 'error': error, 'stages': stages}
        stages[name] = {'ok': True, 'status': status, 'latency_ms': round((time.monotonic()-t0)*1000)}
    upgraded = status == 101
    stages['websocket'].update(ok=upgraded, upgraded=upgraded)
    ws_note = 'WebSocket 已升级' if upgraded else f'匿名请求 HTTP {status}，WebSocket 升级未验证'
    latency = round((time.monotonic()-start)*1000)
    with get_db() as conn:
        conn.execute("UPDATE proxies SET health='healthy',latency_ms=?,last_error=NULL,checked_at=CURRENT_TIMESTAMP WHERE id=?", (latency, pid))
    return {'ok': True, 'latency_ms': latency, 'stages': stages,
            'message': f"官网 {stages['site']['latency_ms']} ms，实时 TLS {stages['realtime']['latency_ms']} ms。{ws_note}。账号授权需另行检测"}
