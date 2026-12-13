"""Public OpenAI-compatible /v1 routes (models, chat, images, videos, media)."""

from __future__ import annotations

import asyncio
import base64
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse

from app.auth_admin import get_session_user
from app.auth_api import (
    KeyAccountingRoute,
    extract_bearer,
    openai_http_error,
    require_bearer_key,
    require_generation_key,
    reserve_generation,
    source_for_request,
    validate_bearer_key_detailed,
)
from app.call_log import write_call_log
from app.config import get_settings
from app.media_rewrite import is_safe_media_name
from app.muse_engine.scheduler import SchedulingError
from app.request_context import principal

router = APIRouter(prefix="/v1", tags=["v1"], route_class=KeyAccountingRoute)



def _map_engine_error(exc: Exception):
    if isinstance(exc, HTTPException):
        raise exc
    from app.muse_engine.engine import (
        MuseAuthError,
        MuseGenerationError,
        MuseProxyError,
    )
    from app.muse_engine.prompts import PromptError
    from app.muse_engine.service import EMPTY_POOL_MSG
    from app.upstream_errors import UpstreamHTTPError
    if isinstance(exc, UpstreamHTTPError):
        status = exc.status_code if exc.status_code in (403, 429) else 502
        error = openai_http_error(status, str(exc), code='upstream_rate_limit' if status == 429 else 'upstream_error')
        if exc.retry_after is not None:
            error.headers = {'Retry-After': str(exc.retry_after)}
        raise error from exc
    from app.object_storage import StorageError
    if isinstance(exc, StorageError):
        raise openai_http_error(exc.status_code, str(exc), code=exc.code) from exc
    msg = str(exc)
    if isinstance(exc, SchedulingError):
        raise openai_http_error(getattr(exc,'status_code',429), msg, code=exc.code) from exc
    if isinstance(exc, PromptError):
        raise openai_http_error(400, msg, code="invalid_request") from exc
    if isinstance(exc, MuseAuthError):
        raise openai_http_error(401, msg, code="muse_auth_error") from exc
    if isinstance(exc, MuseGenerationError) and EMPTY_POOL_MSG[:8] in msg:
        raise openai_http_error(502, msg, code="empty_pool") from exc
    if isinstance(exc, MuseGenerationError) and "Idempotency-Key reused" in msg:
        raise openai_http_error(409, msg, code="idempotency_conflict") from exc
    if isinstance(exc, MuseGenerationError) and "queue is full" in msg.lower():
        raise openai_http_error(429, msg, code="queue_full") from exc
    if isinstance(exc, (MuseGenerationError, MuseProxyError)):
        raise openai_http_error(502, msg, code="muse_engine_error") from exc
    raise openai_http_error(502, msg, code="muse_engine_error") from exc


def _failure_status(exc: Exception) -> int:
    try:
        _map_engine_error(exc)
    except HTTPException as error:
        return error.status_code
    return 502


def _task_log(request: Request, key: str, kind: str, started: float, prompt: str):
    fields = {
        "method": "POST", "path": request.url.path,
        "api_type": "chat" if kind == "stream" else kind, "stream": kind == "stream",
        "model": request.state.generation_model, "source": source_for_request(request),
        "key": key, "key_id": request.state.key_id, "status": None,
        "prompt_preview": prompt[:160],
    }

    def write(connection, task_id):
        if request.state.success_accounting:
            from app.usage import reserve
            reserve(connection, request.state.key_row, request.state.generation_model, task_id, kind)
        write_call_log(connection=connection, upstream_task_id=task_id,
                       latency_ms=int((time.time() - started) * 1000), **fields)

    return write


def _collect_image_refs(body: dict[str, Any]) -> list[str]:
    from app.muse_engine.prompts import reference_list

    extra = {
        "videos": body.get("videos"),
        "audios": body.get("audios"),
        "files": body.get("files"),
    }
    return reference_list(
        body.get("images"),
        [body.get("reference_image"), body.get("image")],
        "images",
        extra,
    )


def _collect_video_refs(body: dict[str, Any]) -> list[str]:
    from app.muse_engine.prompts import reference_list

    extra = {
        "videos": body.get("videos"),
        "audios": body.get("audios"),
        "files": body.get("files"),
    }
    return reference_list(
        body.get("images"),
        [body.get("reference_image"), body.get("image_url"), body.get("image")],
        "images",
        extra,
    )


@router.get("/models")
async def list_models(
    request: Request,
    key: str = Depends(require_bearer_key),
):
    from app.muse_engine.service import local_models

    out = local_models()
    row = getattr(request.state, "key_row", None)
    if row:
        from app.api_keys import row_to_public
        allowed = row_to_public(row)["models_allow"]
        if allowed is not None:
            out["data"] = [m for m in out["data"] if m["id"] in allowed]
    return out


@router.post("/chat/completions")
async def chat_completions(
    request: Request,
    key: str = Depends(require_generation_key),
):
    from app.muse_engine.engine import (
        MuseAuthError,
        MuseGenerationError,
        MuseProxyError,
    )
    from app.muse_engine.service import chat_completions as local_chat

    body = await request.json()
    t0 = time.time()
    prompt = None
    if isinstance(body, dict):
        msgs = body.get("messages") if isinstance(body.get("messages"), list) else []
        if msgs and isinstance(msgs[-1], dict) and isinstance(msgs[-1].get("content"), str):
            prompt = msgs[-1]["content"].strip()[:160]
        elif isinstance(body.get("prompt"), str):
            prompt = body["prompt"].strip()[:160]
    if request.state.success_accounting:
        try:
            return await local_chat(body, on_stream_create=_task_log(request, key, "stream", t0, prompt or ""))
        except Exception as exc:
            _map_engine_error(exc)
    try:
        resp = await local_chat(body if isinstance(body, dict) else {})
        await asyncio.to_thread(write_call_log,
            path="/v1/chat/completions",
            method="POST",
            api_type="chat",
            model=(body or {}).get("model") if isinstance(body, dict) else None,
            stream=bool((body or {}).get("stream")) if isinstance(body, dict) else False,
            status=200,
            latency_ms=int((time.time() - t0) * 1000),
            source=source_for_request(request),
            key=key,
            key_id=getattr(request.state, "key_id", None),
            prompt_preview=prompt,
        )
        return resp
    except (MuseGenerationError, MuseAuthError, MuseProxyError, Exception) as exc:
        await asyncio.to_thread(write_call_log,
            path="/v1/chat/completions",
            method="POST",
            api_type="chat",
            model=(body or {}).get("model") if isinstance(body, dict) else None,
            stream=bool((body or {}).get("stream")) if isinstance(body, dict) else False,
            status=_failure_status(exc),
            latency_ms=int((time.time() - t0) * 1000),
            source=source_for_request(request),
            key=key,
            key_id=getattr(request.state, "key_id", None),
            error=str(exc),
            prompt_preview=prompt,
        )
        _map_engine_error(exc)


@router.post("/images/generations")
async def images_generations(
    request: Request,
    key: str = Depends(require_generation_key),
):
    from app.muse_engine.prompts import PromptError, build_image_prompt, reference_kinds
    from app.muse_engine.service import (
        image_response,
        prepare_reference_images,
        queue_image_task,
        run_generation_async,
    )

    body = await request.json()
    if not isinstance(body, dict):
        raise openai_http_error(400, "invalid json body", code="invalid_request")
    prompt = str(body.get("prompt") or "").strip()
    if not prompt:
        raise openai_http_error(400, "prompt required", code="invalid_request")
    t0 = time.time()
    try:
        refs_raw = _collect_image_refs(body)
        refs = await asyncio.to_thread(prepare_reference_images, refs_raw)
        kinds = reference_kinds(refs)
        api_prompt = build_image_prompt(
            prompt,
            size=body.get("size"),
            aspect_ratio=body.get("aspect_ratio"),
            extra=body.get("extra"),
            kinds=kinds,
            ref_count=len(refs),
        )
        timeout = body.get("timeout")
        async_mode = bool(body.get("async") or body.get("async_"))
        if async_mode:
            return await asyncio.to_thread(
                queue_image_task,
                prompt=prompt,
                api_prompt=api_prompt,
                reference_images=refs,
                size=body.get("size"),
                response_format=body.get("response_format") or "url",
                timeout=int(timeout) if timeout else None,
                on_create=_task_log(request, key, "image", t0, prompt),
                owner_id=principal(request),
            )
        res, _acc = await run_generation_async(
            api_prompt,
            "image",
            int(timeout) if timeout else None,
            reference_images=refs,
        )
        acc_label = ""
        try:
            from app.pool import store as pool_store

            _row = pool_store.get(str(_acc)) or {}
            acc_label = _row.get("label") or ""
        except Exception:
            acc_label = ""
        out = await asyncio.to_thread(image_response,
            prompt,
            res,
            size=body.get("size"),
            response_format=body.get("response_format") or "url",
        )
        media = [out["data"][0].get("url")] if out.get("data") else []
        await asyncio.to_thread(write_call_log,
            path="/v1/images/generations",
            method="POST",
            api_type="image",
            model=body.get("model"),
            status=200,
            latency_ms=int((time.time() - t0) * 1000),
            source=source_for_request(request),
            key=key,
            key_id=getattr(request.state, "key_id", None),
            prompt_preview=prompt[:160],
            media_urls=media,
            account=acc_label,
            account_id=str(_acc) if _acc else None,
            log=res.get("_engine_log"),
            attempts=res.get("_engine_attempts"),
        )
        return out
    except PromptError as exc:
        raise openai_http_error(400, str(exc), code="invalid_request") from exc
    except Exception as exc:  # noqa: BLE001
        await asyncio.to_thread(write_call_log,
            path="/v1/images/generations",
            method="POST",
            api_type="image",
            model=body.get("model"),
            status=_failure_status(exc),
            latency_ms=int((time.time() - t0) * 1000),
            source=source_for_request(request),
            key=key,
            key_id=getattr(request.state, "key_id", None),
            error=str(exc),
            prompt_preview=prompt[:160],
        )
        _map_engine_error(exc)


@router.post("/images/edits")
async def images_edits(
    request: Request,
    key: str = Depends(require_generation_key),
):
    from app.muse_engine.engine import (
        MAX_REFERENCE_IMAGE_BYTES,
        MAX_REFERENCE_IMAGES,
        MAX_REFERENCE_TOTAL_BYTES,
    )
    from app.muse_engine.prompts import PromptError, build_image_prompt, reference_kinds
    from app.muse_engine.service import (
        image_response,
        prepare_reference_images,
        queue_image_task,
        run_generation_async,
    )

    t0 = time.time()
    content_type = (request.headers.get("content-type") or "").lower()
    prompt = ""
    model = "muse-image"
    size = None
    aspect_ratio = None
    response_format = "url"
    timeout = None
    extra = None
    async_mode = False
    refs_raw: list[str] = []

    try:
        if "multipart/form-data" in content_type:
            form = await request.form(max_files=MAX_REFERENCE_IMAGES, max_fields=40)

            def field(name: str) -> str | None:
                value = form.get(name)
                if value is not None and not isinstance(value, str):
                    raise openai_http_error(400, f"{name} 必须为文本", code="invalid_request")
                return value

            async_mode = (field("async") or "").lower() in ("1", "true", "yes")
            prompt = field("prompt") or ""
            model = field("model") or "muse-image"
            size = field("size")
            aspect_ratio = field("aspect_ratio")
            response_format = field("response_format") or "url"
            extra = field("extra")
            raw_timeout = field("timeout")
            if raw_timeout:
                try:
                    timeout = int(raw_timeout)
                except ValueError as exc:
                    raise openai_http_error(400, "timeout 必须为整数", code="invalid_request") from exc
            upload_bytes = 0
            # Bound reads even when a multipart part does not declare a length.
            for key_name in ("image", "images", "mask"):
                vals = form.getlist(key_name) if hasattr(form, "getlist") else [form.get(key_name)]
                for v in vals:
                    if v is None:
                        continue
                    if not isinstance(v, str):
                        limit = min(MAX_REFERENCE_IMAGE_BYTES, MAX_REFERENCE_TOTAL_BYTES - upload_bytes)
                        if v.size is not None and v.size > limit:
                            raise openai_http_error(413, "参考素材超过大小限制", code="payload_too_large")
                        data = await v.read(limit + 1)
                        if len(data) > limit:
                            raise openai_http_error(413, "参考素材超过大小限制", code="payload_too_large")
                        upload_bytes += len(data)
                        mime = getattr(v, "content_type", None) or "application/octet-stream"
                        refs_raw.append(
                            f"data:{mime};base64,{base64.b64encode(data).decode()}"
                        )
                    elif v.strip():
                        refs_raw.append(v.strip())
        else:
            body = await request.json()
            if not isinstance(body, dict):
                raise openai_http_error(400, "invalid json body", code="invalid_request")
            prompt = str(body.get("prompt") or "")
            model = body.get("model") or "muse-image"
            size = body.get("size")
            aspect_ratio = body.get("aspect_ratio")
            response_format = body.get("response_format") or "url"
            timeout = body.get("timeout")
            extra = body.get("extra")
            async_mode = bool(body.get("async") or body.get("async_"))
            refs_raw = _collect_image_refs(body)

        prompt = prompt.strip()
        if not prompt:
            raise openai_http_error(400, "prompt required", code="invalid_request")
        if not refs_raw:
            raise openai_http_error(400, "images/edits 需要参考图", code="invalid_request")

        refs = await asyncio.to_thread(prepare_reference_images, refs_raw)
        kinds = reference_kinds(refs)
        api_prompt = build_image_prompt(
            prompt,
            size=size,
            aspect_ratio=aspect_ratio,
            extra=extra,
            kinds=kinds,
            ref_count=len(refs),
        )
        if async_mode:
            return await asyncio.to_thread(
                queue_image_task,
                prompt=prompt,
                api_prompt=api_prompt,
                reference_images=refs,
                size=size,
                response_format=response_format,
                timeout=int(timeout) if timeout else None,
                on_create=_task_log(request, key, "image", t0, prompt),
                owner_id=principal(request),
            )
        res, _acc = await run_generation_async(
            api_prompt,
            "image",
            int(timeout) if timeout else None,
            reference_images=refs,
        )
        acc_label = ""
        try:
            from app.pool import store as pool_store

            _row = pool_store.get(str(_acc)) or {}
            acc_label = _row.get("label") or ""
        except Exception:
            acc_label = ""
        out = await asyncio.to_thread(image_response, prompt, res, size=size, response_format=response_format)
        await asyncio.to_thread(write_call_log,
            path="/v1/images/edits",
            method="POST",
            api_type="image",
            model=model,
            status=200,
            latency_ms=int((time.time() - t0) * 1000),
            source=source_for_request(request),
            key=key,
            key_id=getattr(request.state, "key_id", None),
            prompt_preview=prompt[:160],
            media_urls=[out["data"][0].get("url")] if out.get("data") else [],
            account=acc_label,
            account_id=str(_acc) if _acc else None,
            log=res.get("_engine_log"),
            attempts=res.get("_engine_attempts"),
        )
        return out
    except PromptError as exc:
        raise openai_http_error(400, str(exc), code="invalid_request") from exc
    except Exception as exc:  # noqa: BLE001
        await asyncio.to_thread(write_call_log,
            path="/v1/images/edits",
            method="POST",
            api_type="image",
            model=model,
            status=_failure_status(exc),
            latency_ms=int((time.time() - t0) * 1000),
            source=source_for_request(request),
            key=key,
            key_id=getattr(request.state, "key_id", None),
            error=str(exc),
            prompt_preview=(prompt or "")[:160],
        )
        _map_engine_error(exc)


@router.post("/images/tasks")
async def images_tasks_create(
    request: Request,
    key: str = Depends(require_generation_key),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    from app.muse_engine.prompts import PromptError, build_image_prompt, reference_kinds
    from app.muse_engine.service import prepare_reference_images, queue_image_task

    body = await request.json()
    if not isinstance(body, dict):
        raise openai_http_error(400, "invalid json body", code="invalid_request")
    prompt = str(body.get("prompt") or "").strip()
    if not prompt:
        raise openai_http_error(400, "prompt required", code="invalid_request")
    t0 = time.time()
    try:
        refs_raw = _collect_image_refs(body)
        refs = await asyncio.to_thread(prepare_reference_images, refs_raw)
        kinds = reference_kinds(refs)
        api_prompt = build_image_prompt(
            prompt,
            size=body.get("size"),
            aspect_ratio=body.get("aspect_ratio"),
            extra=body.get("extra"),
            kinds=kinds,
            ref_count=len(refs),
        )
        return await asyncio.to_thread(
            queue_image_task,
            prompt=prompt,
            api_prompt=api_prompt,
            reference_images=refs,
            size=body.get("size"),
            response_format=body.get("response_format") or "url",
            timeout=int(body["timeout"]) if body.get("timeout") else None,
            idempotency_key=idempotency_key,
            idempotency_scope=str(request.state.key_id) if request.state.key_id else key,
            on_admit=lambda: reserve_generation(request),
            on_create=_task_log(request, key, "image", t0, prompt),
            owner_id=principal(request),
        )
    except PromptError as exc:
        raise openai_http_error(400, str(exc), code="invalid_request") from exc
    except Exception as exc:  # noqa: BLE001
        await asyncio.to_thread(write_call_log,
            path="/v1/images/tasks",
            method="POST",
            api_type="image",
            model=body.get("model"),
            status=_failure_status(exc),
            latency_ms=int((time.time() - t0) * 1000),
            source=source_for_request(request),
            key=key,
            key_id=getattr(request.state, "key_id", None),
            error=str(exc),
            prompt_preview=prompt[:160],
        )
        _map_engine_error(exc)


@router.get("/images/tasks/{task_id}")
async def images_tasks_get(
    task_id: str,
    request: Request,
    key: str = Depends(require_bearer_key),
):
    from app.muse_engine.service import get_image_task_view

    try:
        out = await asyncio.to_thread(
            get_image_task_view, task_id, owner_id=principal(request),
            admin=request.state.key_kind == "console",
        )
    except Exception as exc:
        _map_engine_error(exc)
    if not out:
        raise openai_http_error(404, "image task 不存在", code="not_found")
    return out


@router.post("/videos")
@router.post("/videos/generations")
async def videos_create(
    request: Request,
    key: str = Depends(require_generation_key),
):
    from app.muse_engine.prompts import PromptError, build_video_prompt, reference_kinds
    from app.muse_engine.service import prepare_reference_images, queue_video_task

    body = await request.json()
    if not isinstance(body, dict):
        raise openai_http_error(400, "invalid json body", code="invalid_request")
    prompt = str(body.get("prompt") or "").strip()
    if not prompt:
        raise openai_http_error(400, "prompt required", code="invalid_request")
    t0 = time.time()
    try:
        refs_raw = _collect_video_refs(body)
        refs = await asyncio.to_thread(prepare_reference_images, refs_raw)
        kinds = reference_kinds(refs)
        api_prompt = build_video_prompt(
            prompt,
            duration=body.get("duration"),
            size=body.get("size"),
            aspect_ratio=body.get("aspect_ratio"),
            resolution=body.get("resolution"),
            extra=body.get("extra"),
            kinds=kinds,
            ref_count=len(refs),
        )
        return await asyncio.to_thread(
            queue_video_task,
            prompt=prompt,
            api_prompt=api_prompt,
            reference_images=refs,
            timeout=int(body["timeout"]) if body.get("timeout") else None,
            on_create=_task_log(request, key, "video", t0, prompt),
            owner_id=principal(request),
        )
    except PromptError as exc:
        raise openai_http_error(400, str(exc), code="invalid_request") from exc
    except Exception as exc:  # noqa: BLE001
        await asyncio.to_thread(write_call_log,
            path=request.url.path,
            method="POST",
            api_type="video",
            model=body.get("model"),
            status=_failure_status(exc),
            latency_ms=int((time.time() - t0) * 1000),
            source=source_for_request(request),
            key=key,
            key_id=getattr(request.state, "key_id", None),
            error=str(exc),
            prompt_preview=prompt[:160],
        )
        _map_engine_error(exc)


@router.get("/videos/{video_id}")
@router.get("/videos/generations/{video_id}")
async def videos_get(
    video_id: str,
    request: Request,
    key: str = Depends(require_bearer_key),
):
    from app.muse_engine.service import get_video_task_view

    try:
        out = await asyncio.to_thread(
            get_video_task_view, video_id, owner_id=principal(request),
            admin=request.state.key_kind == "console",
        )
    except Exception as exc:
        _map_engine_error(exc)
    if not out:
        raise openai_http_error(404, "task 不存在", code="not_found")
    return out


@router.get("/media/{name}")
async def get_media(
    name: str,
    request: Request,
    authorization: str | None = Header(default=None),
):
    settings = get_settings()
    if not is_safe_media_name(name):
        raise openai_http_error(400, "非法文件名", code="invalid_media_name")

    if settings.media_auth_required:
        from app.media_access import owner

        owner_id = await asyncio.to_thread(owner, name)
        admin_session = bool(get_session_user(request)) and (bool(owner_id) or settings.console_generate_enabled)
        if extract_bearer(authorization):
            token, kind, row = await asyncio.to_thread(validate_bearer_key_detailed, authorization)
            request.state.key_kind = kind
            request.state.key_id = int(row["id"]) if row else None
            request.state.api_key = token
            if owner_id and not (kind == "console" or principal(request) == owner_id):
                raise openai_http_error(404, "media not found", code="not_found")
        elif not admin_session:
            raise openai_http_error(401, "Missing Authorization: Bearer <key>", code="missing_api_key")

    from app.muse_engine.service import media_path
    from app.object_storage import delivery
    try:
        stored = await asyncio.to_thread(delivery, name)
    except Exception as exc:
        _map_engine_error(exc)
    if stored:
        return RedirectResponse(stored["url"], status_code=307, headers={"Cache-Control": "no-store"})
    path = Path(media_path(name))
    if path.is_file():
        suffix = path.suffix.lower()
        media_types = {
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".webp": "image/webp",
            ".gif": "image/gif",
            ".mp4": "video/mp4",
            ".webm": "video/webm",
        }
        return FileResponse(path, media_type=media_types.get(suffix))
    raise openai_http_error(404, "media not found", code="not_found")
