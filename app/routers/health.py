"""Liveness is process-only; readiness checks storage and admission dependencies."""
from fastapi import APIRouter
from fastapi.responses import JSONResponse

from app import __version__
from app.config import _base_settings
from app.db import get_db, is_postgres
from app.schema_version import CURRENT

router = APIRouter(tags=['health'])


@router.get('/healthz')
def healthz():
    settings = _base_settings()
    return {'ok': True, 'service': 'muse-proxy', 'version': __version__,
            'database_backend': 'postgresql' if is_postgres() else 'sqlite',
            'engine_backend': settings.effective_engine_backend, 'engine_source': 'environment'}


@router.get('/readyz')
def readyz():
    from app.muse_engine.scheduler import scheduler
    database_ok, redis_ok = False, True
    try:
        with get_db() as conn:
            database_ok = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == str(CURRENT)
    except Exception:
        pass  # Public endpoint never exposes connection URLs, credentials or SQL.
    if _base_settings().redis_url:
        redis_ok = scheduler.coordinator is not None
        if redis_ok:
            try: scheduler.coordinator.check()
            except Exception: redis_ok = False
    accepting = scheduler.snapshot()['accepting']
    ready = database_ok and redis_ok and accepting
    return JSONResponse(status_code=200 if ready else 503,
                        content={'ok': ready, 'database_ok': database_ok,
                                 'coordination_ok': redis_ok, 'accepting': accepting})
