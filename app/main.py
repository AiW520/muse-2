"""muse-proxy FastAPI application entry."""

from __future__ import annotations

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from app import __version__
from app.config import STATIC_DIR, get_settings
from app.db import init_db
from app.routers import accounts, admin_auth, generate, health, overview, r2, records, v1, network, storage
from app.routers import settings as settings_router

settings = get_settings()
from app.security import validate_startup_security
validate_startup_security(settings)
_instance_lock = None

app = FastAPI(
    title="muse-proxy",
    version=__version__,
    docs_url=None,
    redoc_url=None,
)

app.add_middleware(
    SessionMiddleware,
    secret_key=settings.session_secret,
    session_cookie="muse_proxy_session",
    same_site="lax",
    https_only=False,
    max_age=60 * 60 * 24 * 7,
)

app.include_router(health.router)
app.include_router(admin_auth.router)
app.include_router(v1.router)

app.include_router(generate.router, prefix="/api")
app.include_router(records.router, prefix="/api")
app.include_router(settings_router.router, prefix="/api")
app.include_router(network.router, prefix="/api")
app.include_router(accounts.router, prefix="/api")

if settings.legacy_modules_enabled:
    from app.routers import cards, refills, subs
    app.include_router(cards.router, prefix="/api")
    app.include_router(refills.router, prefix="/api")
    app.include_router(subs.router, prefix="/api")

app.include_router(overview.router, prefix="/api")
app.include_router(r2.router, prefix="/api")
app.include_router(storage.router, prefix="/api")

@app.on_event("startup")
async def _startup_keepalive() -> None:
    global _instance_lock
    from app.db import db_path, is_postgres
    from app.instance_lock import InstanceLock
    from app.muse_engine.tasks import recover_interrupted

    if is_postgres():
        from app.postgres import DatabaseInstanceLock
        _instance_lock = DatabaseInstanceLock(settings.database_url).acquire()
    else:
        _instance_lock = InstanceLock(db_path().with_suffix(".runtime.lock")).acquire()
    try:
        init_db()
        if settings.redis_url:
            from app.redis_limits import Coordinator
            from app.muse_engine.scheduler import scheduler
            coordinator = Coordinator(settings.redis_url,settings.redis_namespace,settings.redis_lease_ttl_sec*1000)
            coordinator.check()
            scheduler.coordinator = coordinator
        from app.runtime_settings import set_overrides
        set_overrides({"upstream_base_url": "", "upstream_api_key": ""})
        recover_interrupted()
        from app.muse_engine.scheduler import scheduler
        if is_postgres():
            _instance_lock.start_monitor(scheduler._lost_lease)
        app.state.runtime_guard = _instance_lock
        from app import jobs_keepalive
        jobs_keepalive.ensure_scheduler()
        from app.object_storage import start_cleanup
        start_cleanup()
        if settings.legacy_modules_enabled:
            from app.signup import scheduler as signup_scheduler
            signup_scheduler.ensure_scheduler()
    except Exception:
        _instance_lock.release()
        from app.postgres import close_pools
        close_pools()
        raise


@app.on_event("shutdown")
async def _shutdown_generation() -> None:
    import asyncio
    from app.muse_engine.scheduler import scheduler
    from app.object_storage import stop_cleanup
    cleanup_stopped = await asyncio.to_thread(stop_cleanup)
    scheduler.close()
    await asyncio.to_thread(scheduler.wait_idle, settings.shutdown_wait_sec)
    # Keep the OS lock if an upstream operation is still running. The operating
    # system releases it on process exit, preventing overlapping generations.
    state = scheduler.snapshot()
    if cleanup_stopped and _instance_lock is not None and state['running'] == 0 and state['busy_accounts'] == 0:
        from app.muse_engine.protocol_pool import close_all_workers
        await asyncio.to_thread(close_all_workers)
        _instance_lock.release()
        from app.postgres import close_pools
        close_pools()



from app.muse_engine.scheduler import SchedulingError

@app.exception_handler(SchedulingError)
async def busy_account_handler(request: Request, exc: SchedulingError):
    return JSONResponse(status_code=getattr(exc, 'status_code', 409), content={'error': {'code': exc.code, 'message': str(exc)}})

@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    detail = exc.detail
    # /v1 already uses OpenAI-shaped detail dicts from auth_api/proxy.
    if isinstance(detail, dict) and "error" in detail:
        return JSONResponse(status_code=exc.status_code, content=detail, headers=exc.headers)
    if request.url.path.startswith("/v1/"):
        message = detail if isinstance(detail, str) else str(detail)
        status = exc.status_code
        err_type = (
            "rate_limit_error"
            if status == 429
            else "not_found_error"
            if status == 404
            else "server_error"
            if status >= 500
            else "invalid_request_error"
        )
        return JSONResponse(
            status_code=status,
            content={
                "error": {
                    "message": message,
                    "type": err_type,
                    "param": None,
                    "code": status,
                }
            },
        )
    if isinstance(detail, dict):
        body = detail
    else:
        body = {"error": detail if detail else "error"}
    return JSONResponse(status_code=exc.status_code, content=body)


@app.get("/")
def index_page(request: Request):
    if not request.session.get("admin_user"):
        return RedirectResponse(url="/login.html", status_code=302)
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/login.html")
def login_page():
    return FileResponse(STATIC_DIR / "login.html")


app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=False), name="static")


def run() -> None:
    import uvicorn

    uvicorn.run(
        "app.main:app",
        host=settings.host,
        port=settings.port,
        reload=False,
    )


if __name__ == "__main__":
    run()
