"""Explicit proxies and administrative account groups."""
import asyncio
import sqlite3
import uuid
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from app.auth_admin import require_admin
from app.db import get_db, INTEGRITY_ERRORS
from app import proxies
from app.account_management import configure, NETWORK_LOCK
from app.account_security import audit

router = APIRouter(tags=['network'])


class ProxyCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    server: str = Field(min_length=1, max_length=1000)
    username: str = Field(default='', max_length=255)
    password: str = Field(default='', max_length=255)
    enabled: bool = True


class ProxyPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    server: str | None = Field(default=None, min_length=1, max_length=1000)
    username: str | None = Field(default=None, max_length=255)
    password: str | None = Field(default=None, max_length=255)
    enabled: bool | None = None


@router.get('/proxies')
def list_proxies(request: Request):
    require_admin(request)
    with NETWORK_LOCK:
        route = proxies.default_route()
        items = proxies.list_proxies()
        for item in items:
            if item['id'] == route['proxy_id']:
                item['account_count'] += route['inheriting']
        return {'ok': True, 'items': items, 'default_route': route}


class DefaultRoute(BaseModel):
    proxy_id: str | None = Field(..., min_length=1, max_length=128)


@router.put('/proxies/default')
def set_default_route(body: DefaultRoute, request: Request):
    actor = require_admin(request)
    with NETWORK_LOCK:
        affected = proxies.set_default(body.proxy_id)
        audit(actor, 'proxy.default', body.proxy_id, affected=affected)
    return {'ok': True, 'affected': affected, 'proxy_id': body.proxy_id}


@router.post('/proxies')
def create_proxy(body: ProxyCreate, request: Request):
    actor = require_admin(request)
    try:
        pid = proxies.create(body.name, body.model_dump(include={'server','username','password'}), body.enabled)
    except ValueError:
        raise HTTPException(400, '代理格式错误：使用固定 HTTP、HTTPS 或 SOCKS5 地址') from None
    audit(actor, 'proxy.create', pid)
    return {'ok': True, 'id': pid}


@router.patch('/proxies/{pid}')
def update_proxy(pid: str, body: ProxyPatch, request: Request):
    actor = require_admin(request)
    try:
        with NETWORK_LOCK:
            proxies.update(pid, body.model_dump(exclude_unset=True, exclude_none=True))
    except ValueError:
        raise HTTPException(400, '代理配置无效') from None
    audit(actor, 'proxy.update', pid)
    return {'ok': True}


@router.delete('/proxies/{pid}')
def delete_proxy(pid: str, request: Request):
    actor = require_admin(request)
    with NETWORK_LOCK:
        proxies.delete(pid)
    audit(actor, 'proxy.delete', pid)
    return {'ok': True}


@router.post('/proxies/{pid}/check')
def check_proxy(pid: str, request: Request):
    actor = require_admin(request)
    from app.muse_engine.service import scheduler
    with NETWORK_LOCK, scheduler.maintenance(proxies.linked_accounts(pid)):
        result = proxies.check(pid)
    audit(actor, 'proxy.check', pid, ok=result['ok'])
    return result


class NetworkBatch(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=100)
    proxy_id: str | None = None
    group_ids: list[str] | None = Field(default=None, max_length=50)
    tags: list[str] | None = Field(default=None, max_length=20)


@router.post('/accounts/network')
def configure_accounts(body: NetworkBatch, request: Request):
    actor = require_admin(request)
    try:
        configure(list(set(body.ids)), proxy_id=body.proxy_id, change_proxy='proxy_id' in body.model_fields_set,
                  group_ids=body.group_ids, tags=body.tags)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    audit(actor, 'account.configure', count=len(body.ids), network_changed='proxy_id' in body.model_fields_set)
    return {'ok': True, 'affected': len(set(body.ids)), 'message': '网络变更后需重新检测授权'}


class GroupBody(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    note: str = Field(default='', max_length=2000)


@router.get('/account-groups')
def list_groups(request: Request):
    require_admin(request)
    with get_db() as conn:
        rows = conn.execute('SELECT g.*, (SELECT COUNT(*) FROM account_group_members m WHERE m.group_id=g.id) AS account_count FROM account_groups g ORDER BY name').fetchall()
    return {'ok': True, 'items': [dict(r) for r in rows]}


@router.post('/account-groups')
def create_group(body: GroupBody, request: Request):
    actor = require_admin(request)
    gid = uuid.uuid4().hex
    try:
        with get_db() as conn:
            conn.execute('INSERT INTO account_groups(id,name,note) VALUES(?,?,?)', (gid, body.name, body.note))
    except INTEGRITY_ERRORS:
        raise HTTPException(409, '分组名称已存在') from None
    audit(actor, 'group.create', gid)
    return {'ok': True, 'id': gid}


@router.patch('/account-groups/{gid}')
def edit_group(gid: str, body: GroupBody, request: Request):
    actor = require_admin(request)
    try:
        with get_db() as conn:
            if not conn.execute('UPDATE account_groups SET name=?,note=? WHERE id=?', (body.name, body.note, gid)).rowcount:
                raise HTTPException(404, '分组不存在')
    except INTEGRITY_ERRORS:
        raise HTTPException(409, '分组名称已存在') from None
    audit(actor, 'group.update', gid)
    return {'ok': True}


@router.delete('/account-groups/{gid}')
def delete_group(gid: str, request: Request):
    actor = require_admin(request)
    with get_db() as conn:
        if not conn.execute('DELETE FROM account_groups WHERE id=?', (gid,)).rowcount:
            raise HTTPException(404, '分组不存在')
    audit(actor, 'group.delete', gid)
    return {'ok': True}
