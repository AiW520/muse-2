"""Accounts pool — local SQLite authority (plan §12 P1). Cookie ciphertext never echoed."""

from __future__ import annotations

import asyncio
import csv
import io
import logging
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from app.auth_admin import require_admin
from app.pool import store as pool_store
from app.signup.fingerprint import fingerprint_label_zh

logger = logging.getLogger("muse-proxy.accounts")

router = APIRouter(prefix="/accounts", tags=["accounts"])


def _enrich_fp(item: dict[str, Any]) -> dict[str, Any]:
    fp = item.get("fingerprint")
    if isinstance(fp, dict):
        pid = fp.get("profile_id") or ""
        label = fingerprint_label_zh(pid) if pid else ""
        ua = (fp.get("user_agent") or fp.get("ua") or "")[:80]
        item["fingerprint_profile"] = pid or None
        item["fingerprint_label"] = label or None
        item["fingerprint_summary"] = label or (ua[:40] + "…" if ua else ("已记录" if fp else ""))
        if "fingerprint_text" not in item:
            import json as _json

            item["fingerprint_text"] = _json.dumps(fp, ensure_ascii=False, indent=2)
    else:
        item.setdefault("fingerprint_summary", "")
        item.setdefault("fingerprint_text", "")
    item["fingerprint_readonly"] = True
    return item


def parse_import_lines(text: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        label = ""
        body = line
        if "----" in line:
            head, tail = line.split("----", 1)
            if "=" not in head.strip() or "hatch_" in tail or ";" in tail or "=" in tail:
                label, body = head.strip(), tail.strip()
        elif "|" in line:
            head, tail = line.split("|", 1)
            if "=" not in head:
                label, body = head.strip(), tail.strip()
        if not body.strip():
            continue
        out.append((label, body.strip()))
    return out


@router.get("")
def list_accounts(
    request: Request,
    status: str = Query(default="all"),
    q: str = Query(default=""),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
    size: int | None = Query(default=None, ge=1, le=200),
):
    require_admin(request)
    if size is not None:
        page_size = size
    from app.account_management import public
    accounts = pool_store.list_public(status=status, q=q)
    total = len(accounts)
    pages = max(1, (total + page_size - 1) // page_size)
    page = min(page, pages)
    offset = (page - 1) * page_size
    items = [_enrich_fp(public(a['id'])) for a in accounts[offset : offset + page_size]]
    return {
        "ok": True,
        "items": items,
        "page": page,
        "page_size": page_size,
        "total": total,
        "pages": pages,
        "stats": pool_store.stats(),
        "source": "local",
    }


@router.get("/export")
async def export_accounts(
    request: Request,
    all: int = Query(default=1),
    ids: str = Query(default=""),
):
    require_admin(request)
    rows = pool_store.list_public()
    id_set = {x.strip() for x in ids.split(",") if x.strip()} if ids else set()
    if id_set:
        rows = [r for r in rows if str(r.get("id")) in id_set]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(
        [
            "id",
            "label",
            "email",
            "enabled",
            "status",
            "ok",
            "expires_at",
            "cookie_count",
            "last_used",
            "note",
            "use_count",
        ]
    )
    for r in rows:
        w.writerow(
            [
                r.get("id"),
                r.get("label"),
                r.get("email"),
                r.get("enabled"),
                r.get("status"),
                r.get("ok"),
                r.get("expires_at"),
                r.get("cookie_count"),
                r.get("last_used"),
                r.get("note"),
                r.get("use_count"),
            ]
        )
    return PlainTextResponse(
        buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="accounts-export.csv"'},
    )


class ImportBody(BaseModel):
    text: str = Field(default='', max_length=6_600_000)
    batch: str | None = Field(default=None, max_length=6_600_000)
    items: list[dict] | None = Field(default=None, max_length=100)
    cookie_header: str | None = None
    cookies: dict[str, str] | None = None
    label: str = ''
    email: str = ''
    name: str = ''
    note: str = ''
    replace: bool = False


@router.post('/import')
async def import_accounts(body: ImportBody, request: Request):
    actor = require_admin(request)
    from app.account_security import parse_import, verify_account, audit
    from app.account_management import configure, validate_metadata, NETWORK_LOCK
    if body.replace:
        raise HTTPException(400, '不再支持导入时清空账号池，请使用明确的账号删除操作')
    try:
        rows = parse_import(body.text or body.batch or '', items=body.items,
                            cookies=body.cookies or body.cookie_header,
                            label=body.label or body.name, email=body.email, note=body.note)
        for row in rows:
            validate_metadata(row['proxy_id'], row['group_ids'], row['tags'])
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    results = []
    # Bounded batch: no unbounded task creation or upstream account registration.
    for row in rows:
        def save():
            with NETWORK_LOCK:
                item = pool_store.add_account(cookies=row['cookies'], label=row['label'], email=row['email'], note=row['note'])
                configure([item['id']], proxy_id=row['proxy_id'], change_proxy=row['proxy_id'] is not None, group_ids=row['group_ids'], tags=row['tags'])
                return item
        try:
            item = await asyncio.to_thread(save)
        except pool_store.DuplicateAccount as exc:
            results.append({'id': exc.account_id, 'duplicate': True, 'state': 'duplicate'})
            continue
        result = await asyncio.to_thread(verify_account, item['id'])
        results.append({'id': item['id'], 'duplicate': False, **result})
        audit(actor, 'account.import', item['id'], state=result['state'])
    added = sum(not x['duplicate'] for x in results)
    verified = sum(x.get('ok', False) for x in results)
    return {'ok': True, 'added': added, 'duplicate': len(results)-added,
            'verified': verified, 'unavailable': added-verified, 'items': results,
            'total': pool_store.stats()['total'], 'source': 'local'}


class BatchBody(BaseModel):
    ids: list[str] = Field(default_factory=list, max_length=100)
    action: Literal['enable','disable','delete','check','reset','credits'] = 'enable'
    all: bool = False


@router.post('/batch')
async def batch_accounts(body: BatchBody, request: Request):
    actor = require_admin(request)
    from app import account_management as management
    from app.account_security import verify_account, audit
    ids = list(dict.fromkeys(body.ids))
    if body.all and not ids:
        ids = [a['id'] for a in pool_store.list_raw()]
    if len(ids) > 100:
        raise HTTPException(400, '每次最多操作 100 个账号')
    results = []
    for aid in ids:
        try:
            if body.action in ('enable','disable'):
                await asyncio.to_thread(management.patch, aid, {'enabled': body.action == 'enable'})
                result = {'ok': True}
            elif body.action == 'delete':
                await asyncio.to_thread(management.delete, aid)
                result = {'ok': True}
            elif body.action == 'credits':
                result = await account_quota(aid, request)
            else:
                result = await asyncio.to_thread(verify_account, aid)
            results.append({'id': aid, **result})
            audit(actor, 'account.'+body.action, aid, ok=bool(result.get('ok')))
        except Exception:
            results.append({'id': aid, 'ok': False, 'error': '操作未完成，账号可能正在使用或不存在'})
    valid = sum(bool(r.get('ok')) for r in results)
    return {'ok': valid == len(results), 'affected': valid, 'valid': valid, 'invalid': len(results)-valid, 'failed': len(results)-valid, 'items': results}


@router.get('/{aid}')
def get_account(aid: str, request: Request):
    require_admin(request)
    from app.account_management import public
    item = public(aid)
    if not item:
        raise HTTPException(404, '账号不存在')
    return {'ok': True, 'item': _enrich_fp(item)}


class PatchBody(BaseModel):
    label: str | None = Field(default=None, max_length=120)
    name: str | None = Field(default=None, max_length=120)
    email: str | None = Field(default=None, max_length=254)
    note: str | None = Field(default=None, max_length=2000)
    enabled: bool | None = None
    password: str | None = Field(default=None, max_length=1000)
    cookie: str | None = Field(default=None, max_length=65536)
    cookie_header: str | None = Field(default=None, max_length=65536)


@router.patch('/{aid}')
async def patch_account(aid: str, body: PatchBody, request: Request):
    actor = require_admin(request)
    from app import account_management as management
    from app.account_security import verify_account, audit
    fields = body.model_dump(exclude_unset=True, exclude_none=True)
    cookie = fields.pop('cookie', None) or fields.pop('cookie_header', None)
    if cookie:
        fields['cookie_header'] = cookie
    try:
        await asyncio.to_thread(management.patch, aid, fields)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    verification = await asyncio.to_thread(verify_account, aid) if cookie else None
    audit(actor, 'account.update', aid, credentials_changed=bool(cookie))
    return {'ok': True, 'item': management.public(aid), 'verification': verification}


@router.delete('/{aid}')
async def delete_one(aid: str, request: Request):
    actor = require_admin(request)
    from app.account_management import delete
    from app.account_security import audit
    await asyncio.to_thread(delete, aid)
    audit(actor, 'account.delete', aid)
    return {'ok': True, 'deleted': aid}


@router.post('/{aid}/quota')
async def account_quota(aid: str, request: Request):
    require_admin(request)
    pub = pool_store.get_public(aid)
    if not pub:
        raise HTTPException(404, '账号不存在')
    from app.muse_engine.service import quota, scheduler
    def run():
        with scheduler.maintenance([aid]):
            return quota(aid)
    try:
        result = await asyncio.to_thread(run)
        pool_store.update(aid, quota=result)
        return {'ok': bool(result.get('found', result)), 'found': bool(result.get('found', result)), 'quota': result, 'cached': False}
    except Exception:
        return {'ok': False, 'found': False, 'quota': pub.get('quota'), 'cached': True,
                'message': '实时额度查询不可用；缓存不代表当前上游授权额度'}


@router.post('/{aid}/check')
async def check_account(aid: str, request: Request):
    actor = require_admin(request)
    if not pool_store.get(aid):
        raise HTTPException(404, '账号不存在')
    from app.account_security import verify_account, audit
    result = await asyncio.to_thread(verify_account, aid)
    audit(actor, 'account.verify', aid, state=result['state'])
    return result


@router.post('/{aid}/recover')
async def recover_account_workspace(aid: str, request: Request):
    actor = require_admin(request)
    if not pool_store.get(aid):
        raise HTTPException(404, '账号不存在')
    from app.account_security import verify_account, audit
    result = await asyncio.to_thread(verify_account, aid, recover_workspace=True)
    audit(actor, 'account.workspace_recover', aid, state=result['state'],
          error_code=result.get('error_code'))
    return result


@router.post('/{aid}/cookies')
async def set_cookies(aid: str, request: Request):
    actor = require_admin(request)
    from app.account_security import validate_cookies, verify_account, audit
    from app.account_management import patch
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(400, '需要 JSON 对象')
    try:
        cookies = validate_cookies(body.get('cookies') or body.get('cookie_header') or body.get('cookie'))
        await asyncio.to_thread(patch, aid, {'cookies': cookies})
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    result = await asyncio.to_thread(verify_account, aid)
    audit(actor, 'account.credentials', aid, state=result['state'])
    return {'ok': True, 'id': aid, 'verification': result}
