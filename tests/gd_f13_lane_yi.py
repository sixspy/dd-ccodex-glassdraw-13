"""glassdraw-13 · 失败测乙：落选申请只进影子候冷匣，页面不得把 C2 画成双成功假绿。

乙写法口径：
  - 两张申请单齐射 C2，胜出一路正式占座（唯一占位写路径）；
  - 落选一路只落 ``cooling_shadow_queue``（影子候冷匣），状态 shadow，
    绝不回写成正式占用、绝不点亮成功灯；
  - 座位栏升正前只认胜出一路；确认（释放后）原子升正，升正仍是同一条
    冷却座位占位写路径，不得出现第二个正式 occupant。

本文件三层各有红测：
  1. 服务/API：乙车道落匣与原子升正；
  2. 前端源码契约：退火曲线页 C2 灯位由服务端座位事实驱动，shadow 映射非绿，
     总览看板冷位计数绑定 cooling_occupied_count；
  3. 真实渲染：jsdom + Vue 挂载真实 anneal.js / dashboard.js，
     断言 C2 只有一盏请求成功灯、影子行是等候灯、看板冷位计数为 1。
"""
from __future__ import annotations

import threading
from pathlib import Path

import pytest

from conftest import (  # noqa: E402
    ROOT,
    auth_headers,
    login_token,
    node_available,
    raw_sqlite,
    run_page_render,
)

SEAT = "C2"
RUN_ID = 1
REQ_WIN = "GD-F13-YI-WIN"
REQ_LOSE = "GD-F13-YI-LOSE"

ANNEAL_JS = ROOT / "frontend" / "js" / "views" / "anneal.js"
DASHBOARD_JS = ROOT / "frontend" / "js" / "views" / "dashboard.js"
API_JS = ROOT / "frontend" / "js" / "api.js"


def _synthetic_yi_state() -> dict:
    """一次真实乙车道齐射后的服务端事实（一胜一影），供页面渲染守卫。"""
    seat_c2 = {
        "seat_code": SEAT,
        "seat_label": "段间冷却位 C2",
        "zone": "段间冷却",
        "status": "occupied",
        "occupied": True,
        "occupant_request_no": REQ_WIN,
        "occupant_run_id": RUN_ID,
        "run_code": "FR-20260403-0001",
        "furnace_lane": "一号线",
        "lock_token": f"CC-{SEAT}-{REQ_WIN}",
        "lock_owner": "op01",
        "acquired_at": "2026-12-06T12:00:00Z",
    }
    return {
        "seats": [
            {
                "seat_code": "C1",
                "seat_label": "段间冷却位 C1",
                "zone": "段间冷却",
                "status": "free",
                "occupied": False,
                "occupant_request_no": None,
                "occupant_run_id": None,
                "run_code": None,
                "furnace_lane": None,
                "lock_token": None,
                "lock_owner": None,
                "acquired_at": None,
            },
            seat_c2,
        ],
        "c2": seat_c2,
        "requests": [
            {
                "id": 1,
                "request_no": REQ_WIN,
                "seat_code": SEAT,
                "run_id": RUN_ID,
                "run_code": "FR-20260403-0001",
                "furnace_lane": "一号线",
                "applicant": "op01",
                "lane_mode": "yi",
                "status": "won",
                "token": f"CC-{SEAT}-{REQ_WIN}",
                "created_at": "2026-12-06T12:00:00Z",
                "decided_at": "2026-12-06T12:00:00Z",
            },
            {
                "id": 2,
                "request_no": REQ_LOSE,
                "seat_code": SEAT,
                "run_id": RUN_ID,
                "run_code": "FR-20260403-0001",
                "furnace_lane": "一号线",
                "applicant": "qc02",
                "lane_mode": "yi",
                "status": "shadow",
                "token": None,
                "created_at": "2026-12-06T12:00:01Z",
                "decided_at": "2026-12-06T12:00:01Z",
            },
        ],
        "shadow_queue": [
            {
                "id": 7,
                "request_no": REQ_LOSE,
                "seat_code": SEAT,
                "run_id": RUN_ID,
                "run_code": "FR-20260403-0001",
                "furnace_lane": "一号线",
                "applicant": "qc02",
                "position": 1,
                "status": "waiting",
                "created_at": "2026-12-06T12:00:01Z",
                "promoted_at": None,
            }
        ],
        "events": [
            {"id": 1, "resource_key": f"cooling:{SEAT}", "winner": REQ_WIN, "loser": "",
             "event_type": "cooling_acquired", "payload_json": "{}", "created_at": "2026-12-06T12:00:00Z"},
            {"id": 2, "resource_key": f"cooling:{SEAT}", "winner": REQ_WIN, "loser": REQ_LOSE,
             "event_type": "cooling_shadowed", "payload_json": "{}", "created_at": "2026-12-06T12:00:01Z"},
        ],
        "cooling_occupied_count": 1,
        "cooling_seat_total": 2,
        "cooling_shadow_waiting": 1,
    }


def _overview_parts():
    return {
        "furnace": {"active_runs": 1, "closed_runs": 1, "below_line_runs": 0},
        "anneal": {
            "running_segments": 1,
            "broken_segments": 0,
            "logged_segments": 1,
            "cooling_occupied_count": 1,
            "cooling_seat_total": 2,
            "cooling_shadow_waiting": 1,
        },
        "gauges": {"pending_samples": 1, "bad_reads": 1, "avg_wall_mm": 1.42},
        "shipping": {"stamped_lots": 1, "in_kiln_lots": 1, "slots": []},
    }


# ---------------------------------------------------------------------------
# 1) 乙车道服务/API 行为
# ---------------------------------------------------------------------------

def test_yi_concurrent_shadow_race_one_winner_one_shadow(gd_db):
    """两张乙车道申请单齐射 C2：一个正式胜出，另一个只进影子候冷匣。"""
    from backend.anneal import cooling as cooling_svc

    barrier = threading.Barrier(2)
    outcomes: list[dict] = []

    def worker(req_no: str, applicant: str) -> None:
        barrier.wait()
        outcomes.append(
            cooling_svc.shadow_claim_cooling_seat(
                request_no=req_no, seat_code=SEAT, run_id=RUN_ID,
                applicant=applicant, lane_mode="yi",
            )
        )

    t1 = threading.Thread(target=worker, args=("GD-F13-YI-RACE-1", "op01"))
    t2 = threading.Thread(target=worker, args=("GD-F13-YI-RACE-2", "qc02"))
    t1.start(); t2.start(); t1.join(); t2.join()

    assert len(outcomes) == 2
    won = [o for o in outcomes if o.get("status") == "won"]
    shadow = [o for o in outcomes if o.get("status") == "shadow" and o.get("queued")]
    assert len(won) == 1, f"乙车道齐射必须恰好一路升正胜出: {outcomes}"
    assert len(shadow) == 1, f"落选一路必须进影子候冷匣: {outcomes}"

    state = cooling_svc.list_cooling_state()
    assert state["cooling_occupied_count"] == 1
    assert len(state["shadow_queue"]) == 1
    loser_no = shadow[0]["request"]["request_no"]
    assert state["shadow_queue"][0]["request_no"] == loser_no
    assert state["shadow_queue"][0]["status"] == "waiting"

    c2 = raw_sqlite(gd_db, "SELECT * FROM cooling_seats WHERE seat_code=?", (SEAT,))[0]
    assert c2["status"] == "occupied"
    assert c2["occupant_request_no"] == won[0]["request"]["request_no"]
    # 影子记录绝不能改写座位栏
    assert c2["occupant_request_no"] != loser_no


def test_yi_http_lane_and_atomic_promotion(gd_db, gd_client):
    """HTTP 乙车道：落选 200 入匣；占座中禁升正；释放后确认原子升正且唯一。"""
    token = login_token(gd_client)
    h = auth_headers(token)

    rw = gd_client.post(
        "/api/v1/anneal/cooling/shadow-claims", headers=h,
        json={"request_no": REQ_WIN, "seat_code": SEAT, "run_id": RUN_ID},
    )
    assert rw.status_code == 200, rw.text
    assert rw.json()["status"] == "won"

    rl = gd_client.post(
        "/api/v1/anneal/cooling/shadow-claims", headers=h,
        json={"request_no": REQ_LOSE, "seat_code": SEAT, "run_id": RUN_ID},
    )
    assert rl.status_code == 200, f"乙车道落选应入匣(200 shadow): {rl.status_code} {rl.text}"
    body_l = rl.json()
    assert body_l["status"] == "shadow" and body_l["queued"] is True
    queue_id = body_l["queue"]["id"]
    assert body_l["position"] == 1

    # 座位仍被胜出一路占着时，影子申请不得升正
    rp = gd_client.post(f"/api/v1/anneal/cooling/shadow/{queue_id}/promote", headers=h)
    assert rp.status_code == 409, f"占座中升正必须冲突: {rp.status_code} {rp.text}"
    assert rp.json()["detail"]["code"] == "COOLING_SEAT_BUSY"

    # 工控屏确认 C2 腾空（事务胜出者释放）后，影子一路原子升正
    rr = gd_client.post(
        f"/api/v1/anneal/cooling/seats/{SEAT}/release", headers=h,
        json={"request_no": REQ_WIN},
    )
    assert rr.status_code == 200, rr.text

    rp2 = gd_client.post(f"/api/v1/anneal/cooling/shadow/{queue_id}/promote", headers=h)
    assert rp2.status_code == 200, f"确认后原子升正应成功: {rp2.status_code} {rp2.text}"
    promoted = rp2.json()
    assert promoted["status"] == "promoted"
    assert promoted["seat"]["occupant_request_no"] == REQ_LOSE

    # 升正后 C2 仍是唯一正式占用；重复升正被拒
    rp3 = gd_client.post(f"/api/v1/anneal/cooling/shadow/{queue_id}/promote", headers=h)
    assert rp3.status_code in (400, 409), f"已升正不得重复升正: {rp3.status_code}"

    c2 = raw_sqlite(gd_db, "SELECT * FROM cooling_seats WHERE seat_code=?", (SEAT,))[0]
    assert c2["status"] == "occupied" and c2["occupant_request_no"] == REQ_LOSE
    reqs = {r["request_no"]: r["status"] for r in raw_sqlite(gd_db, "SELECT request_no,status FROM cooling_requests")}
    assert reqs[REQ_WIN] == "won" and reqs[REQ_LOSE] == "promoted"
    q = raw_sqlite(gd_db, "SELECT status FROM cooling_shadow_queue WHERE id=?", (queue_id,))[0]
    assert q["status"] == "promoted"

    stats = gd_client.get("/api/v1/anneal/stats", headers=h).json()
    assert stats["cooling_occupied_count"] == 1


# ---------------------------------------------------------------------------
# 2) 前端源码契约：禁止双成功假绿
# ---------------------------------------------------------------------------

def test_yi_frontend_source_contract_no_double_green():
    """退火曲线页与总览看板必须具备单一事实灯位/计数的接线（红测：当前源码没有）。"""
    anneal_src = ANNEAL_JS.read_text(encoding="utf-8")
    dash_src = DASHBOARD_JS.read_text(encoding="utf-8")
    api_src = API_JS.read_text(encoding="utf-8")

    # API 客户端要有冷却状态口与三条写口（甲抢 / 乙影子 / 升正 / 释放）
    assert "cooling/state" in api_src
    assert "cooling/claims" in api_src
    assert "cooling/shadow-claims" in api_src
    assert "/promote" in api_src
    assert "cooling/seats/" in api_src

    # 退火曲线页必须有 C2 座位卡与座位级唯一灯位钩子
    assert 'data-seat' in anneal_src and '"C2"' in anneal_src or "data-seat" in anneal_src
    assert "c2-seat-lamp" in anneal_src
    assert "data-request-lamp" in anneal_src
    assert "data-shadow-request" in anneal_src

    # 灯色映射：won/promoted→成功绿；shadow→候冷黄/灰（绝不是绿）；conflict→红
    assert "cool-lamp-green" in anneal_src
    assert "cool-lamp-wait" in anneal_src
    assert "cool-lamp-danger" in anneal_src
    assert 'status === "shadow"' in anneal_src or "=== 'shadow'" in anneal_src

    # 写操作后必须重新拉服务端状态点灯，而不是用本地 200 响应各自亮绿
    assert "refreshCooling" in anneal_src
    assert "GlassApi.anneal.coolingState" in anneal_src

    # 总览看板冷位计数必须绑定 annealing stats 的 cooling_occupied_count
    assert "cooling_occupied_count" in dash_src
    assert "cooling-count" in dash_src
    assert "cooling_shadow_waiting" in dash_src and "cooling-shadow-count" in dash_src


# ---------------------------------------------------------------------------
# 3) 真实 DOM 渲染：C2 不得双成功假绿；看板计数不得为 2
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not node_available(), reason="环境无 node，跳过 jsdom 页面渲染")
def test_yi_page_dom_synthetic_race_shows_single_green(tmp_path: Path):
    """用合成的一胜一影状态渲染真实页面：C2 恰好一盏请求成功灯、看板计数=1。"""
    fixture = {"state": _synthetic_yi_state(), "overview_parts": _overview_parts(),
               "curves": [{"id": 1, "segment_no": 1, "hold_minutes": 30,
                           "setpoint_celsius": 500, "cool_rate_c_per_min": 0.6,
                           "segment_status": "running"}]}
    result = run_page_render(fixture, tmp_path)
    assert not result.get("fatal"), f"渲染器崩溃: {result.get('stderr', '')}\n{result.get('stdout', '')}"
    a = result["anneal"]
    assert a["c2_present"] is True, "退火曲线页没有渲染 C2 冷却位卡"
    assert a["seat_lamp_present"] is True
    assert a["seat_lamp_attr"] == "success", f"C2 座位灯应为唯一占用绿: {a['seat_lamp_attr']}"
    assert REQ_WIN in a["seat_lamp_text"], f"座位灯必须显示事务胜出单号: {a['seat_lamp_text']}"
    assert a["request_success_lamps"] == 1, (
        f"禁止把两张申请单画成双成功假绿，实际成功灯 {a['request_success_lamps']} 盏: "
        f"{a['request_lamp_values']}"
    )
    assert a["c2_request_success_lamps"] == 1
    assert a["request_wait_lamps"] == 1, "落选影子申请必须显示候冷灯而非成功灯"
    assert a["shadow_row_count"] == 1 and a["shadow_request_nos"] == [REQ_LOSE]
    assert a["any_double_green_text"] is False

    d = result["dashboard"]
    assert d["has_cooling_group"] is True, "总览看板缺少冷却位分组"
    assert d["cooling_count_text"] == "1", f"看板冷位计数必须为 1，实际 {d['cooling_count_text']}"
    assert d["cooling_shadow_text"] == "1"
    assert result.get("render_errors", []) == [], f"Vue 渲染报错: {result['render_errors']}"


@pytest.mark.skipif(not node_available(), reason="环境无 node，跳过 jsdom 页面渲染")
def test_yi_page_dom_real_backend_state_after_race(gd_db, gd_client, tmp_path: Path):
    """用真实后端乙车道齐射后的状态渲染页面，口径与合成夹具一致。"""
    token = login_token(gd_client)
    h = auth_headers(token)
    rw = gd_client.post("/api/v1/anneal/cooling/shadow-claims", headers=h,
                        json={"request_no": REQ_WIN, "seat_code": SEAT, "run_id": RUN_ID})
    assert rw.status_code == 200, rw.text
    rl = gd_client.post("/api/v1/anneal/cooling/shadow-claims", headers=h,
                        json={"request_no": REQ_LOSE, "seat_code": SEAT, "run_id": RUN_ID})
    assert rl.status_code == 200, rl.text

    state = gd_client.get("/api/v1/anneal/cooling/state", headers=h).json()
    stats = gd_client.get("/api/v1/anneal/stats", headers=h).json()
    furnace = gd_client.get("/api/v1/furnace/stats", headers=h).json()
    gauges = gd_client.get("/api/v1/gauges/summary", headers=h).json()
    shipping = gd_client.get("/api/v1/shipping/stats", headers=h).json()
    curves = gd_client.get("/api/v1/anneal/runs/1/curves", headers=h).json()["items"]

    fixture = {
        "state": state,
        "overview_parts": {"furnace": furnace, "anneal": stats, "gauges": gauges, "shipping": shipping},
        "curves": curves,
    }
    result = run_page_render(fixture, tmp_path)
    assert not result.get("fatal"), f"渲染器崩溃: {result.get('stderr', '')}"
    a = result["anneal"]
    assert a["c2_present"] is True
    assert a["seat_lamp_attr"] == "success"
    assert a["request_success_lamps"] == 1, f"真实状态下仍出现双绿: {a['request_lamp_values']}"
    assert a["request_wait_lamps"] >= 1
    assert result["dashboard"]["cooling_count_text"] == "1"
