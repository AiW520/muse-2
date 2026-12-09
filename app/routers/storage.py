"""Administrator-only OSS settings; blocking SDK calls use FastAPI's thread pool."""
from fastapi import APIRouter, Request, HTTPException
from pydantic import BaseModel, Field

from app.auth_admin import require_admin
from app.account_security import audit
from app import object_storage as store

router = APIRouter(prefix='/storage', tags=['storage'])


class ConfigBody(BaseModel):
    source_id: str | None = None
    endpoint: str = Field(max_length=256)
    bucket: str = Field(max_length=63)
    prefix: str = Field(default='muse-generated', max_length=120)
    public_base: str = Field(default='', max_length=512)
    access_key: str = Field(default='', max_length=256)
    secret_key: str = Field(default='', max_length=512)


def invoke(fn, *args):
    try:
        return fn(*args)
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from None
    except store.StorageError as exc:
        raise HTTPException(exc.status_code, detail={'error': exc.code, 'message': str(exc)}) from None


@router.get('')
def status(request: Request):
    require_admin(request)
    return invoke(store.status)


@router.post('/configs')
def create(body: ConfigBody, request: Request):
    actor = require_admin(request)
    result = invoke(store.save_config, body.model_dump())
    audit(actor, 'storage.config.create', result['id'])
    return result


@router.post('/configs/{cid}/check')
def check(cid: str, request: Request):
    require_admin(request)
    return invoke(store.check_config, cid)


@router.post('/configs/{cid}/activate')
def activate(cid: str, request: Request):
    actor = require_admin(request)
    result = invoke(store.activate, cid)
    audit(actor, 'storage.activate', cid)
    return result


@router.post('/disable')
def disable(request: Request):
    actor = require_admin(request)
    result = invoke(store.disable)
    audit(actor, 'storage.disable')
    return result


@router.post('/cleanup')
def cleanup(request: Request):
    actor = require_admin(request)
    result = invoke(store.cleanup_once)
    audit(actor, 'storage.cleanup', **result)
    return result
