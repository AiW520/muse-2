"""Process-wide MuseEngine singleton + OpenAI chat adapter."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import threading
import time
import uuid
from collections.abc import AsyncIterator, Generator
from typing import Any
from concurrent.futures import CancelledError, TimeoutError as FutureTimeout
from fastapi.responses import JSONResponse
from functools import partial

from app.muse_engine.scheduler import NoAvailableAccounts, SchedulingError, scheduler

from app.muse_engine.config import EngineConfig, load_engine_config
from app.muse_engine.engine import (
    MuseAuthError,
    MuseEngine,
    MuseGenerationError,
    MuseProxyError,
)
from app.pool import store as pool_store
from app import usage

logger = logging.getLogger("muse-proxy.muse_engine")


def _account_slot(account_id: str | None) -> str:
    """Anonymous stable slot label (A/B/C…) — never the raw account id."""
    if not account_id:
        return "?"
    try:
        rows = pool_store.list_raw()
        ids = sorted(str(r.get("id") or "") for r in rows if r.get("id"))
        if account_id in ids:
            return chr(ord("A") + (ids.index(account_id) % 26))
    except Exception:
        pass
    return chr(ord("A") + (abs(hash(account_id)) % 26))


def _new_request_timing() -> dict[str, Any]:
    return {
        "request_id": uuid.uuid4().hex[:12],
        "account_slot": None,
        "reuse": False,
        "lock_wait_ms": None,
        "pick_ms": None,
        "renew_ms": None,
        "renew_skipped": False,
        "bootstrap_ms": None,
        "first_delta_ms": None,
        "done_ms": None,
        "total_ms": None,
        "unattributed_ms": None,
    }


def _finalize_timing(timing: dict[str, Any], t0: float) -> dict[str, Any]:
    timing["total_ms"] = round((time.perf_counter() - t0) * 1000, 1)
    known = 0.0
    for key in ("lock_wait_ms", "pick_ms", "renew_ms", "bootstrap_ms"):
        val = timing.get(key)
        if isinstance(val, (int, float)):
            known += float(val)
    done = timing.get("done_ms")
    if isinstance(done, (int, float)):
        pre = 0.0
        for key in ("lock_wait_ms", "pick_ms", "renew_ms", "bootstrap_ms"):
            val = timing.get(key)
            if isinstance(val, (int, float)):
                pre += float(val)
        timing["generation_ms"] = round(max(0.0, float(done) - pre), 1)
        known += float(timing["generation_ms"])
    timing["unattributed_ms"] = round(max(0.0, float(timing["total_ms"]) - known), 1)
    return timing

_engine: Any = None
_protocol_engine: Any = None
_cfg: EngineConfig | None = None
_lock = threading.Lock()
_image_submission_lock = threading.Lock()
_sticky_id: str | None = None

EMPTY_POOL_MSG = (
    "号池无可用账号（需 enabled + hatch_sess）。"
    "请到管理台「号池」页导入 Cookie（至少含 hatch_sess），"
    "或通过「导号/补号」入池后再试。"
)


def engine_config() -> EngineConfig:
    global _cfg
    if _cfg is None:
        _cfg = load_engine_config()
    return _cfg


def engine_backend() -> str:
    from app.config import get_settings

    return get_settings().effective_engine_backend


def get_engine() -> Any:
    global _engine, _protocol_engine
    backend = engine_backend()
    if backend not in ("cdp", "protocol"):
        raise MuseGenerationError(
            f"Unsupported ENGINE_BACKEND={backend!r}; use protocol or cdp"
        )
    with _lock:
        if backend == "protocol":
            if _protocol_engine is None:
                from app.muse_engine.protocol_engine import ProtocolEngine

                _protocol_engine = ProtocolEngine(engine_config())
                logger.info("muse_engine ready backend=protocol (Noise + chat.stream)")
            return _protocol_engine
        if _engine is None:
            cfg = engine_config()
            _engine = MuseEngine(cfg)
            _engine.proxy_resolver = pool_store.get_proxy
            logger.info("muse_engine ready backend=cdp chromium=%s cdp=%s", cfg.chromium, cfg.cdp_port)
        return _engine


def _submit_generation(work, *, model=None, settings=None):
    from app.config import get_settings

    settings = settings or get_settings()
    scheduler.configure(
        min(settings.engine_concurrency, settings.max_concurrency),
        settings.generation_queue_capacity,
    )
    from app.request_context import current
    identity = current.get()
    model = model or (identity.model if identity else 'unknown')
    return scheduler.submit(work, wait_sec=settings.queue_wait_sec,
                            principal=identity.principal if identity else 'admin-console',
                            model=model,
                            principal_limit=settings.per_key_concurrency,
                            model_limit=getattr(settings,model+'_concurrency',settings.max_concurrency))


async def run_generation_async(*args, **kwargs):
    # asyncio propagates cancellation to queued futures. Running upstream work
    # retains its account lease until it really finishes.
    model = args[1] if len(args) > 1 else kwargs.get('expect', 'image')
    from app.config import get_settings
    from app.request_context import current
    settings = await asyncio.to_thread(get_settings)
    identity = current.get()
    owner_id = identity.principal if identity else 'admin-console'
    return await asyncio.wrap_future(
        _submit_generation(partial(run_generation, *args, owner_id=owner_id, **kwargs),
                           model=model, settings=settings)
    )



def _account_proxy(acc: dict[str, Any]) -> dict | None:
    # Network identity is explicit. An explicit route never falls back to another exit.
    return pool_store.get_proxy(str(acc.get('id') or ''))


def _pick(force_rotate: bool = False, exclude_ids: set[str] | None = None) -> dict[str, Any] | None:
    from app.config import get_settings
    global _sticky_id

    cfg = get_settings()
    cap = cfg.acct_global_daily_cap
    if cap and pool_store.global_daily_used() + scheduler.snapshot()["busy_accounts"] >= cap:
        return None
    blocked = set(exclude_ids or set())
    preferred = _sticky_id
    # Protocol warm sticky remains a preference, never an eligibility bypass.
    # Busy accounts, cooldowns, daily quotas and minimum intervals all apply.
    if cfg.effective_engine_backend == "protocol" and not force_rotate:
        from app.muse_engine.protocol_pool import has_warm_worker, warm_account_ids
        if not preferred or preferred in blocked or not has_warm_worker(preferred):
            preferred = next((aid for aid in warm_account_ids() if aid not in blocked), None)
    acc = pool_store.pick_account(
        preferred_id=preferred,
        force_rotate=force_rotate,
        exclude_ids=blocked,
        min_interval_sec=cfg.acct_min_interval_sec,
        jitter_pct=cfg.acct_interval_jitter_pct,
        daily_quota=cfg.acct_daily_quota,
    )
    if acc:
        _sticky_id = str(acc["id"])
    return acc


def _acquire_account(*, force_rotate=False, exclude_ids=None, cancelled=None):
    from app.config import get_settings
    settings = get_settings()

    def can_wait():
        if settings.acct_global_daily_cap and pool_store.global_daily_used() >= settings.acct_global_daily_cap:
            return False
        return pool_store.has_waitable_accounts(exclude_ids=set(exclude_ids or ()), daily_quota=settings.acct_daily_quota)

    try:
        return scheduler.acquire_account(
            lambda busy: _pick(force_rotate, set(exclude_ids or ()) | busy),
            wait_sec=settings.queue_wait_sec,
            cancelled=cancelled,
            can_wait=can_wait,
        )
    except NoAvailableAccounts as exc:
        raise MuseGenerationError(EMPTY_POOL_MSG) from exc



def _renew_if_needed(
    acc: dict[str, Any], *, skip_http_if_warm: bool = False
) -> tuple[dict[str, str], dict]:
    cookies = dict(acc.get("cookies") or {})
    expires = dict(acc.get("cookies_exp") or {})
    if not cookies:
        cookies, expires = pool_store.get_cookies(str(acc["id"]))
    if skip_http_if_warm and engine_backend() == "protocol":
        try:
            from app.muse_engine.protocol_pool import has_warm_worker

            if has_warm_worker(str(acc.get("id") or "")) and cookies:
                return cookies, expires
        except Exception:
            pass
    proxy = _account_proxy(acc)
    try:
        result = MuseEngine.renew_session_http(
            cookies, expires, wake_vm=True, proxy=proxy
        )
    except MuseAuthError:
        pool_store.update(str(acc["id"]), ok=False, checked=True)
        raise
    new_cookies = result.get("cookies") or cookies
    new_exp = result.get("cookies_exp") or result.get("expires") or expires
    pool_store.apply_session_renewal(
        str(acc["id"]), new_cookies, new_exp, ok=True,
        assigned=bool(result.get("assigned")),
    )
    if not result.get("assigned"):
        raise MuseGenerationError(
            result.get("message") or "登录态有效，但工作区尚未分配（等 VM 供货）"
        )
    return new_cookies, new_exp


def _messages_to_prompt(body: dict[str, Any]) -> str:
    if body.get("prompt"):
        return str(body["prompt"])
    msgs = body.get("messages") or []
    parts: list[str] = []
    for m in msgs:
        if not isinstance(m, dict):
            continue
        role = m.get("role") or "user"
        content = m.get("content")
        if isinstance(content, list):
            texts = []
            for c in content:
                if isinstance(c, dict) and c.get("type") == "text":
                    texts.append(str(c.get("text") or ""))
                elif isinstance(c, str):
                    texts.append(c)
            content = "\n".join(texts)
        if content:
            parts.append(f"{role}: {content}" if role != "user" else str(content))
    return "\n\n".join(parts).strip() or "hi"


def _note_account_failure(acc_id: str, exc: Exception) -> None:
    """Apply 403/408 cooldowns without leaking upstream payloads."""
    if not acc_id:
        return
    from app.upstream_errors import UpstreamHTTPError
    from app.db import get_db
    if isinstance(exc, UpstreamHTTPError) and exc.status_code == 429:
        with get_db() as conn:
            conn.execute("UPDATE pool_accounts SET cooldown_until=?, auth_error='上游限流，请等待 Retry-After' WHERE id=?", (int(time.time()) + (exc.retry_after or 60), acc_id))
        return
    if isinstance(exc, MuseProxyError):
        from app import proxies
        row = pool_store.get(acc_id)
        if row:
            pid = proxies.effective_id(row)
            if pid:
                proxies.mark_failed(pid)
        return
    if isinstance(exc, MuseAuthError):
        from app.account_security import save_validation
        save_validation(acc_id, 'invalid', '上游授权失效，请更新凭证')
        return
    msg_l = str(exc)
    from app.config import get_settings
    cfg2 = get_settings()
    try:
        if "403" in msg_l:
            pool_store.note_cooldown(
                acc_id, int(getattr(cfg2, "acct_403_stop_hours", 24)) * 60
            )
        elif "408" in msg_l:
            pool_store.note_cooldown(
                acc_id,
                int(getattr(cfg2, "acct_408_cooldown_min", 3)),
                streak=True,
                disable_at=int(getattr(cfg2, "acct_408_disable_streak", 3)),
                cap_min=int(getattr(cfg2, "acct_cooldown_cap_min", 30)),
            )
    except Exception:
        pass


def _sync_chat_stream(
    prompt: str,
    *,
    timeout: int | None = None,
    timing: dict[str, Any] | None = None,
    cancelled: threading.Event | None = None,
    on_confirmed=None,
) -> Generator[str, None, None]:
    engine = get_engine()
    engine.start()
    last_err: Exception | None = None
    max_attempts = 1  # Never retry a rejected upstream request on another account.
    tried_ids: set[str] = set()
    timing = timing if timing is not None else _new_request_timing()
    t0 = time.perf_counter()
    emitted = False
    for attempt in range(max_attempts):
        acc: dict[str, Any] = {}
        try:
            t_pick = time.perf_counter()
            acc = _acquire_account(force_rotate=attempt > 0, exclude_ids=set(tried_ids), cancelled=cancelled)
            timing["pick_ms"] = round((time.perf_counter() - t_pick) * 1000, 1)
            aid = str(acc.get("id") or "")
            tried_ids.add(aid)
            timing["account_slot"] = _account_slot(aid)
            warm = False
            protocol = engine_backend() == "protocol"
            if protocol:
                try:
                    from app.muse_engine.protocol_pool import has_warm_worker
                    warm = has_warm_worker(aid)
                except Exception:
                    warm = False
            timing["reuse"] = bool(warm)
            t_renew = time.perf_counter()
            cookies, expires = _renew_if_needed(acc, skip_http_if_warm=warm)
            timing["renew_ms"] = round((time.perf_counter() - t_renew) * 1000, 1)
            timing["renew_skipped"] = bool(warm and timing["renew_ms"] < 50)
            timeline: list[dict[str, Any]] = []
            first_delta_set = False
            for delta in engine.chat_stream(
                cookies,
                prompt,
                expires,
                timeout=timeout,
                account_id=aid,
                timeline=timeline,
                **({"on_confirmed": on_confirmed} if on_confirmed else {}),
                **({"proxy": _account_proxy(acc)} if protocol else {}),
            ):
                if not first_delta_set and delta:
                    timing["first_delta_ms"] = round((time.perf_counter() - t0) * 1000, 1)
                    first_delta_set = True
                if cancelled is not None and cancelled.is_set():
                    timing["interrupted"] = True
                    return
                emitted = emitted or bool(delta)
                yield delta
            timing["done_ms"] = round((time.perf_counter() - t0) * 1000, 1)
            for item in timeline:
                if isinstance(item, dict) and item.get("timings_ms"):
                    tm = item["timings_ms"]
                    if tm.get("reuse"):
                        timing["reuse"] = True
                    if "bootstrap_ms" in tm:
                        timing["bootstrap_ms"] = tm.get("bootstrap_ms")
                    if "lock_wait_ms" in tm:
                        timing["lock_wait_ms"] = tm.get("lock_wait_ms")
                    break
            _finalize_timing(timing, t0)
            pool_store.note_use(aid)
            pool_store.reset_408(aid)
            return
        except (MuseAuthError, MuseProxyError, MuseGenerationError) as exc:
            last_err = exc
            _note_account_failure(str(acc.get("id") or ""), exc)
            logger.warning("chat attempt %s failed: %s", attempt + 1, exc)
            if emitted or (cancelled is not None and cancelled.is_set()):
                raise
            continue
        finally:
            if acc.get("id"):
                scheduler.release_account(str(acc["id"]))
    _finalize_timing(timing, t0)
    raise last_err or MuseGenerationError("chat failed")


async def chat_completions(body: dict[str, Any], *, on_stream_create=None) -> Any:
    """Return StreamingResponse-compatible async iterator OR dict for non-stream."""
    from fastapi.responses import StreamingResponse

    prompt = _messages_to_prompt(body)
    stream = bool(body.get("stream"))
    model = body.get("model") or "muse-spark"
    timing = _new_request_timing()
    from app.config import get_settings
    settings = await asyncio.to_thread(get_settings)
    timeout = body.get("timeout")
    try:
        timeout_i = int(timeout) if timeout is not None else None
    except (TypeError, ValueError):
        timeout_i = None

    if not stream:
        def _run() -> str:
            return "".join(_sync_chat_stream(prompt, timeout=timeout_i, timing=timing))

        text = await asyncio.wrap_future(_submit_generation(_run, model='chat', settings=settings))
        return {
            "id": "chatcmpl-" + uuid.uuid4().hex[:12],
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            "muse_timing": timing,
        }

    queue: asyncio.Queue = asyncio.Queue(maxsize=64)
    loop = asyncio.get_running_loop()
    stopped = threading.Event()
    terminal_pending = None

    def _send(item) -> bool:
        if stopped.is_set():
            return False
        pending = asyncio.run_coroutine_threadsafe(queue.put(item), loop)
        while not stopped.is_set():
            try:
                pending.result(timeout=0.1)
                return True
            except FutureTimeout:
                continue
        pending.cancel()
        return False

    operation = "stream_" + uuid.uuid4().hex if on_stream_create else None
    started = threading.Event()

    def _finish_stream(outcome, reason):
        if not operation:
            return
        try:
            usage.finish_stream(operation, outcome, reason)
        except Exception as exc:
            logger.exception("流式用量写入失败 operation=%s", operation)
            usage.mark_unknown(operation, "terminal_write_failed:" + reason)
            raise MuseGenerationError("流式用量状态待核实") from exc

    def _producer() -> None:
        started.set()
        has_content = False
        confirmed = False

        def confirm():
            nonlocal confirmed
            confirmed = True

        try:
            iterator = _sync_chat_stream(
                prompt, timeout=timeout_i, timing=timing, cancelled=stopped,
                **({"on_confirmed": confirm} if operation else {}),
            )
            try:
                for delta in iterator:
                    has_content = has_content or bool(delta)
                    if not _send(delta):
                        timing["interrupted"] = True
                        break
            finally:
                iterator.close()
        except Exception as exc:
            if confirmed:
                _finish_stream("settled", "completed")
            else:
                _finish_stream(usage.failure_outcome(exc), "stream_error")
            raise
        if operation:
            if confirmed:
                _finish_stream("settled", "completed")
            elif timing.get("interrupted"):
                _finish_stream("unknown", "client_disconnected")
            elif not has_content:
                _finish_stream("released", "empty_stream")
                raise MuseGenerationError("上游未返回有效内容")
            else:
                _finish_stream("settled", "completed")

    if operation:
        admission = asyncio.create_task(asyncio.to_thread(usage.start_stream, on_stream_create, operation))
        try:
            await asyncio.shield(admission)
        except asyncio.CancelledError:
            # Wait for the write before compensating. No work has been submitted.
            await admission
            await asyncio.to_thread(_finish_stream, "released", "not_admitted")
            raise
    try:
        future = _submit_generation(_producer, model='chat', settings=settings)
    except Exception:
        await asyncio.to_thread(_finish_stream, "released", "not_admitted")
        raise

    def _finished(done) -> None:
        nonlocal terminal_pending
        if stopped.is_set() and not (operation and not started.is_set()):
            return
        item: dict[str, Any] | None
        try:
            done.result()
        except BaseException as exc:
            item = {"error": {"message": str(exc), "type": "server_error", "code": getattr(exc, "code", "muse_engine_error")}}
        else:
            item = None
        # Completion can occur on the event-loop thread when queued work is
        # cancelled; never block that thread waiting for queue space.
        async def deliver_terminal():
            nonlocal item
            if operation and not started.is_set():
                try:
                    await asyncio.to_thread(_finish_stream, "released", "cancelled_before_execution")
                except MuseGenerationError:
                    item = {"error": {"message": "任务未能启动，用量状态待核实",
                                      "type": "server_error", "code": "usage_write_failed"}}
            if not stopped.is_set():
                await queue.put(item)

        pending = asyncio.run_coroutine_threadsafe(deliver_terminal(), loop)
        if operation and not started.is_set():
            return  # A disconnected client must not cancel the accounting write.
        terminal_pending = pending
        if stopped.is_set():
            pending.cancel()
        def consume_error(f):
            if not f.cancelled():
                f.exception()
        pending.add_done_callback(consume_error)

    future.add_done_callback(_finished)

    async def event_gen() -> AsyncIterator[bytes]:
        cid = "chatcmpl-" + uuid.uuid4().hex[:12]
        try:
            while True:
                item = await queue.get()
                if isinstance(item, dict):
                    yield f"data: {json.dumps(item, ensure_ascii=False)}\n\n".encode()
                    yield b"data: [DONE]\n\n"
                    break
                payload = {
                    "id": cid, "object": "chat.completion.chunk",
                    "created": int(time.time()), "model": model,
                    "choices": [{"index": 0, "delta": {} if item is None else {"content": item},
                                 "finish_reason": "stop" if item is None else None}],
                }
                if item is None:
                    payload["muse_timing"] = timing
                yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode()
                if item is None:
                    yield b"data: [DONE]\n\n"
                    break
        finally:
            stopped.set()
            future.cancel()
            if terminal_pending is not None:
                terminal_pending.cancel()

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
            "X-Muse-Request-Id": str(timing.get("request_id") or ""),
        },
    )


def local_models() -> dict[str, Any]:
    models = [
        {"id": "muse-spark", "object": "model", "owned_by": "muse"},
        {"id": "muse-image", "object": "model", "owned_by": "muse"},
        {"id": "muse-video", "object": "model", "owned_by": "muse"},
        {"id": "gpt-4o-mini", "object": "model", "owned_by": "muse-alias"},
    ]
    return {"object": "list", "data": models}


def _proxy_server_for(aid: str) -> str:
    """每次检测/分配都换一条新 SID。账号上存的旧出口经常已经失效。"""
    from app.config import get_settings
    from app.signup.protocol import fresh_sticky_proxy, pick_proxy

    fresh = fresh_sticky_proxy()
    if fresh:
        return fresh
    proxy = pool_store.get_proxy(aid) or {}
    server = str(proxy.get("server") or "").strip()
    if server:
        return server
    return pick_proxy(getattr(get_settings(), "proxies", "") or "") or ""


def _lease_workspace(aid: str, server: str) -> None:
    """用注册同一套协议租 standard 工作区。在独立线程里跑，避免挡住正在运行的事件循环。"""

    async def _run() -> None:
        from app.signup.protocol import HttpMuseClient, MuseSession

        cookies, _expires = pool_store.get_cookies(aid)
        row = pool_store.get(aid) or {}
        fp: dict[str, Any] = {}
        raw = row.get("fingerprint_json")
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    fp = parsed
            except json.JSONDecodeError:
                fp = {}
        sess = MuseSession(
            cookies=dict(cookies),
            fingerprint=fp,
            proxy_url=server,
            email=str(row.get("email") or ""),
        )
        sess.hatch_sess = cookies.get("hatch_sess") or ""
        client = HttpMuseClient("https://muse.ai", proxy=server or None)
        await client.lease_vm(sess)
        if sess.cookies.get("hatch_sess"):
            pool_store.update(aid, cookies=dict(sess.cookies))

    def _worker() -> None:
        asyncio.run(_run())

    err: dict[str, BaseException] = {}

    def _thread() -> None:
        try:
            _worker()
        except BaseException as exc:  # noqa: BLE001
            err["e"] = exc

    th = threading.Thread(target=_thread, daemon=True)
    th.start()
    th.join()
    if "e" in err:
        raise err["e"]


def test_account_session(aid: str) -> dict[str, Any]:
    from app.account_security import verify_account
    return verify_account(aid)


# --- P3: image / video generation -------------------------------------------

def provision_vm(aid: str, vm_type: str = "standard") -> dict[str, Any]:
    """纯协议租用工作区 VM：POST /api/hatch/lease-vm {"vmType":"standard"}。"""
    import requests

    from app.config import get_settings
    from app.muse_engine.browser_proxy import request_proxy_context
    from app.signup.protocol import expand_proxy_sid, parse_proxy_list

    cookies, _ = pool_store.get_cookies(aid)
    if not cookies.get("hatch_sess"):
        raise MuseAuthError("缺少 hatch_sess，无法租用工作区")
    proxy = pool_store.get_proxy(aid)
    if not proxy:
        plist = parse_proxy_list(get_settings().proxies)
        if plist:
            proxy = {"server": expand_proxy_sid(plist[0])}
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36",
        "Origin": "https://muse.ai",
        "Referer": "https://muse.ai/thread/new",
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
        "Content-Type": "application/json",
        "Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items() if v),
    }
    with request_proxy_context(proxy) as opts:
        r = requests.post(
            "https://muse.ai/api/hatch/lease-vm",
            headers=headers,
            json={"vmType": vm_type},
            timeout=45,
            **opts,
        )
    if r.status_code != 200:
        raise MuseGenerationError(f"lease-vm HTTP {r.status_code}: {r.text[:160]}")
    data = r.json() if r.content else {}
    if data.get("status") != "assigned" or not data.get("gatewayUrl"):
        raise MuseGenerationError(f"lease-vm 未返回 assigned: {str(data)[:160]}")
    pool_store.update(aid, assigned=True, ok=True, checked=True)
    return {
        "ok": True,
        "vm_name": data.get("vmName"),
        "vm_id": data.get("vmId"),
        "gateway": data.get("gatewayUrl"),
    }


def relogin_password(aid: str) -> dict[str, Any]:
    """纯协议密码重登：restart → send-otp → confirm-password，换新 hatch_sess。"""
    import asyncio

    from app.signup.protocol import HttpMuseClient, MuseSession

    row = pool_store.get(aid) or {}
    email = str(row.get("email") or "").strip()
    pwd = pool_store.get_password(aid)
    if not email or not pwd:
        raise MuseAuthError("账号缺少邮箱或密码，无法自动重登")

    fp = None
    if row.get("fingerprint_json"):
        try:
            fp = json.loads(row["fingerprint_json"])
        except Exception:
            fp = None
    proxy = pool_store.get_proxy(aid)
    proxy_url = (proxy or {}).get("server") or None

    sess = MuseSession(email=email, fingerprint=fp or {})
    client = HttpMuseClient("https://muse.ai", proxy=proxy_url)

    async def _run() -> None:
        await client.restart(sess, resume=False)
        data = await client.send_otp(sess, email, row.get("region") or "US")
        if not data.get("password_login_available"):
            raise MuseAuthError("该账号当前不开放密码登录（password_login_available=false）")
        await client.confirm_password(sess, pwd, remember_device=True)

    asyncio.run(_run())
    cookies = dict(sess.cookies or {})
    if not cookies.get("hatch_sess"):
        raise MuseAuthError("重登成功但未拿到 hatch_sess")
    pool_store.update(aid, cookies=cookies, ok=True, checked=True)
    return {"ok": True, "cookies": cookies, "relogged": True}


def keepalive_account(aid: str) -> dict[str, Any]:
    # Expired credentials require the user's supported login flow.
    from app.account_security import verify_account
    return verify_account(aid)


def quota(aid: str) -> dict[str, Any]:
    """CDP quota read for one pool account; renew first so Cookie expires stay real."""
    if engine_backend() == 'protocol':
        # No verified quota endpoint in the preserved protocol engine.
        return {'found': False, 'reason': 'protocol_quota_unsupported',
                'message': '当前纯协议引擎尚无已验证的额度查询接口，请在官网查看额度'}
    cookies, expires = pool_store.get_cookies(aid)
    if not cookies.get("hatch_sess"):
        raise MuseGenerationError("missing_hatch_sess")
    row = pool_store.get(aid) or {}
    proxy = pool_store.get_proxy(aid)
    try:
        renewed = MuseEngine.renew_session_http(
            cookies, expires, wake_vm=False, proxy=proxy, require_assigned=False
        )
        cookies = renewed.get("cookies") or cookies
        expires = renewed.get("cookies_exp") or renewed.get("expires") or expires
        pool_store.apply_session_renewal(
            aid, cookies, expires, ok=True, assigned=bool(renewed.get("assigned"))
        )
        if not renewed.get("assigned"):
            raise MuseGenerationError(
                renewed.get("message") or "登录态有效，但工作区尚未分配（等 VM 供货）"
            )
    except MuseAuthError:
        pool_store.update(aid, ok=False, checked=True)
        raise
    if not renewed.get("assigned"):
        # 工作区没分配时页面里没有额度面板，直接给出明确原因，避免照旧报错
        return {
            "found": False,
            "reason": "workspace_not_assigned",
            "status": renewed.get("status"),
            "message": "工作区尚未分配（等 VM 供货），暂时读不到额度",
        }
    eng = get_engine()
    return eng.quota(cookies, expires, account_id=aid)


def media_url(name: str) -> str:
    from app.config import get_settings

    base = (getattr(get_settings(), "public_base", None) or "").rstrip("/")
    return f"{base}/v1/media/{name}" if base else f"/v1/media/{name}"


def media_path(name: str) -> str:
    import os

    return os.path.join(engine_config().media_dir, name)


def prepare_reference_images(images: list[str]) -> list[str]:
    """Validate and snapshot refs as data URLs before queuing."""
    import base64
    import binascii

    from app.muse_engine.engine import (
        MAX_REFERENCE_TOTAL_BYTES,
        MuseGenerationError,
        RefImageSafetyError,
    )

    engine = get_engine()
    prepared: list[str] = []
    total_bytes = 0
    for index, image in enumerate(images):
        try:
            b64, mime = engine._normalize_image(image)
            data = base64.b64decode(b64, validate=True)
        except (RefImageSafetyError, MuseGenerationError, binascii.Error, ValueError) as exc:
            raise MuseGenerationError(f"images[{index}]: {exc}") from exc
        total_bytes += len(data)
        if total_bytes > MAX_REFERENCE_TOTAL_BYTES:
            raise MuseGenerationError(
                f"参考素材总大小超过 {MAX_REFERENCE_TOTAL_BYTES // (1024 * 1024)} MiB 限制"
            )
        prepared.append(f"data:{mime};base64,{b64}")
    return prepared


def _run_generation(
    prompt: str,
    expect: str,
    timeout: int | None = None,
    *,
    reference_images: list[str] | None = None,
    on_progress=None,
    on_acquired=None,
) -> tuple[dict[str, Any], str]:
    """Run the selected protocol/CDP backend; returns (result_dict, account_id)."""
    engine = get_engine()
    engine.start()
    cfg = engine_config()
    if timeout is None:
        timeout = cfg.video_timeout if expect == "video" else cfg.image_timeout
    last_err: Exception | None = None
    t0 = time.time()
    log_lines: list[dict[str, Any]] = []
    attempts: list[dict[str, Any]] = []

    def _log(msg: str, level: str = "info") -> None:
        log_lines.append({"t": int(time.time() * 1000), "lv": level, "msg": str(msg)[:300]})

    def _acc_label(acc_row: dict[str, Any]) -> str:
        try:
            from app.pool import store as _ps

            row = _ps.get(str(acc_row.get("id"))) or {}
            return str(row.get("label") or row.get("name") or "")
        except Exception:
            return ""

    _log(f"开始生成 · {expect} · 提示词 {prompt[:60]}")
    max_attempts = 1  # A failed/ambiguous generation must not be submitted twice.
    tried_ids: set[str] = set()
    for attempt in range(max_attempts):
        at0 = time.time()
        acc_row: dict[str, Any] = {}
        try:
            _log(f"第 {attempt + 1}/{max_attempts} 次尝试")
            acc = _acquire_account(force_rotate=attempt > 0, exclude_ids=set(tried_ids))
            tried_ids.add(str(acc["id"]))
            acc_row = dict(acc)
            if on_acquired:
                on_acquired()
            label = _acc_label(acc_row)
            _log(f"选中账号 {label or acc_row.get('id')}（{acc_row.get('id')}）")
            cookies, expires = _renew_if_needed(acc)
            _log("续签会话（/api/session）")
            acc_fp = None
            raw_fp = acc.get("fingerprint_json") or acc.get("fingerprint")
            if raw_fp:
                try:
                    acc_fp = raw_fp if isinstance(raw_fp, dict) else json.loads(str(raw_fp))
                except Exception:
                    acc_fp = None
            res = engine.generate(
                cookies,
                prompt,
                expect=expect,
                timeout=int(timeout),
                expires=expires,
                account_id=str(acc["id"]),
                on_progress=on_progress,
                reference_images=reference_images or None,
                on_log=lambda m: _log(m),
                fingerprint=acc_fp,
                **({"proxy": _account_proxy(acc)} if engine_backend() == "protocol" else {}),
            )
            _log(f"生成完成 · 用时 {time.time() - t0:.1f}s · 文件 {res.get('filename')}")
            attempts.append(
                {
                    "at": int(at0 * 1000),
                    "account": label,
                    "accountId": str(acc_row.get("id") or ""),
                    "ticket": "",
                    "profile": "",
                    "sid": "",
                    "region": "",
                    "status": 200,
                    "outcome": "success",
                    "ms": int((time.time() - at0) * 1000),
                    "error": "",
                }
            )
            pool_store.note_use(str(acc["id"]))
            pool_store.reset_408(str(acc["id"]))
            res["_engine_log"] = log_lines
            res["_engine_attempts"] = attempts
            return res, str(acc["id"])
        except (MuseAuthError, MuseProxyError, MuseGenerationError) as exc:
            last_err = exc
            _note_account_failure(str(acc_row.get("id") or ""), exc)
            attempts.append(
                {
                    "at": int(at0 * 1000),
                    "account": _acc_label(acc_row) if acc_row else "",
                    "accountId": str(acc_row.get("id") or "") if acc_row else "",
                    "ticket": "",
                    "profile": "",
                    "sid": "",
                    "region": "",
                    "status": 500,
                    "outcome": "http_error",
                    "ms": int((time.time() - at0) * 1000),
                    "error": str(exc)[:300],
                }
            )
            logger.warning("%s attempt %s failed: %s", expect, attempt + 1, exc)
            continue
        finally:
            if acc_row.get("id"):
                scheduler.release_account(str(acc_row["id"]))
    raise last_err or MuseGenerationError(f"{expect} failed")


def run_generation(*args, owner_id=None, **kwargs):
    # Release upstream account before publishing. Storage errors must neither
    # invalidate an authorized account nor repeat a billable model request.
    from app.object_storage import publish
    result, account_id = _run_generation(*args, **kwargs)
    if owner_id:
        from app.media_access import register
        register(result["filename"], owner_id)
    return publish(result), account_id


def image_response(
    prompt: str,
    res: dict[str, Any],
    *,
    size: str | None = None,
    response_format: str = "url",
) -> dict[str, Any]:
    import base64
    import os

    item: dict[str, Any] = {
        "revised_prompt": prompt,
        "url": media_url(res["filename"]),
        "size": size or "auto",
        "kind": res.get("kind"),
        "bytes": res.get("size"),
    }
    from app.object_storage import delivery
    stored = delivery(res["filename"])
    if stored:
        item.update(stored)
    if response_format == "b64_json":
        fpath = res.get("path") or media_path(res["filename"])
        with open(fpath, "rb") as f:
            item["b64_json"] = base64.b64encode(f.read()).decode()
        item.pop("url", None)
    return {"created": int(time.time()), "data": [item]}


def _submit_media_task(worker, tid, *, model):
    from app.muse_engine import tasks as task_store

    worker_started = threading.Event()

    def failed(exc):
        uncertain = worker_started.is_set()
        status = getattr(exc, "status_code", 429) if isinstance(exc, SchedulingError) else 503
        code = getattr(exc, "code", "scheduler_error")
        message = "任务终态写入失败，请先核实结果" if uncertain else str(exc)
        changes = {"status": "failed", "error": message, "error_code": code, "usage_uncertain": uncertain}
        try:
            task_store.update_task(tid, log_status=status, **changes)
        except Exception:
            # The log itself can be the failing write. End polling independently
            # without releasing a potentially completed upstream operation.
            logger.exception("任务和日志联合写入失败 task=%s", tid)
            try:
                task = task_store.update_task(tid, **changes)
            except Exception:
                logger.exception("任务终态写入失败 task=%s", tid)
                usage.mark_unknown(tid, "scheduler_error")
                return
            if task and task["status"] == "failed":
                from app.call_log import finish_task_log
                finish_task_log(tid, status=status, error=message)

    try:
        def claimed_worker():
            import uuid
            if task_store.claim_task(tid, uuid.uuid4().hex):
                worker_started.set()
                worker()
        future = _submit_generation(claimed_worker, model=model)
    except BaseException:
        task_store.discard_unaccepted(tid)
        raise

    def finished(done):
        try:
            done.result()
        except BaseException as exc:
            failed(exc if not isinstance(exc, CancelledError) else RuntimeError("Server stopped before task started"))
    future.add_done_callback(finished)


def queue_image_task(**kwargs) -> JSONResponse:
    with _image_submission_lock:
        return _queue_image_task(**kwargs)


def _queue_image_task(
    *,
    prompt: str,
    api_prompt: str,
    reference_images: list[str],
    size: str | None = None,
    response_format: str = "url",
    timeout: int | None = None,
    idempotency_key: str | None = None,
    idempotency_scope: str | None = None,
    on_admit=None,
    on_create=None,
    owner_id: str = "legacy-admin",
) -> JSONResponse:
    from app.muse_engine import tasks as task_store

    if idempotency_key and len(idempotency_key) > 256:
        raise MuseGenerationError("Idempotency-Key too long")
    key_hash = (
        hashlib.sha256(
            (json.dumps([idempotency_scope, idempotency_key]) if idempotency_scope is not None else idempotency_key).encode()
        ).hexdigest() if idempotency_key else None
    )
    cfg = engine_config()
    to = timeout or cfg.image_timeout
    request_fields = {"prompt": api_prompt, "references": reference_images, "size": size}
    requested_timeout = int(timeout) if timeout else None

    def request_digest(fields):
        return hashlib.sha256(json.dumps(fields, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    request_hash = "v2:" + request_digest({
        **request_fields, "response_format": response_format, "timeout": requested_timeout,
    }) if key_hash else None

    existing = task_store.find_image_request(key_hash) if key_hash else None
    if existing:
        if existing.get("owner_id") not in (owner_id, "legacy-admin"):
            raise MuseGenerationError("Idempotency-Key reused with different request")
        stored_hash = existing.get("image_request_hash")
        # Earlier tasks stored the format in the payload and did not retain timeout.
        same_request = stored_hash == request_hash
        if stored_hash and not stored_hash.startswith("v2:"):
            same_request = (
                stored_hash == request_digest(request_fields)
                and (existing.get("response_format") or "url") == response_format
            )
        if not same_request:
            raise MuseGenerationError("Idempotency-Key reused with different request")
        return JSONResponse(
            status_code=202,
            content={
                "id": existing["id"],
                "task_id": existing["id"],
                "object": "image.task",
                "status": existing["status"],
                "progress": existing.get("progress", 0),
                "created_at": existing["created_at"],
            },
        )

    if on_admit is not None:
        on_admit()
    task = task_store.create_task(
        "image", prompt,
        api_prompt=api_prompt,
        size=size,
        response_format=response_format,
        request_key=key_hash,
        request_hash=request_hash,
        owner_id=owner_id,
        image_request_key=key_hash,
        image_request_hash=request_hash,
        on_create=on_create,
    )
    tid = task["id"]

    def worker() -> None:
        timing = {"t0": time.time()}
        generated = False
        try:
            res, acc_id = run_generation(
                api_prompt,
                "image",
                to,
                reference_images=reference_images,
                owner_id=owner_id,
                on_progress=lambda p: task_store.update_task(tid, progress=p),
                on_acquired=lambda: task_store.update_task(tid, status="processing"),
            )
            generated = True
            done_url = media_url(res["filename"])
            task_store.update_task(
                tid,
                status="completed",
                log_status=200,
                log_urls=[done_url],
                progress=100,
                account=acc_id,
                elapsed=round(time.time() - timing["t0"], 1),
                url=done_url,
                log=res.get("_engine_log"),
                attempts=res.get("_engine_attempts"),
                result={
                    **{k: res[k] for k in ("filename", "size", "kind") if k in res},
                    "url": done_url,
                    "path": res.get("path"),
                },
            )
        except Exception as exc:  # noqa: BLE001
            task_store.update_task(
                tid,
                status="failed",
                usage_uncertain=generated or usage.failure_outcome(exc) == "unknown",
                log_status=getattr(exc, "status_code", 429) if isinstance(exc, SchedulingError) else 502,
                error=str(exc),
                error_code=getattr(exc, "code", "muse_engine_error"),
                elapsed=round(time.time() - timing["t0"], 1),
            )

    _submit_media_task(worker, tid, model='image')
    return JSONResponse(
        status_code=202,
        content={
            "id": tid,
            "task_id": tid,
            "object": "image.task",
            "status": "queued",
            "progress": 0,
            "created_at": task["created_at"],
        },
    )


def queue_video_task(
    *,
    prompt: str,
    api_prompt: str,
    reference_images: list[str],
    timeout: int | None = None,
    on_create=None,
    owner_id: str = "legacy-admin",
) -> dict[str, Any]:
    from app.muse_engine import tasks as task_store

    cfg = engine_config()
    to = timeout or cfg.video_timeout
    task = task_store.create_task(
        "video", prompt, api_prompt=api_prompt, progress=10, on_create=on_create, owner_id=owner_id,
    )
    tid = task["id"]

    def worker() -> None:
        timing = {"t0": time.time()}
        generated = False
        try:
            res, acc_id = run_generation(
                api_prompt,
                "video",
                to,
                reference_images=reference_images,
                owner_id=owner_id,
                on_progress=lambda p: task_store.update_task(tid, progress=p),
                on_acquired=lambda: task_store.update_task(tid, status="processing"),
            )
            generated = True
            vurl = media_url(res["filename"])
            task_store.update_task(
                tid,
                status="completed",
                log_status=200,
                log_urls=[vurl],
                progress=100,
                account=acc_id,
                elapsed=round(time.time() - timing["t0"], 1),
                url=vurl,
                log=res.get("_engine_log"),
                attempts=res.get("_engine_attempts"),
                video={"url": vurl},
                result={
                    "url": vurl,
                    "filename": res["filename"],
                    "bytes": res.get("size"),
                    "kind": res.get("kind"),
                    "path": res.get("path"),
                },
            )
        except Exception as exc:  # noqa: BLE001
            task_store.update_task(
                tid,
                status="failed",
                usage_uncertain=generated or usage.failure_outcome(exc) == "unknown",
                log_status=getattr(exc, "status_code", 429) if isinstance(exc, SchedulingError) else 502,
                elapsed=round(time.time() - timing["t0"], 1),
                error=str(exc),
                error_code=getattr(exc, "code", "muse_engine_error"),
            )

    _submit_media_task(worker, tid, model='video')
    return {
        "id": tid,
        "task_id": tid,
        "object": "video.task",
        "status": "queued",
        "progress": 10,
        "created_at": task["created_at"],
    }


def _public_task(task: dict[str, Any]) -> dict[str, Any]:
    fields = ("id", "object", "kind", "prompt", "status", "progress",
              "created_at", "updated_at", "elapsed", "url", "size", "response_format", "error_code")
    out = {key: task[key] for key in fields if key in task}
    out["error"] = "任务执行失败，请联系管理员查看详细记录" if task.get("error") else None
    result = task.get("result")
    if isinstance(result, dict):
        out["result"] = {key: result[key] for key in ("url", "filename", "size", "bytes", "kind") if key in result}
    else:
        out["result"] = None
    return out


def _may_read_task(task, owner_id, admin):
    return admin or task.get("owner_id") in ("legacy-admin", owner_id)


def get_image_task_view(task_id: str, *, owner_id=None, admin=False) -> dict[str, Any] | None:
    from app.muse_engine import tasks as task_store

    task = task_store.get_task(task_id)
    if not task or task.get("kind") != "image" or not _may_read_task(task, owner_id, admin):
        return None
    out = _public_task(task)
    if out.get("status") in ("completed", "succeeded", "success", "done") and (out.get("result") or {}).get("filename"):
        out["status"] = "completed"
        fmt = out.get("response_format") or "url"
        if fmt == "b64_json":
            out.pop("url", None)
            out["result"].pop("url", None)
        out.update(
            image_response(
                out.get("prompt") or "",
                task["result"],
                size=out.get("size"),
                response_format=fmt,
            )
        )
        item = out["data"][0]
        if item.get("storage"):
            from app.object_storage import delivery
            stored = delivery(out["result"]["filename"])
            if fmt == "b64_json":
                stored = {key: value for key, value in stored.items() if key != "url"}
            out.update(stored)
            out["result"].update(stored)
    return out


def get_video_task_view(task_id: str, *, owner_id=None, admin=False) -> dict[str, Any] | None:
    from app.muse_engine import tasks as task_store

    t = task_store.get_task(task_id)
    if not t or t.get("kind") != "video" or not _may_read_task(t, owner_id, admin):
        return None
    out = _public_task(t)
    status = out.get("status")
    if status in ("succeeded", "success", "done"):
        out["status"] = "completed"
    if out.get("status") == "completed":
        out["progress"] = 100
    elif out.get("status") == "processing":
        out["progress"] = max(out.get("progress", 0) or 0, 15)
    from app.object_storage import delivery
    result = out.get("result") or {}
    stored = delivery(result["filename"]) if result.get("filename") else None
    if stored:
        out.update(stored)
        out["video"] = {"url": stored["url"]}
        out["result"] = {**result, **stored}
    vurl = out.get("url")
    if not vurl and isinstance(out.get("result"), dict):
        vurl = out["result"].get("url")
    if not vurl and isinstance(t.get("video"), dict):
        vurl = t["video"].get("url")
    if vurl:
        out["url"] = vurl
        if "video" not in out:
            out["video"] = {"url": vurl}
    return out
