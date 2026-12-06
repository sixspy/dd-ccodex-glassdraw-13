from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from backend.db.connection import UTC_FMT, fetch_all, get_connection


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime(UTC_FMT)


def record_trace_conn(
    conn,
    resource_key: str,
    winner: str,
    loser: str,
    event_type: str,
    payload: dict[str, Any] | None = None,
) -> None:
    """在调用方事务内追加一条抢位痕（与占位落账同事务提交）。"""
    conn.execute(
        "INSERT INTO mutex_events (resource_key, winner, loser, event_type, payload_json, created_at)"
        " VALUES (?,?,?,?,?,?)",
        (
            resource_key,
            winner or "",
            loser or "",
            event_type,
            json.dumps(payload or {}, ensure_ascii=False),
            _utc_now(),
        ),
    )


def record_trace(
    resource_key: str,
    winner: str,
    loser: str,
    event_type: str,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """独立事务追加抢位痕。"""
    conn = get_connection()
    try:
        record_trace_conn(conn, resource_key, winner, loser, event_type, payload)
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


def list_events(resource_key: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    """按时间正序返回抢位痕（便于审计页/冷却面板从头读起）。"""
    conn = get_connection()
    try:
        if resource_key:
            rows = fetch_all(
                conn,
                "SELECT * FROM mutex_events WHERE resource_key = ? ORDER BY id DESC LIMIT ?",
                (resource_key, limit),
            )
        else:
            rows = fetch_all(
                conn,
                "SELECT * FROM mutex_events ORDER BY id DESC LIMIT ?",
                (limit,),
            )
        rows.reverse()
        return rows
    finally:
        conn.close()
