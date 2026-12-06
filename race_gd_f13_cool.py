#!/usr/bin/env python3
"""glassdraw-13 · race_gd_f13_cool.py

退火台工控屏双闪：两张冷却位申请单（GD-F13-SCREEN-01 / 02）同时指向
段间冷却座位 C2。本脚本起真实 uvicorn 服务，用两个线程在同一屏障后
并发发出 HTTP 申请，验证「冷却座位 C2 只能坐一人」：

  - jia（默认，甲写法）：一路 200 won 拿到 C2，另一路必须 409 冲突失败；
  - yi（--lane yi，乙写法）：一路 200 won，另一路 200 shadow 进影子候冷匣；
  - 两种车道下，cooling_seats 中 C2 正式占用都恰好一条、冷位计数恒为 1，
    且 C2 不得出现在窑位占用牌 kiln_slots 中（两套资源不得混用）。

工控屏双闪时以数据库事务胜出者为准。自检全部通过打印 RACE_GD_F13_OK 并
退出 0；任一 invariant 破坏打印 RACE_GD_F13_FAIL 并退出 1。

用法：
  python race_gd_f13_cool.py                 # 甲车道，自带 data/race_gd_f13_cool.db
  python race_gd_f13_cool.py --lane yi
  python race_gd_f13_cool.py --db /tmp/x.db --port 13419
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="glassdraw-13 并发双请求抢冷却位 C2")
    p.add_argument("--db", default=str(ROOT / "data" / "race_gd_f13_cool.db"))
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=13419)
    p.add_argument("--lane", choices=["jia", "yi"], default="jia")
    p.add_argument("--run-id", type=int, default=1)
    return p.parse_args()


def pick_free_port(host: str, preferred: int) -> int:
    import socket

    for port in (preferred, 0):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind((host, port))
            return sock.getsockname()[1]
        except OSError:
            continue
        finally:
            sock.close()
    raise RuntimeError("找不到可用端口")


def wait_health(base: str, timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(base + "/api/health", timeout=2) as resp:
                if resp.status == 200:
                    return
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(0.15)
    raise RuntimeError(f"服务未就绪: {last}")


def http_request(method: str, url: str, token: str | None = None, payload: dict | None = None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8")
            try:
                return resp.status, json.loads(raw)
            except json.JSONDecodeError:
                return resp.status, {"raw": raw}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"raw": raw}


def raw_checks(db_path: Path) -> dict:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        c2 = [dict(r) for r in conn.execute("SELECT * FROM cooling_seats WHERE seat_code='C2'")]
        won = [dict(r) for r in conn.execute("SELECT request_no,status FROM cooling_requests WHERE seat_code='C2' ORDER BY id")]
        queue = [dict(r) for r in conn.execute("SELECT request_no,status FROM cooling_shadow_queue")]
        kiln_c2 = [dict(r) for r in conn.execute("SELECT slot_code FROM kiln_slots WHERE slot_code='C2'")]
        traces = [dict(r) for r in conn.execute(
            "SELECT event_type,winner,loser FROM mutex_events WHERE resource_key='cooling:C2' ORDER BY id"
        )]
        slot_key = [dict(r) for r in conn.execute("SELECT id FROM mutex_events WHERE resource_key='slot:C2'")]
        return {"c2": c2, "requests": won, "queue": queue, "kiln_c2": kiln_c2,
                "traces": traces, "slot_c2_events": slot_key}
    finally:
        conn.close()


def main() -> int:
    args = parse_args()

    # 必须在 import backend 之前定好库路径，保证脚本独立运行时用专用库
    db_path = Path(args.db)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()
    os.environ["GLASSDRAW_DB"] = str(db_path)
    sys.path.insert(0, str(ROOT))

    import uvicorn  # noqa: E402
    from backend.db.connection import init_database  # noqa: E402
    from backend.main import app  # noqa: E402

    init_database(force_seed=True)

    port = pick_free_port(args.host, args.port)
    base = f"http://{args.host}:{port}"

    config = uvicorn.Config(app, host=args.host, port=port, log_level="warning", lifespan="off")
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None  # 服务跑在后台线程，不能装信号处理器
    server_thread = threading.Thread(target=server.run, name="gd-f13-uvicorn", daemon=True)
    server_thread.start()
    try:
        wait_health(base)

        status, login_body = http_request(
            "POST", base + "/api/v1/auth/login",
            payload={"username": "op01", "password": "op01"},
        )
        if status != 200 or not login_body.get("token"):
            print(f"[race] 登录失败: {status} {login_body}")
            return 2
        token = login_body["token"]

        endpoint = "/api/v1/anneal/cooling/shadow-claims" if args.lane == "yi" else "/api/v1/anneal/cooling/claims"
        order_a = "GD-F13-SCREEN-01"
        order_b = "GD-F13-SCREEN-02"
        barrier = threading.Barrier(2)
        results: dict[str, tuple[int, dict]] = {}
        errors: list[Exception] = []

        def fire(tag: str, order_no: str) -> None:
            try:
                barrier.wait(timeout=10)
                st, body = http_request(
                    "POST", base + endpoint, token=token,
                    payload={"request_no": order_no, "seat_code": "C2", "run_id": args.run_id},
                )
                results[tag] = (st, body)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        t_a = threading.Thread(target=fire, args=("A", order_a), name="screen-order-A")
        t_b = threading.Thread(target=fire, args=("B", order_b), name="screen-order-B")
        t_a.start(); t_b.start(); t_a.join(timeout=30); t_b.join(timeout=30)

        if errors or len(results) != 2:
            print(f"[race] 齐射异常: errors={errors} results={results}")
            print("RACE_GD_F13_FAIL")
            return 1

        (st_a, body_a), (st_b, body_b) = results["A"], results["B"]
        print("=" * 72)
        print(f"glassdraw-13 冷却位 C2 并发抢位 · 车道={args.lane} · db={db_path}")
        print("-" * 72)
        print(f"申请单 A {order_a}: HTTP {st_a}  body={json.dumps(body_a, ensure_ascii=False)[:500]}")
        print(f"申请单 B {order_b}: HTTP {st_b}  body={json.dumps(body_b, ensure_ascii=False)[:500]}")

        st_state, state = http_request("GET", base + "/api/v1/anneal/cooling/state", token=token)
        st_stats, stats = http_request("GET", base + "/api/v1/anneal/stats", token=token)
        st_audit, audit = http_request(
            "GET", base + "/api/v1/audit/events?resource_key=cooling:C2&limit=50", token=token
        )
        print("-" * 72)
        print(f"状态口 HTTP {st_state}: C2={json.dumps(state.get('c2'), ensure_ascii=False)[:400]}")
        print(f"统计口 HTTP {st_stats}: cooling_occupied_count={stats.get('cooling_occupied_count')} "
              f"cooling_shadow_waiting={stats.get('cooling_shadow_waiting')}")
        print(f"审计口 HTTP {st_audit}: {len(audit.get('items', []))} 条抢位痕")
        for ev in audit.get("items", []):
            print(f"  - {ev.get('event_type')}: winner={ev.get('winner') or '—'} loser={ev.get('loser') or '—'}")

        checks = raw_checks(db_path)
        print("-" * 72)
        print(f"库内 cooling_seats.C2: {json.dumps(checks['c2'], ensure_ascii=False)[:400]}")
        print(f"申请台账: {[(r['request_no'], r['status']) for r in checks['requests']]}")
        print(f"影子候冷匣: {[(r['request_no'], r['status']) for r in checks['queue']]}")
        print(f"窑位表误写 C2 行数: {len(checks['kiln_c2'])}; slot:C2 窑位键事件数: {len(checks['slot_c2_events'])}")
        print("=" * 72)

        # ---- invariant 判定 ----
        failures: list[str] = []
        won_responses = [b for st, b in results.values() if st == 200 and b.get("status") == "won"]
        if len(won_responses) != 1:
            failures.append(f"必须恰好一路 won，实际 won 响应 {len(won_responses)} 个: {list(results.values())}")
        winner_no = won_responses[0]["request"]["request_no"] if won_responses else None

        if args.lane == "jia":
            conflict_responses = [(st, b) for st, b in results.values() if st == 409]
            if len(conflict_responses) != 1:
                failures.append(f"甲车道必须恰好一路 409 冲突失败，实际状态码: {[st for st, _ in results.values()]}")
            else:
                detail = conflict_responses[0][1].get("detail", {})
                if detail.get("code") != "COOLING_SEAT_CONFLICT":
                    failures.append(f"冲突响应码错误: {detail.get('code')}")
                if detail.get("winner_request_no") != winner_no:
                    failures.append("冲突响应指认的胜出者与实际胜出响应不一致")
        else:
            shadow_responses = [b for st, b in results.values() if st == 200 and b.get("status") == "shadow"]
            if len(shadow_responses) != 1:
                failures.append(f"乙车道必须恰好一路 shadow 入匣，实际: {[b.get('status') for _, b in results.values()]}")
            if len(checks["queue"]) != 1 or checks["queue"][0]["status"] != "waiting":
                failures.append("影子候冷匣必须恰好一条 waiting 记录")

        c2_rows = checks["c2"]
        if len(c2_rows) != 1:
            failures.append(f"cooling_seats 中 C2 必须只有一行，实际 {len(c2_rows)}")
        else:
            c2 = c2_rows[0]
            if c2["status"] != "occupied":
                failures.append(f"C2 状态应为 occupied，实际 {c2['status']}")
            if c2["occupant_request_no"] != winner_no:
                failures.append(f"C2 占座单号 {c2['occupant_request_no']} 与事务胜出者 {winner_no} 不一致")
            if c2["lock_token"] != f"CC-C2-{winner_no}":
                failures.append("C2 互斥令牌与胜出落账不是同一事务产物")

        if state.get("cooling_occupied_count") != 1:
            failures.append(f"状态口冷位计数必须为 1，实际 {state.get('cooling_occupied_count')}")
        if stats.get("cooling_occupied_count") != 1:
            failures.append(f"统计口冷位计数必须为 1，实际 {stats.get('cooling_occupied_count')}")
        won_rows = [r for r in checks["requests"] if r["status"] == "won"]
        if len(won_rows) != 1:
            failures.append(f"申请台账 won 必须恰好一条，实际 {len(won_rows)}")
        if checks["kiln_c2"]:
            failures.append("C2 被误写进窑位占用牌 kiln_slots（冷却位/窑位牌混用）")
        if checks["slot_c2_events"]:
            failures.append("出现 slot:C2 窑位锁资源键（冷却抢位误用窑位锁路径）")
        if not any(e["event_type"] == "cooling_acquired" and e["winner"] == winner_no for e in checks["traces"]):
            failures.append("编年审计缺少 cooling_acquired 胜出痕")
        if args.lane == "jia" and not any(e["event_type"] == "cooling_conflict" for e in checks["traces"]):
            failures.append("编年审计缺少 cooling_conflict 落选痕")
        if args.lane == "yi" and not any(e["event_type"] == "cooling_shadowed" for e in checks["traces"]):
            failures.append("编年审计缺少 cooling_shadowed 影子痕")

        if failures:
            for f in failures:
                print(f"[race][FAIL] {f}")
            print("RACE_GD_F13_FAIL")
            return 1
        print(f"[race] 事务胜出者 = {winner_no}；C2 仅坐一人，第二张申请单未占上。")
        print("RACE_GD_F13_OK")
        return 0
    finally:
        server.should_exit = True
        server_thread.join(timeout=8)


if __name__ == "__main__":
    raise SystemExit(main())
