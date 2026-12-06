"""glassdraw-13 · 失败测甲：冷却座位落账与互斥令牌必须捆进同一数据库事务。

主链路「双请求抢冷却位占用」，座位 C2 是**段间冷却座位**，与窑位占用牌
（kiln_slots + /mutex/slot）是两套资源，只允许一条正式占位写路径。

本文件在实现前运行应全红：
  1. 退火曲线服务没有冷却位写口（404 / 模块不存在）；
  2. 两张申请单先后抢 C2 时，甲事务写法必须让冲突申请提交失败、
     正式冷却占用零改（C2 仅一条 occupied、一个令牌、一个胜出单号）；
  3. 冷却写口不得双写冷却占用，也不得误写窑位占用牌；
  4. 总览冷位计数、编年审计抢位痕、所属机次核对均要有据可查。
"""
from __future__ import annotations

import threading

import pytest

from conftest import auth_headers, login_token, raw_sqlite, run_page_render  # noqa: E402

SEAT = "C2"
RUN_ID = 1  # 种子机次 FR-20260403-0001（一号线，在运）
REQ_A = "GD-F13-JIA-A"
REQ_B = "GD-F13-JIA-B"


def _claim(client, token, request_no: str, run_id: int = RUN_ID, lane: str = "jia"):
    path = "/api/v1/anneal/cooling/shadow-claims" if lane == "yi" else "/api/v1/anneal/cooling/claims"
    return client.post(
        path,
        headers=auth_headers(token),
        json={"request_no": request_no, "seat_code": SEAT, "run_id": run_id},
    )


def test_jia_cooling_state_endpoint_exposes_c2_free(gd_db, gd_client):
    """退火曲线服务必须提供冷却座位状态口，且种子里 C2 初始空闲。"""
    token = login_token(gd_client)
    r = gd_client.get("/api/v1/anneal/cooling/state", headers=auth_headers(token))
    assert r.status_code == 200, f"冷却状态口缺失: {r.status_code} {r.text}"
    body = r.json()
    codes = [s["seat_code"] for s in body["seats"]]
    assert SEAT in codes, f"冷却座位清单缺少 {SEAT}: {codes}"
    c2 = next(s for s in body["seats"] if s["seat_code"] == SEAT)
    assert c2["status"] == "free" and c2["occupied"] is False
    assert body["cooling_occupied_count"] == 0


def test_jia_two_sequential_claims_one_winner_one_conflict(gd_db, gd_client):
    """甲写法核心口径：第一张正式落账，第二张事务冲突提交失败。"""
    token = login_token(gd_client)

    r1 = _claim(gd_client, token, REQ_A)
    assert r1.status_code == 200, f"首张申请应胜出: {r1.status_code} {r1.text}"
    b1 = r1.json()
    assert b1["ok"] is True and b1["status"] == "won"
    assert b1["seat"]["seat_code"] == SEAT
    assert b1["seat"]["occupant_request_no"] == REQ_A
    assert b1["token"], "胜出方必须拿到与落账同事务的互斥令牌"

    r2 = _claim(gd_client, token, REQ_B)
    assert r2.status_code == 409, f"冲突申请必须提交失败(409)，实际 {r2.status_code}: {r2.text}"
    detail = r2.json()["detail"]
    assert detail["code"] == "COOLING_SEAT_CONFLICT"
    assert detail["winner_request_no"] == REQ_A
    # 失败响应不得回带“我也占上了”的成功体
    assert not detail.get("ok") or detail.get("ok") is False


def test_jia_conflict_leaves_official_occupation_unchanged(gd_db, gd_client):
    """冲突后正式冷却占用零改：C2 只有一条占用、一个令牌、一个胜出单号。"""
    token = login_token(gd_client)
    assert _claim(gd_client, token, REQ_A).status_code == 200
    assert _claim(gd_client, token, REQ_B).status_code == 409

    seats = raw_sqlite(gd_db, "SELECT * FROM cooling_seats WHERE seat_code=?", (SEAT,))
    assert len(seats) == 1, "C2 冷却座位主数据必须只有一行"
    c2 = seats[0]
    assert c2["status"] == "occupied"
    assert c2["occupant_request_no"] == REQ_A
    assert c2["lock_token"] and c2["lock_owner"]
    # 令牌必须是落账时那张，没有被第二次写覆盖
    assert c2["lock_token"] == f"CC-{SEAT}-{REQ_A}"

    won = raw_sqlite(
        gd_db,
        "SELECT request_no, status FROM cooling_requests WHERE seat_code=? ORDER BY id",
        (SEAT,),
    )
    status_by_req = {r["request_no"]: r["status"] for r in won}
    assert status_by_req[REQ_A] == "won"
    assert status_by_req[REQ_B] == "conflict"
    assert sum(1 for r in won if r["status"] == "won") == 1, "正式胜出申请只能有一条"

    state = gd_client.get("/api/v1/anneal/cooling/state", headers=auth_headers(token)).json()
    assert state["cooling_occupied_count"] == 1, "总览冷位计数必须只算正式占用"
    c2_state = state["c2"]
    assert c2_state["occupant_request_no"] == REQ_A
    assert c2_state["cooling_occupied"] is True


def test_jia_anneal_write_port_has_no_double_write_under_threads(gd_db):
    """失败测甲的真身：直接打退火曲线服务冷位写口，多线程齐射不得双写。"""
    from backend.anneal import cooling as cooling_svc

    barrier = threading.Barrier(2)
    outcomes: list[dict] = []

    def worker(req_no: str) -> None:
        barrier.wait()
        outcomes.append(
            cooling_svc.claim_cooling_seat(
                request_no=req_no, seat_code=SEAT, run_id=RUN_ID,
                applicant="op01", lane_mode="jia",
            )
        )

    t1 = threading.Thread(target=worker, args=("GD-F13-JIA-T1",))
    t2 = threading.Thread(target=worker, args=("GD-F13-JIA-T2",))
    t1.start(); t2.start(); t1.join(); t2.join()

    wins = [o for o in outcomes if o.get("ok") and o.get("status") == "won"]
    conflicts = [o for o in outcomes if not o.get("ok") and o.get("code") == "COOLING_SEAT_CONFLICT"]
    assert len(outcomes) == 2
    assert len(wins) == 1, f"必须恰好一个事务胜出，实际: {outcomes}"
    assert len(conflicts) == 1, f"必须恰好一个冲突提交失败，实际: {outcomes}"

    rows = raw_sqlite(
        gd_db,
        "SELECT COUNT(*) AS c FROM cooling_seats WHERE seat_code=? AND status='occupied'",
        (SEAT,),
    )
    assert rows[0]["c"] == 1, "并发后 C2 正式占用行数必须为 1（无双写）"
    tokens = raw_sqlite(gd_db, "SELECT DISTINCT lock_token AS t FROM cooling_seats WHERE seat_code=?", (SEAT,))
    assert len(tokens) == 1 and tokens[0]["t"] == f"CC-{SEAT}-{wins[0]['request']['request_no']}"


def test_jia_cooling_seat_must_not_be_mixed_with_kiln_slot_lock(gd_db, gd_client):
    """冷却位 C2 不是窑位占用牌：kiln_slots 不得出现 C2，mutex 抢 C2 必须报窑位不存在。"""
    token = login_token(gd_client)
    assert _claim(gd_client, token, REQ_A).status_code == 200
    assert _claim(gd_client, token, REQ_B).status_code == 409

    # 窑位表只有 K-* 窑位，C2 是冷却座位表的资源
    kiln_c2 = raw_sqlite(gd_db, "SELECT * FROM kiln_slots WHERE slot_code=?", (SEAT,))
    assert kiln_c2 == [], "严禁把冷却座位 C2 写进窑位占用牌表"

    r = gd_client.post(
        "/api/v1/mutex/slot/acquire",
        headers=auth_headers(token),
        json={"slot_code": SEAT, "ttl_seconds": 60},
    )
    assert r.status_code == 409, f"对窑位锁服务抢 C2 应失败（窑位不存在），实际 {r.status_code}: {r.text}"
    assert "窑位不存在" in r.json()["detail"]

    # 冷却写口也不得在 mutex_events 里写 slot:C2 这种窑位键
    bad = raw_sqlite(
        gd_db,
        "SELECT COUNT(*) AS c FROM mutex_events WHERE resource_key=?",
        (f"slot:{SEAT}",),
    )
    assert bad[0]["c"] == 0, "冷却抢位痕不得复用窑位 slot: 资源键"
    cool_traces = raw_sqlite(
        gd_db,
        "SELECT event_type, winner, loser FROM mutex_events WHERE resource_key=? ORDER BY id",
        (f"cooling:{SEAT}",),
    )
    assert any(e["event_type"] == "cooling_acquired" and e["winner"] == REQ_A for e in cool_traces)
    assert any(e["event_type"] == "cooling_conflict" and e["loser"] == REQ_B for e in cool_traces)


def test_jia_dashboard_stats_cooling_count_is_single(gd_db, gd_client):
    """总览看板冷位计数取自退火服务统计，冲突不得把计数抬成 2。"""
    token = login_token(gd_client)
    _claim(gd_client, token, REQ_A)
    _claim(gd_client, token, REQ_B)

    r = gd_client.get("/api/v1/anneal/stats", headers=auth_headers(token))
    assert r.status_code == 200
    stats = r.json()
    assert stats["cooling_occupied_count"] == 1
    assert stats["cooling_seat_total"] >= 1


def test_jia_audit_service_records_race_trace(gd_db, gd_client):
    """编年审计服务必须能查到 cooling:C2 的抢位痕（胜出者 + 落选者）。"""
    token = login_token(gd_client)
    _claim(gd_client, token, REQ_A)
    _claim(gd_client, token, REQ_B)

    r = gd_client.get(
        "/api/v1/audit/events",
        headers=auth_headers(token),
        params={"resource_key": f"cooling:{SEAT}", "limit": 50},
    )
    assert r.status_code == 200, f"编年审计口缺失: {r.status_code} {r.text}"
    items = r.json()["items"]
    types = {(e["event_type"], e["winner"], e["loser"]) for e in items}
    assert ("cooling_acquired", REQ_A, "") in types
    assert ("cooling_conflict", REQ_A, REQ_B) in types


def test_jia_claim_verifies_owning_furnace_run(gd_db, gd_client):
    """冷却申请单必须核对所属炉温机次：不存在的 run_id 不得落占用。"""
    token = login_token(gd_client)
    r = _claim(gd_client, token, "GD-F13-JIA-NORUN", run_id=999999)
    assert r.status_code == 400, f"无机次归属的申请应拒绝: {r.status_code} {r.text}"
    c2 = raw_sqlite(gd_db, "SELECT status, occupant_request_no FROM cooling_seats WHERE seat_code=?", (SEAT,))[0]
    assert c2["status"] == "free" and c2["occupant_request_no"] is None

    # 合法机次的状态投影要带回机次号/炉线，供炉温开次向导页对照
    r2 = _claim(gd_client, token, "GD-F13-JIA-WITH-RUN", run_id=RUN_ID)
    assert r2.status_code == 200, r2.text
    seat = r2.json()["seat"]
    assert seat["run_id"] == RUN_ID
    assert seat["run_code"] == "FR-20260403-0001"
    assert seat["furnace_lane"] == "一号线"


def test_jia_page_state_fixture_contract_for_yi_harness(gd_db, gd_client, tmp_path):
    """甲胜出后的真实状态可直接喂给页面渲染器，供乙测复用同一事实口径。"""
    token = login_token(gd_client)
    _claim(gd_client, token, REQ_A)
    _claim(gd_client, token, REQ_B)
    state = gd_client.get("/api/v1/anneal/cooling/state", headers=auth_headers(token)).json()
    result = run_page_render(
        {"state": state, "curves": [{"id": 1, "segment_no": 1, "segment_status": "running"}]},
        tmp_path,
    )
    # 甲口径下页面也只能有一盏 C2 成功灯（该断言主要在 yi 文件细查）
    if result.get("fatal"):
        pytest.skip(f"页面渲染器不可用: {result.get('stderr', '')[:200]}")
    assert result["anneal"]["c2_present"] is True
    assert result["anneal"]["request_success_lamps"] == 1
