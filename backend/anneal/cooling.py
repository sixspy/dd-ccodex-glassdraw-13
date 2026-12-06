"""glassdraw-13 · 退火曲线服务 · 段间冷却座位（C2）占用写口。

正确性口径（唯一）：
  * 冷却座位是**段间冷却座位**（cooling_seats 表），与窑位占用牌
    （kiln_slots + backend.mutex.locks 的 slot 锁）是两套资源，绝不混用；
  * 正式冷却占用只有一条占位写路径 ``_occupy_seat``：座位状态、胜出申请
    台账、互斥令牌、抢位痕在**同一个 SQLite 事务**里提交（甲写法）；
  * 冲突申请在 ``BEGIN IMMEDIATE`` 串行化后读到已占座位：甲车道落
    ``conflict`` 台账并返回 COOLING_SEAT_CONFLICT，正式座位行零改；
    乙车道把落选单只写进 ``cooling_shadow_queue``（影子候冷匣），
    座位栏升正前只认胜出一路；确认腾空后 ``promote_shadow`` 在同一事务
    里原子升正，仍走 ``_occupy_seat`` 这一条写路径。

并发说明：每个调用使用独立连接；``BEGIN IMMEDIATE`` 立即取写锁，
配合 ``busy_timeout`` 让齐射请求在事务提交后依次看到最新事实。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any

from backend.audit import service as audit_svc
from backend.db.connection import UTC_FMT, fetch_all, fetch_one, get_connection

SEAT_TOKEN_PREFIX = "CC"
RESOURCE_PREFIX = "cooling:"

CODE_CONFLICT = "COOLING_SEAT_CONFLICT"
CODE_BUSY = "COOLING_SEAT_BUSY"
CODE_NOT_FOUND = "COOLING_SEAT_NOT_FOUND"
CODE_RUN_NOT_FOUND = "COOLING_RUN_NOT_FOUND"
CODE_SHADOW_NOT_FOUND = "SHADOW_NOT_FOUND"
CODE_SHADOW_NOT_WAITING = "SHADOW_NOT_WAITING"
CODE_RELEASE_DENIED = "COOLING_RELEASE_DENIED"


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime(UTC_FMT)


def _resource(seat_code: str) -> str:
    return f"{RESOURCE_PREFIX}{seat_code}"


def _token_for(seat_code: str, request_no: str) -> str:
    return f"{SEAT_TOKEN_PREFIX}-{seat_code}-{request_no}"


def _seat_from_row(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if not row:
        return None
    seat = dict(row)
    is_occupied = int(row.get("occupied") or 0) == 1 or row.get("status") == "occupied"
    seat["occupied"] = is_occupied
    # 面向页面/测试的显式别名：冷却位是否正式占用、所属炉温机次
    seat["cooling_occupied"] = is_occupied
    seat["run_id"] = row.get("occupant_run_id")
    seat.setdefault("run_code", None)
    seat.setdefault("furnace_lane", None)
    return seat


def _request_from_row(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if not row:
        return None
    req = dict(row)
    req.setdefault("run_code", None)
    req.setdefault("furnace_lane", None)
    return req


def cooling_counts() -> dict[str, int]:
    conn = get_connection()
    try:
        occupied = fetch_one(
            conn, "SELECT COUNT(*) AS c FROM cooling_seats WHERE status = 'occupied'"
        )
        total = fetch_one(conn, "SELECT COUNT(*) AS c FROM cooling_seats")
        waiting = fetch_one(
            conn, "SELECT COUNT(*) AS c FROM cooling_shadow_queue WHERE status = 'waiting'"
        )
        return {
            "cooling_occupied_count": int(occupied["c"]) if occupied else 0,
            "cooling_seat_total": int(total["c"]) if total else 0,
            "cooling_shadow_waiting": int(waiting["c"]) if waiting else 0,
        }
    finally:
        conn.close()


def list_cooling_state(seat_code: str | None = None) -> dict[str, Any]:
    """退火曲线页/总览看板共用的冷却位事实投影（服务端单一事实源）。"""
    conn = get_connection()
    try:
        seats = fetch_all(
            conn,
            "SELECT cs.*, fr.run_code, fr.furnace_lane"
            " FROM cooling_seats cs"
            " LEFT JOIN furnace_runs fr ON fr.id = cs.occupant_run_id"
            " ORDER BY cs.seat_code",
        )
        requests = fetch_all(
            conn,
            "SELECT cr.*, fr.run_code, fr.furnace_lane"
            " FROM cooling_requests cr"
            " LEFT JOIN furnace_runs fr ON fr.id = cr.run_id"
            " ORDER BY cr.id DESC LIMIT 200",
        )
        shadow = fetch_all(
            conn,
            "SELECT q.*, fr.run_code, fr.furnace_lane"
            " FROM cooling_shadow_queue q"
            " LEFT JOIN furnace_runs fr ON fr.id = q.run_id"
            " WHERE q.status = 'waiting' ORDER BY q.position, q.id",
        )
        events = fetch_all(
            conn,
            "SELECT * FROM mutex_events WHERE resource_key LIKE 'cooling:%' ORDER BY id DESC LIMIT 100",
        )
        events.reverse()

        seat_dicts = [_seat_from_row(s) for s in seats]
        c2 = next((s for s in seat_dicts if s["seat_code"] == "C2"), None)
        counts = cooling_counts()  # 独立连接；此处仅取计数，避免同连接嵌套
        return {
            "seats": seat_dicts,
            "requests": [_request_from_row(r) for r in requests],
            "shadow_queue": [_request_from_row(q) for q in shadow],
            "events": events,
            "c2": c2,
            **counts,
            "requested_seat": seat_code,
        }
    finally:
        conn.close()


def _next_shadow_position(conn, seat_code: str) -> int:
    row = fetch_one(
        conn,
        "SELECT COALESCE(MAX(position), 0) + 1 AS p FROM cooling_shadow_queue"
        " WHERE seat_code = ? AND status = 'waiting'",
        (seat_code,),
    )
    return int(row["p"]) if row else 1


def _apply_seat_occupation(
    conn,
    seat: dict[str, Any],
    *,
    request_no: str,
    run_id: int | None,
    applicant: str,
    now: str,
    event_type: str = "cooling_acquired",
) -> str:
    """唯一的正式冷却占位写路径：更新座位落账 + 写互斥令牌 + 抢位痕（同事务）。

    申请台账（cooling_requests）由调用方按「新申请 INSERT / 影子升正 UPDATE」
    分别落账；但对 cooling_seats 的正式占用写只允许经过本函数。
    """
    token = _token_for(seat["seat_code"], request_no)
    conn.execute(
        "UPDATE cooling_seats SET status = 'occupied', occupied = 1,"
        " occupant_request_no = ?, occupant_run_id = ?, lock_token = ?, lock_owner = ?,"
        " acquired_at = ?, released_at = NULL WHERE id = ?",
        (request_no, run_id, token, applicant or request_no, now, seat["id"]),
    )
    audit_svc.record_trace_conn(
        conn,
        _resource(seat["seat_code"]),
        request_no,
        "",
        event_type,
        {"seat": seat["seat_code"], "token": token, "run_id": run_id},
    )
    return token


def claim_cooling_seat(
    *,
    request_no: str,
    seat_code: str = "C2",
    run_id: int,
    applicant: str = "",
    lane_mode: str = "jia",
) -> dict[str, Any]:
    """申请冷却座位（甲车道事务抢位；lane_mode='yi' 时落选进影子候冷匣）。"""
    request_no = str(request_no).strip()
    seat_code = str(seat_code).strip()
    applicant = str(applicant or "").strip()
    conn = get_connection()
    try:
        conn.execute("PRAGMA busy_timeout = 10000")
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                return {
                    "ok": False,
                    "code": CODE_CONFLICT,
                    "reason": "冷却位争用繁忙，事务序列化失败，请凭申请单号重试",
                    "seat_code": seat_code,
                }
            raise

        seat = fetch_one(conn, "SELECT * FROM cooling_seats WHERE seat_code = ?", (seat_code,))
        if not seat:
            conn.rollback()
            return {"ok": False, "code": CODE_NOT_FOUND, "reason": f"冷却座位 {seat_code} 不存在"}

        run = fetch_one(conn, "SELECT * FROM furnace_runs WHERE id = ?", (run_id,)) if run_id else None
        if not run:
            conn.rollback()
            return {
                "ok": False,
                "code": CODE_RUN_NOT_FOUND,
                "reason": f"冷却申请须核对所属炉温机次，机次 {run_id} 不存在",
            }

        now = _utc_now()

        # 申请单号幂等重放：工控屏双闪重试同一单号时返回既有裁决
        existing = fetch_one(
            conn, "SELECT * FROM cooling_requests WHERE request_no = ?", (request_no,)
        )
        if existing:
            conn.commit()
            return _replay_existing(existing, seat, run)

        if seat["status"] == "occupied":
            winner_no = seat["occupant_request_no"]
            if lane_mode == "yi":
                position = _next_shadow_position(conn, seat_code)
                conn.execute(
                    "INSERT INTO cooling_requests"
                    " (request_no, seat_code, run_id, applicant, lane_mode, status, token, position,"
                    " created_at, decided_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (request_no, seat_code, run_id, applicant, "yi", "shadow", None, position, now, now),
                )
                conn.execute(
                    "INSERT INTO cooling_shadow_queue"
                    " (request_no, seat_code, run_id, applicant, position, status, created_at)"
                    " VALUES (?,?,?,?,?,?,?)",
                    (request_no, seat_code, run_id, applicant, position, "waiting", now),
                )
                audit_svc.record_trace_conn(
                    conn, _resource(seat_code), winner_no or "", request_no,
                    "cooling_shadowed",
                    {"seat": seat_code, "position": position, "lane": "yi"},
                )
                conn.commit()
                req = fetch_one(conn, "SELECT * FROM cooling_requests WHERE request_no = ?", (request_no,))
                queue = fetch_one(conn, "SELECT * FROM cooling_shadow_queue WHERE request_no = ?", (request_no,))
                return {
                    "ok": True,
                    "lane": "yi",
                    "status": "shadow",
                    "queued": True,
                    "position": position,
                    "request": _request_from_row(req),
                    "queue": queue,
                    "seat": _seat_from_row(
                        fetch_one(
                            conn,
                            "SELECT cs.*, fr.run_code, fr.furnace_lane FROM cooling_seats cs"
                            " LEFT JOIN furnace_runs fr ON fr.id = cs.occupant_run_id WHERE cs.id = ?",
                            (seat["id"],),
                        )
                    ),
                    "winner_request_no": winner_no,
                }

            # 甲写法：冲突申请提交失败；本事务只落落选台账与审计痕，座位行零改
            conn.execute(
                "INSERT INTO cooling_requests"
                " (request_no, seat_code, run_id, applicant, lane_mode, status, token, position,"
                " created_at, decided_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (request_no, seat_code, run_id, applicant, "jia", "conflict", None, 0, now, now),
            )
            audit_svc.record_trace_conn(
                conn, _resource(seat_code), winner_no or "", request_no,
                "cooling_conflict", {"seat": seat_code, "lane": "jia"},
            )
            conn.commit()
            req = fetch_one(conn, "SELECT * FROM cooling_requests WHERE request_no = ?", (request_no,))
            return {
                "ok": False,
                "code": CODE_CONFLICT,
                "reason": f"冷却座位 {seat_code} 已被申请单 {winner_no} 占用，工控屏双闪以事务胜出者为准",
                "winner_request_no": winner_no,
                "request": _request_from_row(req),
                "seat": _seat_from_row(
                    fetch_one(
                        conn,
                        "SELECT cs.*, fr.run_code, fr.furnace_lane FROM cooling_seats cs"
                        " LEFT JOIN furnace_runs fr ON fr.id = cs.occupant_run_id WHERE cs.id = ?",
                        (seat["id"],),
                    )
                ),
            }

        # 空闲座位：唯一占位写路径在同一事务内完成（座位+令牌+痕），
        # 新申请台账随事务 INSERT。
        token = _apply_seat_occupation(
            conn, seat,
            request_no=request_no, run_id=run_id, applicant=applicant, now=now,
        )
        conn.execute(
            "INSERT INTO cooling_requests"
            " (request_no, seat_code, run_id, applicant, lane_mode, status, token, position,"
            " created_at, decided_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (request_no, seat_code, run_id, applicant, lane_mode, "won", token, 0, now, now),
        )
        conn.commit()

        seat_row = fetch_one(
            conn,
            "SELECT cs.*, fr.run_code, fr.furnace_lane FROM cooling_seats cs"
            " LEFT JOIN furnace_runs fr ON fr.id = cs.occupant_run_id WHERE cs.id = ?",
            (seat["id"],),
        )
        req = fetch_one(conn, "SELECT * FROM cooling_requests WHERE request_no = ?", (request_no,))
        return {
            "ok": True,
            "lane": lane_mode,
            "status": "won",
            "token": token,
            "request": _request_from_row(req),
            "seat": _seat_from_row(seat_row),
        }
    except sqlite3.IntegrityError as exc:
        conn.rollback()
        # 并发下唯一约束撞车（理论上 BEGIN IMMEDIATE 已串行化，这里兜底）
        return {
            "ok": False,
            "code": CODE_CONFLICT,
            "reason": f"冷却位申请唯一约束冲突: {exc}",
            "seat_code": seat_code,
        }
    except sqlite3.Error as exc:
        conn.rollback()
        return {"ok": False, "code": "COOLING_DB_ERROR", "reason": f"冷却位事务失败: {exc}"}
    finally:
        conn.close()


def shadow_claim_cooling_seat(**kwargs: Any) -> dict[str, Any]:
    """乙车道申请入口：落选者进影子候冷匣。"""
    kwargs["lane_mode"] = "yi"
    return claim_cooling_seat(**kwargs)


def promote_shadow(queue_id: int) -> dict[str, Any]:
    """影子候冷记录确认后原子升正：仍走唯一占位写路径。"""
    conn = get_connection()
    try:
        conn.execute("PRAGMA busy_timeout = 10000")
        conn.execute("BEGIN IMMEDIATE")
        queue = fetch_one(conn, "SELECT * FROM cooling_shadow_queue WHERE id = ?", (queue_id,))
        if not queue:
            conn.rollback()
            return {"ok": False, "code": CODE_SHADOW_NOT_FOUND, "reason": f"候冷匣记录 {queue_id} 不存在"}
        if queue["status"] != "waiting":
            conn.rollback()
            return {
                "ok": False,
                "code": CODE_SHADOW_NOT_WAITING,
                "reason": f"候冷记录 {queue['request_no']} 状态为 {queue['status']}，不可升正",
            }
        seat = fetch_one(conn, "SELECT * FROM cooling_seats WHERE seat_code = ?", (queue["seat_code"],))
        if not seat:
            conn.rollback()
            return {"ok": False, "code": CODE_NOT_FOUND, "reason": f"冷却座位 {queue['seat_code']} 不存在"}
        if seat["status"] == "occupied":
            # 座位栏仍只认胜出一路：占座中禁止升正，事务只读回滚，零改写
            conn.rollback()
            return {
                "ok": False,
                "code": CODE_BUSY,
                "reason": f"冷却座位 {queue['seat_code']} 仍被申请单 {seat['occupant_request_no']} 占用，确认腾空后才能升正",
                "winner_request_no": seat["occupant_request_no"],
            }

        now = _utc_now()
        request_no = queue["request_no"]
        # 升正仍走唯一座位占位写路径；台账是既有 shadow 行，只 UPDATE 不 INSERT。
        token = _apply_seat_occupation(
            conn, seat,
            request_no=request_no, run_id=queue["run_id"],
            applicant=queue.get("applicant") or "",
            now=now, event_type="cooling_promoted",
        )
        conn.execute(
            "UPDATE cooling_requests SET status = 'promoted', token = ?, decided_at = ?"
            " WHERE request_no = ?",
            (token, now, request_no),
        )
        conn.execute(
            "UPDATE cooling_shadow_queue SET status = 'promoted', promoted_at = ? WHERE id = ?",
            (now, queue_id),
        )
        conn.commit()

        seat_row = fetch_one(
            conn,
            "SELECT cs.*, fr.run_code, fr.furnace_lane FROM cooling_seats cs"
            " LEFT JOIN furnace_runs fr ON fr.id = cs.occupant_run_id WHERE cs.id = ?",
            (seat["id"],),
        )
        req = fetch_one(conn, "SELECT * FROM cooling_requests WHERE request_no = ?", (request_no,))
        return {
            "ok": True,
            "status": "promoted",
            "token": token,
            "request": _request_from_row(req),
            "queue_id": queue_id,
            "seat": _seat_from_row(seat_row),
        }
    except sqlite3.Error as exc:
        conn.rollback()
        return {"ok": False, "code": "COOLING_DB_ERROR", "reason": f"升正事务失败: {exc}"}
    finally:
        conn.close()


def release_cooling_seat(seat_code: str, request_no: str | None = None) -> dict[str, Any]:
    """释放正式冷却占用（工控屏确认座位腾空 / 周转）。"""
    seat_code = str(seat_code).strip()
    conn = get_connection()
    try:
        conn.execute("PRAGMA busy_timeout = 10000")
        conn.execute("BEGIN IMMEDIATE")
        seat = fetch_one(conn, "SELECT * FROM cooling_seats WHERE seat_code = ?", (seat_code,))
        if not seat:
            conn.rollback()
            return {"ok": False, "code": CODE_NOT_FOUND, "reason": f"冷却座位 {seat_code} 不存在"}
        if seat["status"] != "occupied":
            conn.commit()
            return {"ok": True, "seat_code": seat_code, "status": "free", "replayed": True}
        if request_no and seat.get("occupant_request_no") != request_no:
            conn.rollback()
            return {
                "ok": False,
                "code": CODE_RELEASE_DENIED,
                "reason": f"只有当前胜出申请单 {seat['occupant_request_no']} 可释放 {seat_code}",
                "winner_request_no": seat["occupant_request_no"],
            }
        now = _utc_now()
        winner = seat.get("occupant_request_no") or ""
        conn.execute(
            "UPDATE cooling_seats SET status = 'free', occupied = 0, occupant_request_no = NULL,"
            " occupant_run_id = NULL, lock_token = NULL, lock_owner = NULL, acquired_at = NULL,"
            " released_at = ? WHERE id = ?",
            (now, seat["id"]),
        )
        audit_svc.record_trace_conn(
            conn, _resource(seat_code), winner, "", "cooling_released",
            {"seat": seat_code, "request_no": winner},
        )
        conn.commit()
        return {"ok": True, "seat_code": seat_code, "status": "free", "released_by": winner}
    except sqlite3.Error as exc:
        conn.rollback()
        return {"ok": False, "code": "COOLING_DB_ERROR", "reason": f"释放事务失败: {exc}"}
    finally:
        conn.close()


def _replay_existing(
    existing: dict[str, Any], seat: dict[str, Any], run: dict[str, Any] | None
) -> dict[str, Any]:
    """同一申请单号重放：按台账历史裁决返回，不产生第二条写路径。"""
    status = existing["status"]
    seat_proj = _seat_from_row(seat)
    if status == "won" or status == "promoted":
        return {
            "ok": True,
            "lane": existing.get("lane_mode", "jia"),
            "status": "won" if status == "won" else "promoted",
            "token": existing.get("token"),
            "request": _request_from_row(existing),
            "seat": seat_proj,
            "replayed": True,
        }
    if status == "shadow":
        queue = None
        conn = get_connection()
        try:
            queue = fetch_one(
                conn, "SELECT * FROM cooling_shadow_queue WHERE request_no = ?",
                (existing["request_no"],),
            )
        finally:
            conn.close()
        return {
            "ok": True,
            "lane": "yi",
            "status": "shadow",
            "queued": True,
            "position": existing.get("position") or (queue["position"] if queue else 1),
            "request": _request_from_row(existing),
            "queue": queue,
            "seat": seat_proj,
            "replayed": True,
            "winner_request_no": seat.get("occupant_request_no"),
        }
    # conflict
    return {
        "ok": False,
        "code": CODE_CONFLICT,
        "reason": f"冷却座位 {seat['seat_code']} 已被申请单 {seat.get('occupant_request_no')} 占用",
        "winner_request_no": seat.get("occupant_request_no"),
        "request": _request_from_row(existing),
        "seat": seat_proj,
        "replayed": True,
    }
