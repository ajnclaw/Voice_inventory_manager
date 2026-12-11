# usage_tracker.py
#
# Cumulative LLM usage/cost, persisted to SQLite rather than kept in a
# process-memory counter -- "how much have we spent so far" needs to
# survive a server restart (which this project has been through many
# times in one evening alone), not reset to zero every time.

import threading
from datetime import datetime, timezone

from . import sqlite_util
from .config import PROJECT_ROOT, shop_timezone
from .db_migrate import ensure_columns

USAGE_DB = PROJECT_ROOT / "usage.db"

_schema_lock = threading.Lock()


def _connect():
    conn = sqlite_util.connect(USAGE_DB)

    try:
        with _schema_lock:
            _ensure_schema(conn)
    except BaseException:
        conn.close()
        raise

    return conn


def _ensure_schema(conn):
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS llm_calls (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL,
            component TEXT NOT NULL,
            model TEXT NOT NULL,
            prompt_tokens INTEGER,
            completion_tokens INTEGER,
            cost_usd REAL,
            created_at TEXT NOT NULL
        )
        """
    )
    # Who made the call and how long it took -- added after the table
    # held real rows; older rows read NULL ("unattributed" in the admin
    # dashboard).
    ensure_columns(
        conn,
        "llm_calls",
        {
            "user_email": "TEXT", "session_id": "TEXT", "duration_seconds": "REAL",
            "business_id": "INTEGER",
        },
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ai_daily_use (
            business_id INTEGER NOT NULL,
            day TEXT NOT NULL,
            kind TEXT NOT NULL,
            used INTEGER NOT NULL,
            PRIMARY KEY (business_id, day, kind)
        )
        """
    )


def _today():
    return datetime.now(shop_timezone()).date().isoformat()


def reserve_ai_use(business_id, kind, limit):
    """
    Counts one AI request (kind "message" or "scan") against the business's
    daily limit, and returns whether it may go ahead. Counted before the AI
    is called and in one statement, so requests arriving together can't slip
    past the limit. A limit of 0 means unlimited (still counted).
    """
    with _connect() as conn:
        changed = conn.execute(
            "INSERT INTO ai_daily_use (business_id, day, kind, used) VALUES (?, ?, ?, 1) "
            "ON CONFLICT (business_id, day, kind) DO UPDATE SET used = used + 1 "
            "WHERE ? <= 0 OR used < ?",
            (business_id, _today(), kind, limit, limit),
        ).rowcount

    return changed == 1


def ai_use_today():
    """{business_id: {"message": n, "scan": n}} for the admin dashboard."""
    used = {}

    with _connect() as conn:
        for row in conn.execute(
            "SELECT business_id, kind, used FROM ai_daily_use WHERE day = ?", (_today(),)
        ):
            used.setdefault(row["business_id"], {})[row["kind"]] = row["used"]

    return used


def record_call(
    run_id, component, model, prompt_tokens, completion_tokens, cost_usd,
    user_email=None, session_id=None, duration_seconds=None, business_id=None,
):
    with _connect() as conn:
        conn.execute(
            "INSERT INTO llm_calls "
            "(run_id, component, model, prompt_tokens, completion_tokens, cost_usd, "
            "created_at, user_email, session_id, duration_seconds, business_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run_id, component, model, prompt_tokens, completion_tokens,
                cost_usd, datetime.now(timezone.utc).isoformat(),
                user_email, session_id, duration_seconds, business_id,
            ),
        )


def totals(since_iso=None):
    with _connect() as conn:
        if since_iso:
            rows = conn.execute(
                "SELECT * FROM llm_calls WHERE created_at >= ?", (since_iso,)
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM llm_calls").fetchall()

    by_model = {}

    for row in rows:
        entry = by_model.setdefault(
            row["model"], {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0}
        )
        entry["calls"] += 1
        entry["prompt_tokens"] += row["prompt_tokens"] or 0
        entry["completion_tokens"] += row["completion_tokens"] or 0
        entry["cost_usd"] += row["cost_usd"] or 0.0

    for entry in by_model.values():
        entry["cost_usd"] = round(entry["cost_usd"], 6)

    return {
        "total_calls": len(rows),
        "total_prompt_tokens": sum(r["prompt_tokens"] or 0 for r in rows),
        "total_completion_tokens": sum(r["completion_tokens"] or 0 for r in rows),
        "total_cost_usd": round(sum(r["cost_usd"] or 0.0 for r in rows), 6),
        "by_model": by_model,
    }
