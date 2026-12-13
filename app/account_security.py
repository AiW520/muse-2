"""Authorized account import and read-only protocol verification."""
import asyncio
import json
import re
import sqlite3
from dataclasses import dataclass

from app.db import get_db
from app.pool import store
from app.muse_engine.engine import MuseAuthError, MuseGenerationError, MuseProxyError
from app.upstream_errors import UpstreamHTTPError

_COOKIE_NAME = re.compile(r'^[!#$%&\'*+.^_`|~0-9a-zA-Z-]+$')


def validate_cookies(value):
    if isinstance(value, str):
        if len(value) > 65536 or '\r' in value or '\n' in value:
            raise ValueError('Cookie 超长或含非法换行')
        cookies = {}
        for part in value.split(';'):
            if not part.strip():
                continue
            if '=' not in part:
                raise ValueError('Cookie 必须为 name=value 格式')
            k, v = part.strip().split('=', 1)
            if k in cookies:
                raise ValueError('同一 Cookie 名称不可重复')
            cookies[k] = v.strip()
    elif isinstance(value, dict):
        cookies = dict(value)
    else:
        raise ValueError('Cookie 必须为字符串或对象')
    if not cookies or len(cookies) > 100 or len(json.dumps(cookies)) > 65536:
        raise ValueError('Cookie 为空或超过大小限制')
    for k, v in cookies.items():
        if not isinstance(k, str) or not _COOKIE_NAME.fullmatch(k) or not isinstance(v, str):
            raise ValueError('Cookie 名称或值不合法')
        if any(ord(c) < 32 or ord(c) == 127 or c == ';' for c in v):
            raise ValueError('Cookie 含非法字符')
    if not cookies.get('hatch_sess'):
        raise ValueError('缺少 hatch_sess：请从已授权账号导入完整 Cookie')
    return cookies


def parse_import(text='', *, items=None, cookies=None, label='', email='', note=''):
    if items is not None:
        raw = items
    elif text.strip().startswith(('[', '{')):
        try:
            raw = json.loads(text)
        except ValueError:
            raise ValueError('JSON 格式错误') from None
    elif text.strip():
        raw = []
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            name, value = '', line
            for sep in ('----', '|'):
                if sep in line:
                    head, tail = line.split(sep, 1)
                    if '=' not in head:
                        name, value = head.strip(), tail.strip()
                        break
            raw.append({'label': name, 'cookies': value})
    else:
        raw = [{'label': label, 'email': email, 'note': note, 'cookies': cookies}]
    if isinstance(raw, dict):
        raw = raw.get('accounts', [raw])
    if not isinstance(raw, list) or not 1 <= len(raw) <= 100:
        raise ValueError('每次导入 1–100 个账号')
    out = []
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f'第 {i+1} 项必须是账号对象')
        if item.get('auth_type', 'cookie') != 'cookie' or any(k in item for k in ('token', 'access_token', 'refresh_token')):
            raise ValueError('当前 Muse 引擎仅验证 Cookie；尚无已验证的独立 Token 导入流程')
        value = item.get('cookies') or item.get('cookie_header') or item.get('cookie')
        # Also accept a JSON Cookie map as a single account.
        if value is None and 'hatch_sess' in item:
            value = item
        try:
            normalized = validate_cookies(value)
        except ValueError as exc:
            raise ValueError(f'第 {i+1} 项：{exc}') from None
        out.append({'cookies': normalized, 'label': str(item.get('label') or item.get('name') or '')[:120],
                    'email': str(item.get('email') or '')[:254], 'note': str(item.get('note') or '')[:2000],
                    'proxy_id': item.get('proxy_id'), 'tags': item.get('tags', []), 'group_ids': item.get('group_ids', [])})
    return out


def audit(actor, action, object_id=None, **detail):
    # Callers pass only counts/state/IDs, never raw request payloads.
    with get_db() as conn:
        conn.execute('INSERT INTO audit_logs(actor,action,object_id,detail) VALUES(?,?,?,?)',
                     (actor, action, object_id, json.dumps(detail, ensure_ascii=False)))


def save_validation(aid, state, message, workspace=None, *, version=None):
    with get_db() as conn:
        query = "UPDATE pool_accounts SET auth_state=?,auth_error=?,auth_checked_at=CURRENT_TIMESTAMP,workspace_json=?,ok=?,assigned=?,checked_at=CURRENT_TIMESTAMP WHERE id=?"
        values = [state, message, json.dumps(workspace or {}), int(state == 'valid'), int((workspace or {}).get('status') == 'assigned'), aid]
        if version is not None:
            query += ' AND credential_version=?'
            values.append(version)
        return bool(conn.execute(query, values).rowcount)


def verify_account(aid, *, recover_workspace=False):
    """Verify on a worker thread; explicit recovery may wake an existing workspace."""
    from app import proxies
    from app.muse_engine import service
    from app.muse_engine.protocol_pool import drop_worker
    from app.muse_engine.protocol_client import HatchProtocolClient, WorkspaceNotReady, BootstrapTimeout
    with service.scheduler.maintenance([aid]):
        row = store.get(aid)
        if not row:
            raise ValueError('账号不存在')
        if row.get('cooldown_until') and row['cooldown_until'] > __import__('time').time():
            return {'ok': False, 'state': row['auth_state'], 'message': '上游冷却期内，请等待后再检测'}
        if recover_workspace and not row['enabled']:
            return {'ok': False, 'state': 'disabled', 'message': '请先启用账号再恢复工作区'}
        version = row['credential_version']
        error_code = None
        drop_worker(aid)
        pid = None
        client = None
        workspace = {}
        try:
            cookies, _ = store.get_cookies(aid)
            validate_cookies(cookies)
            pid = proxies.effective_id(row)
            proxy = proxies.get_config(pid, allow_failed=True) if pid else None
            client = HatchProtocolClient(cookies, proxy=proxy)
            async def probe():
                try:
                    await client.connect(allow_wake=recover_workspace)
                    client.verification_stage = "subscription"
                    await asyncio.wait_for(client.subscribe(), timeout=15)
                    client.verification_stage = "complete"
                finally:
                    await client.close()
            asyncio.run(probe())
            workspace = dict(client.workspace)
            if pid:
                with get_db() as conn:
                    conn.execute("UPDATE proxies SET health='healthy',last_error=NULL WHERE id=?", (pid,))
            state, message = 'valid', ''
        except WorkspaceNotReady as exc:
            state, message, error_code = 'workspace_required', str(exc), exc.code
        except BootstrapTimeout:
            state, message, error_code = 'unavailable', '上游请求超时，请稍后检查；未将代理判为失效', 'upstream_timeout'
        except MuseAuthError:
            state, message = 'invalid', '授权已失效，请在官网完成登录后更新 Cookie'
        except MuseProxyError:
            state, message = 'proxy_error', '绑定代理不可用；未切换出口或直连'
            if pid:
                proxies.mark_failed(pid)
        except UpstreamHTTPError as exc:
            state = 'rate_limited' if exc.status_code == 429 else 'forbidden' if exc.status_code == 403 else 'unavailable'
            message = f'上游 HTTP {exc.status_code}，请检查授权或稍后重试'
            if exc.status_code == 429:
                with get_db() as conn:
                    conn.execute('UPDATE pool_accounts SET cooldown_until=? WHERE id=?',
                                 (int(__import__('time').time()) + (exc.retry_after or 60), aid))
        except MuseGenerationError as exc:
            # Only known public reasons are shown. Never echo unknown exception payloads.
            text = str(exc).lower()
            if 'confidential' in text or 'cvm' in text:
                state, message = 'unsupported', '当前协议不支持此工作区认证类型；请使用上游支持的授权流程'
            elif text.startswith('noise websocket connection failed'):
                state = 'unavailable'
                if 'timeout' in text:
                    message, error_code = '实时服务连接超时，请检查当前出口', 'realtime_timeout'
                elif 'ssl' in text:
                    message, error_code = '实时服务 TLS 握手失败，请检查证书与网络', 'realtime_tls'
                elif 'connectionreset' in text:
                    message, error_code = '实时服务连接被重置，请检查当前出口', 'realtime_reset'
                else:
                    message, error_code = '实时服务连接未完成，请检查当前出口及服务状态', 'realtime_failed'
            elif 'workspace' in text or 'not running' in text:
                state, message = 'workspace_required', '工作区未分配或未运行，请在官网确认授权及工作区状态'
            else:
                state, message = 'unavailable', '协议授权检测未完成，请检查网络与会话状态'
        except Exception:
            state, message = 'unavailable', '授权检测失败；不会将账号标记为可用'
        if client:
            workspace = dict(client.workspace)
            workspace['verification_stage'] = getattr(client, 'verification_stage', 'session')
            workspace['wake_requested'] = getattr(client, 'wake_requested', False)
            workspace['error_code'] = error_code
            stages = {'session': '读取会话', 'wake': '唤醒工作区', 'workspace_wait': '等待工作区就绪',
                      'token': '获取协议授权', 'websocket': '连接实时服务', 'noise': '建立加密连接', 'subscription': '验证会话订阅'}
            if state != 'valid':
                message = stages.get(workspace['verification_stage'], '验证') + '：' + message
        if not save_validation(aid, state, message, workspace, version=version):
            return {'ok': False, 'state': 'pending', 'message': '检测期间配置变化，请重新检测'}
        return {'ok': state == 'valid', 'state': state, 'assigned': workspace.get('status') == 'assigned', 'workspace': workspace, 'message': message, 'error_code': error_code}
