"""Overview metrics — call_logs aggregates + upstream health + pool + keys."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Query, Request

from app.auth_admin import require_admin
from app.config import get_settings
from app.db import get_db
from app.pool import store as pool_store

router = APIRouter(tags=["overview"])

TZ = ZoneInfo("Asia/Shanghai")

RANGE_HOURS = {
    "6h": 6,
    "24h": 24,
    "7d": 24 * 7,
    "30d": 24 * 30,
}


def _parse_created(s: str) -> datetime | None:
    if not s:
        return None
    raw = s.strip()
    try:
        if raw.endswith("Z"):
            return datetime.fromisoformat(raw.replace("Z", "+00:00"))
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        try:
            return datetime.strptime(raw[:19], "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=timezone.utc
            )
        except ValueError:
            return None


def _success(status: int | None) -> bool:
    return status is not None and 200 <= int(status) < 400


def _window_start(hours: int) -> datetime:
    return datetime.now(timezone.utc) - timedelta(hours=hours)


def _today_start_shanghai() -> datetime:
    now = datetime.now(TZ)
    local_midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return local_midnight.astimezone(timezone.utc)


def _summaries(conn, today: datetime, since: datetime) -> list[dict[str, Any]]:
    # Both databases write UTC timestamps with second precision. Preserve older
    # ISO offsets by parsing just those non-canonical timestamps in Python.
    rows = conn.execute(
        """
        SELECT substr(COALESCE(NULLIF(api_type,''), NULLIF(path,''), 'other'),1,40) AS kind,
               CASE WHEN length(created_at)=19 AND created_at LIKE '____-__-__ __:__:__'
                    THEN NULL ELSE created_at END AS legacy_time,
               CASE WHEN created_at >= ? THEN 1 ELSE 0 END AS in_today,
               CASE WHEN created_at >= ? THEN 1 ELSE 0 END AS in_range,
               COUNT(*) AS total,
               SUM(CASE WHEN status >= 200 AND status < 400 THEN 1 ELSE 0 END) AS ok
        FROM call_logs WHERE status IS NOT NULL GROUP BY 1,2,3,4
        """,
        (today.strftime("%Y-%m-%d %H:%M:%S"), since.replace(tzinfo=None).isoformat(sep=" ")),
    )
    results: list[dict[str, Any]] = [
        {"total": 0, "ok": 0, "fail": 0, "by_type": {}} for _ in range(3)
    ]
    for row in rows:
        in_today, in_range = row["in_today"], row["in_range"]
        if row["legacy_time"] is not None:
            dt = _parse_created(row["legacy_time"])
            in_today, in_range = bool(dt and dt >= today), bool(dt and dt >= since)
        for summary, include in zip(results, (True, in_today, in_range)):
            if not include:
                continue
            slot = summary["by_type"].setdefault(row["kind"], {"total": 0, "ok": 0, "fail": 0})
            for target in (summary, slot):
                target["total"] += row["total"]
                target["ok"] += row["ok"]
                target["fail"] += row["total"] - row["ok"]
    for summary in results:
        total = summary["total"]
        summary["success_rate"] = round(100.0 * summary["ok"] / total, 2) if total else None
    return results


@router.get("/overview")
def overview(
    request: Request,
    ov_range: str = Query(default="24h", alias="range"),
):
    require_admin(request)
    hours = RANGE_HOURS.get(ov_range, 24)
    since = _window_start(hours)
    today = _today_start_shanghai()
    since_s = since.strftime("%Y-%m-%dT%H:%M:%SZ")
    today_s = today.strftime("%Y-%m-%dT%H:%M:%SZ")

    with get_db() as conn:
        cumulative, today_agg, range_agg = _summaries(conn, today, since)
        keys = conn.execute(
            "SELECT COUNT(*) AS total, COUNT(CASE WHEN enabled=1 THEN 1 END) AS enabled "
            "FROM api_keys WHERE kind='user'"
        ).fetchone()
        events = conn.execute(
            "SELECT id, level, message, created_at FROM events "
            "WHERE level IN ('error','warn') OR message LIKE '%FAIL%' "
            "ORDER BY id DESC LIMIT 20"
        ).fetchall()
        # also recent failed call_logs as events fallback
        fail_logs = conn.execute(
            "SELECT id, status, path, api_type, error, created_at FROM call_logs "
            "WHERE status >= 400 "
            "ORDER BY id DESC LIMIT 15"
        ).fetchall()

    s = get_settings()
    backend = s.effective_engine_backend
    local_stats = pool_store.stats()
    pool: dict[str, Any] = {
        "ok": True,
        "backend": backend,
        "stats": local_stats,
        "account_count": local_stats.get("total") or local_stats.get("count") or 0,
        "source": "local_pool",
    }
    health: dict[str, Any] = {
        "ok": bool(local_stats.get("ok")),
        "backend": backend,
        "source": "local_pool",
        "message": ("号池为空" if not pool["account_count"] else
                    "有可用账号" if local_stats.get("ok") else "暂无可用账号"),
    }

    fail_events: list[dict[str, Any]] = []
    for e in events:
        fail_events.append(
            {
                "id": f"e{e['id']}",
                "level": e["level"],
                "message": e["message"],
                "created_at": e["created_at"],
                "source": "events",
            }
        )
    for r in fail_logs:
        fail_events.append(
            {
                "id": f"c{r['id']}",
                "level": "error",
                "message": f"{r['api_type'] or r['path']} → {r['status']}: {r['error'] or ''}",
                "created_at": r["created_at"],
                "source": "call_logs",
            }
        )
    fail_events.sort(key=lambda x: x.get("created_at") or "", reverse=True)
    fail_events = fail_events[:20]

    return {
        "ok": True,
        "range": ov_range if ov_range in RANGE_HOURS else "24h",
        "tz": "Asia/Shanghai",
        "generated_at": datetime.now(TZ).isoformat(),
        "today": today_agg,
        "cumulative": cumulative,
        "range_stats": range_agg,
        "upstream": {"health": health, "pool": pool},
        "keys": {
            "db_total": keys["total"],
            "db_enabled": keys["enabled"],
            "env_count": len(s.outbound_keys()),
        },
        "recent_failures": fail_events,
        "since": since_s,
        "today_since": today_s,
    }


@router.get("/metrics")
def metrics(request: Request):
    """Compact metrics alias for overview cards."""
    require_admin(request)
    data = overview(request, ov_range="24h")
    return {
        "ok": True,
        "today_success_rate": data["today"]["success_rate"],
        "today_total": data["today"]["total"],
        "cumulative_success_rate": data["cumulative"]["success_rate"],
        "cumulative_total": data["cumulative"]["total"],
        "keys_enabled": data["keys"]["db_enabled"],
        "upstream_ok": bool((data["upstream"]["health"] or {}).get("ok")),
        "pool_stats": (data["upstream"]["pool"] or {}).get("stats") or {},
    }


@router.get("/stats/series")
def stats_series(
    request: Request,
    ov_range: str = Query(default="24h", alias="range"),
):
    require_admin(request)
    hours = RANGE_HOURS.get(ov_range, 24)
    since = _window_start(hours)
    # bucket size
    if hours <= 6:
        bucket_min = 15
    elif hours <= 24:
        bucket_min = 60
    else:
        bucket_min = 360

    with get_db() as conn:
        rows = conn.execute(
            # Include the preceding UTC day for historical timestamps with offsets.
            "SELECT status, created_at FROM call_logs WHERE created_at >= ? AND status IS NOT NULL",
            ((since - timedelta(days=1)).strftime("%Y-%m-%d"),),
        ).fetchall()

    buckets: dict[str, dict[str, int]] = {}
    for r in rows:
        dt = _parse_created(r["created_at"] or "")
        if not dt or dt < since:
            continue
        local = dt.astimezone(TZ)
        # floor to bucket
        minutes = ((local.hour * 60 + local.minute) // bucket_min) * bucket_min
        key_dt = local.replace(hour=minutes // 60, minute=minutes % 60, second=0, microsecond=0)
        key = key_dt.isoformat()
        slot = buckets.setdefault(key, {"total": 0, "ok": 0, "fail": 0})
        slot["total"] += 1
        if _success(r["status"]):
            slot["ok"] += 1
        else:
            slot["fail"] += 1

    series = [
        {"t": k, **buckets[k], "success_rate": round(100.0 * buckets[k]["ok"] / buckets[k]["total"], 2)}
        for k in sorted(buckets)
    ]
    return {
        "ok": True,
        "range": ov_range if ov_range in RANGE_HOURS else "24h",
        "bucket_minutes": bucket_min,
        "tz": "Asia/Shanghai",
        "points": series,
    }
