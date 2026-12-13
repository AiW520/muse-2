"""Durable reservations for asynchronous media and streamed chat."""
import json
import logging
import time

from fastapi import HTTPException

from app.db import begin_write, get_db, lock_row_sql

logger = logging.getLogger(__name__)
OPEN = "state IN ('reserved','unknown')"


def pending(conn, key_id, day):
    return conn.execute(
        "SELECT COUNT(*) AS held, COUNT(CASE WHEN accounting_day=? THEN 1 END) AS today "
        f"FROM usage_reservations WHERE key_id=? AND {OPEN}", (day, key_id),
    ).fetchone()


def guard_adjustment(conn, key_id, action):
    """Serialize administrative mutations with admissions, including after opt-out."""
    begin_write(conn)
    row = conn.execute(lock_row_sql(
        "SELECT quota_used,daily_used,daily_reset_on FROM api_keys WHERE id=? AND kind='user'"
    ), (key_id,)).fetchone()
    if not row:
        return
    if conn.execute(f"SELECT 1 FROM usage_reservations WHERE key_id=? AND {OPEN} LIMIT 1",
                    (key_id,)).fetchone():
        raise HTTPException(409, detail={"error": "存在预占或待核实用量，暂不能重置或删除"})
    conn.execute("INSERT INTO audit_logs(actor,action,object_id,detail) VALUES(?,?,?,?)",
                 ("admin", action, str(key_id), json.dumps(dict(row))))


def reserve(conn, key_row, model, operation_id, kind):
    from app import api_keys

    day = api_keys.lock_for_admission(conn, key_row["id"], key_row["token_hash"], model)
    now = int(time.time())
    conn.execute(
        """INSERT INTO usage_reservations
           (operation_id,key_id,kind,accounting_day,state,created_at,updated_at)
           VALUES(?,?,?,?,'reserved',?,?)""",
        (operation_id, key_row["id"], kind, day, now, now),
    )
    conn.execute("UPDATE api_keys SET last_used_at=CURRENT_TIMESTAMP WHERE id=?", (key_row["id"],))


def transition(conn, operation_id, outcome, reason, *, manual=False):
    """The conditional state change, charge and stream log commit together."""
    if outcome not in ("settled", "released", "unknown"):
        raise ValueError("invalid usage outcome")
    prior = "unknown" if manual else "reserved"
    row = conn.execute(
        """UPDATE usage_reservations SET state=?,updated_at=?,reason=?
           WHERE operation_id=? AND state=? RETURNING key_id,accounting_day,kind""",
        (outcome, int(time.time()), reason, operation_id, prior),
    ).fetchone()
    if not row:
        return False  # Legacy request, duplicate callback or already resolved.
    if outcome == "settled":
        from app.api_keys import _today

        today = _today()
        # Another admission may advance the day while this UPDATE waits for
        # the key lock. Never move its counter back or erase newer usage.
        increment = int(row["accounting_day"] == today)
        updated = conn.execute(
            """UPDATE api_keys SET quota_used=quota_used+1,
               daily_used=CASE
                 WHEN daily_reset_on > ? THEN daily_used
                 WHEN daily_reset_on = ? THEN daily_used + ?
                 ELSE ?
               END,
               daily_reset_on=CASE WHEN daily_reset_on > ? THEN daily_reset_on ELSE ? END,
               updated_at=CURRENT_TIMESTAMP WHERE id=?""",
            (today, today, increment, increment, today, today, row["key_id"]),
        )
        if updated.rowcount != 1:
            raise RuntimeError("无法定位预占对应的 Key")
    elif outcome == "unknown":
        logger.warning("用量待核实 operation=%s key_id=%s", operation_id, row["key_id"])
    if row["kind"] == "stream":
        from app.call_log import finish_task_log
        status = {"settled": 200, "released": 502, "unknown": 503}[outcome]
        finish_task_log(operation_id, status=status, error="" if status == 200 else reason,
                        connection=conn)
    return True


def failure_outcome(exc):
    # A timeout after dispatch does not prove the upstream declined the work.
    from app.muse_engine.engine import GenerationOutcomeUnknown

    if isinstance(exc, (TimeoutError, ConnectionError, GenerationOutcomeUnknown)):
        return "unknown"
    if getattr(exc, "status_code", None) in (408, 504):
        return "unknown"
    return "released"


def finish_stream(operation_id, outcome, reason):
    if not operation_id:
        return
    with get_db() as conn:
        transition(conn, operation_id, outcome, reason)


def mark_unknown(operation_id, reason):
    """Keep a reservation visible when its normal terminal transaction fails.

    This deliberately does not update task state or call logs. Those writes may
    be the reason the original transaction failed, and the admin reconciliation
    queue only depends on the reservation row.
    """
    if not operation_id:
        return False
    try:
        with get_db() as conn:
            row = conn.execute(
                """UPDATE usage_reservations SET state='unknown',updated_at=?,reason=?
                   WHERE operation_id=? AND state='reserved' RETURNING key_id""",
                (int(time.time()), reason[:300], operation_id),
            ).fetchone()
        if row:
            logger.warning("用量待核实 operation=%s key_id=%s reason=%s", operation_id, row[0], reason)
            return True
        return False
    except Exception:
        # Keep the original reserved row. Startup recovery will flag it if the
        # database becomes available again.
        logger.exception("无法标记待核实用量 operation=%s", operation_id)
        return False


def recover_streams():
    with get_db() as conn:
        begin_write(conn)
        rows = conn.execute(
            "SELECT operation_id FROM usage_reservations WHERE state='reserved' AND kind='stream'"
        ).fetchall()
        for row in rows:
            transition(conn, row[0], "unknown", "stream_interrupted")


def resolve(operation_id, outcome, actor, note):
    if outcome not in ("settled", "released") or not note.strip():
        raise HTTPException(400, detail={"error": "请填写核实依据并选择结算或释放"})
    with get_db() as conn:
        if not transition(conn, operation_id, outcome, "manual_" + outcome, manual=True):
            raise HTTPException(409, detail={"error": "仅可处理待核实记录，请刷新"})
        conn.execute("INSERT INTO audit_logs(actor,action,object_id,detail) VALUES(?,?,?,?)",
                     (actor, "usage." + outcome, operation_id, json.dumps({"note": note})))


def start_stream(on_create, operation_id):
    with get_db() as conn:
        begin_write(conn)
        on_create(conn, operation_id)
