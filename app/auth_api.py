"""Outbound Bearer auth for /v1 (env keys + DB api_keys + ephemeral console)."""

from __future__ import annotations

from typing import Any
import asyncio

from fastapi import Depends, Header, HTTPException, Request
from fastapi.routing import APIRoute

from app import api_keys, console_tokens
from app.config import get_settings


def extract_bearer(authorization: str | None) -> str | None:
    if not authorization:
        return None
    parts = authorization.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


def openai_http_error(
    status: int,
    message: str,
    *,
    code: str | int | None = None,
    err_type: str | None = None,
) -> HTTPException:
    if err_type is None:
        if status == 401:
            err_type = "invalid_request_error"
        elif status == 403:
            err_type = "invalid_request_error"
        elif status == 429:
            err_type = "rate_limit_error"
        elif status == 404:
            err_type = "not_found_error"
        elif status >= 500:
            err_type = "server_error"
        else:
            err_type = "invalid_request_error"
    return HTTPException(
        status_code=status,
        detail={
            "error": {
                "message": message,
                "type": err_type,
                "param": None,
                "code": code if code is not None else status,
            }
        },
    )


def _accept_bearer(authorization: str | None) -> tuple[str, str, dict[str, Any] | None]:
    """Return (token, kind, db_row_or_none). kind: console|env|user."""
    settings = get_settings()
    token = extract_bearer(authorization)
    if not token:
        raise openai_http_error(
            401,
            "Missing Authorization: Bearer <key>",
            code="missing_api_key",
        )

    console = console_tokens.validate(token)
    if console:
        if not settings.console_generate_enabled:
            raise openai_http_error(
                403,
                "Console playground disabled",
                code="console_disabled",
            )
        return token, "console", None

    if token in settings.outbound_keys():
        return token, "env", None

    row = api_keys.lookup_by_token(token)
    if row:
        api_keys.assert_key_usable(row, check_quota=False)
        return token, "user", row

    env_keys = settings.outbound_keys()
    # helpful misconfig only when nothing configured at all
    with_db = False
    try:
        from app.db import get_db

        with get_db() as conn:
            with_db = (
                conn.execute(
                    "SELECT 1 FROM api_keys WHERE kind='user' AND enabled=1 LIMIT 1"
                ).fetchone()
                is not None
            )
    except Exception:
        with_db = False

    if not env_keys and not with_db:
        raise openai_http_error(
            503,
            "proxy has no outbound API keys configured "
            "(set MUSE_PROXY_KEY / PROXY_API_KEYS or create a key in settings)",
            code="proxy_misconfigured",
        )
    raise openai_http_error(401, "Invalid API key", code="invalid_api_key")


def _apply_auth_state(
    request: Request, token: str, kind: str, row: dict[str, Any] | None
) -> str:
    request.state.api_key = token
    request.state.key_kind = kind
    request.state.key_id = int(row["id"]) if row else None
    request.state.key_row = row
    # Charge only DB user keys (not console / env)
    request.state.charge_key = bool(row) and kind == "user"
    return token


def require_bearer_key(
    request: Request,
    authorization: str | None = Header(default=None),
) -> str:
    token, kind, row = _accept_bearer(authorization)
    return _apply_auth_state(request, token, kind, row)


def validate_bearer_key(authorization: str | None) -> str:
    token, _kind, _row = _accept_bearer(authorization)
    return token


def validate_bearer_key_detailed(
    authorization: str | None,
) -> tuple[str, str, dict[str, Any] | None]:
    return _accept_bearer(authorization)


def optional_bearer_from_request(request: Request) -> str | None:
    return extract_bearer(request.headers.get("authorization"))


def source_for_request(request: Request) -> str:
    kind = getattr(request.state, "key_kind", None)
    if kind == "console":
        return "admin_console"
    return "external"


def maybe_check_model(request: Request, model: str | None) -> None:
    row = getattr(request.state, "key_row", None)
    if row and model:
        api_keys.check_model_allowed(row, model)


def reserve_generation(request: Request) -> None:
    if request.state.charge_key and not request.state.success_accounting:
        day = api_keys.reserve_call(request.state.key_id, request.state.api_key, request.state.generation_model)
        request.state.key_reservation = (request.state.key_id, day)


async def _prepare_generation_key(request: Request, key: str = Depends(require_bearer_key)) -> str:
    path = request.url.path
    if path.endswith('/chat/completions'):
        default, allowed = 'muse-spark', {'muse-spark', 'gpt-4o-mini'}
    elif '/images/' in path:
        default, allowed = 'muse-image', {'muse-image'}
    else:
        default, allowed = 'muse-video', {'muse-video'}
    multipart = path.endswith('/images/edits') and 'multipart/form-data' in request.headers.get('content-type', '').lower()
    try:
        if multipart:
            from app.muse_engine.engine import MAX_REFERENCE_IMAGES
            body = await request.form(max_files=MAX_REFERENCE_IMAGES, max_fields=40)
        else:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError('JSON object required')
    except (ValueError, UnicodeDecodeError) as exc:
        raise openai_http_error(400, 'Invalid JSON body', code='invalid_request') from exc
    model = body.get('model') or default
    if not isinstance(model, str) or model not in allowed:
        raise openai_http_error(400, 'Model not supported by this endpoint', code='invalid_model')
    maybe_check_model(request, model)
    request.state.generation_model = model
    if path.endswith('/chat/completions'):
        deferred = bool(body.get("stream"))
    elif path.endswith('/images/tasks') or '/videos' in path:
        deferred = True
    elif multipart:
        deferred = str(body.get("async") or "").lower() in ("1", "true", "yes")
    else:
        deferred = bool(body.get("async") or body.get("async_"))
    request.state.deferred_generation = deferred
    from app.request_context import current, Identity, principal
    current.set(Identity(principal(request), 'chat' if model in ('muse-spark','gpt-4o-mini') else 'image' if model=='muse-image' else 'video'))
    return key


def require_generation_key(request: Request, key: str = Depends(_prepare_generation_key)) -> str:
    # FastAPI runs synchronous dependencies in its bounded thread pool. A Key
    # row lock / SQLite writer must not stall every request on the event loop.
    # Identity stays in the async preparation dependency's request context.
    # Idempotent image tasks reserve only after the existing-task lookup.
    from app import config

    request.state.success_accounting = (
        request.state.charge_key and request.state.deferred_generation and config._base_settings().success_accounting_enabled
    )
    if not request.url.path.endswith('/images/tasks'):
        reserve_generation(request)
    return key


class KeyAccountingRoute(APIRoute):
    """Refund only legacy precharges. Durable reservations own their terminal transition."""
    def get_route_handler(self):
        original = super().get_route_handler()

        async def handler(request: Request):
            from app.request_context import current
            context_token = current.set(None)
            try:
                try:
                    response = await original(request)
                except Exception as exc:
                    status = getattr(exc, 'status_code', 500)
                    await asyncio.to_thread(self._refund, request, status)
                    raise
                if response.status_code >= 400:
                    await asyncio.to_thread(self._refund, request, response.status_code)
                return response
            finally:
                current.reset(context_token)

        return handler

    @staticmethod
    def _refund(request: Request, status: int) -> None:
        reservation = getattr(request.state, 'key_reservation', None)
        if reservation and status >= 400:
            if status < 500 or not get_settings().charge_on_upstream_error:
                api_keys.refund_call(*reservation)
                request.state.key_reservation = None
