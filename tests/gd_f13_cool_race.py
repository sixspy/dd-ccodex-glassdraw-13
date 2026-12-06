"""glassdraw-13 · 争用失败测：两张申请单齐射 C2 时，不得都拿到 C2。

三层齐射验证：
  1. 退火曲线服务冷位写口：线程屏障齐射（多轮，每轮释放后再来）；
  2. 真实 HTTP 双请求：以子进程运行仓库根目录 race_gd_f13_cool.py，
     它起真实 uvicorn、登录、双线程同时 POST，自检事务胜出者口径；
  3. 齐射后数据库与状态口的最终事实：C2 仅一人，计数恒 1。

工控屏双闪时以数据库事务胜出者为准。
"""
from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from conftest import raw_sqlite, run_race_script  # noqa: E402

SEAT = "C2"
RUN_ID = 1


def _salvo_service(round_no: int, lane: str = "jia") -> list[dict]:
    """两个线程在屏障后同时调用冷却位写口，返回两份结果。"""
    from backend.anneal import cooling as cooling_svc

    barrier = threading.Barrier(2)
    outcomes: list[dict] = []
    prefix = f"GD-F13-R{round_no}"

    def worker(idx: int) -> None:
        barrier.wait()
        if lane == "yi":
            fn = cooling_svc.shadow_claim_cooling_seat
        else:
            fn = cooling_svc.claim_cooling_seat
        outcomes.append(
            fn(
                request_no=f"{prefix}-REQ-{idx}",
                seat_code=SEAT,
                run_id=RUN_ID,
                applicant=f"op0{idx}",
                lane_mode=lane,
            )
        )

    threads = [threading.Thread(target=worker, args=(i,)) for i in (1, 2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert all(not t.is_alive() for t in threads), "齐射线程超时未结束"
    return outcomes


@pytest.mark.parametrize("round_no", [1, 2, 3])
def test_race_jia_salvo_exactly_one_gets_c2(gd_db, round_no: int):
    """甲车道每一轮齐射都必须恰好一张单拿到 C2，另一张冲突失败。"""
    from backend.anneal import cooling as cooling_svc

    if round_no > 1:
        # 上一轮胜出者释放 C2，模拟冷却位周转后再次双闪
        state = cooling_svc.list_cooling_state()
        winner = state["c2"]["occupant_request_no"]
        rel = cooling_svc.release_cooling_seat(SEAT, request_no=winner)
        assert rel["ok"] is True, rel

    outcomes = _salvo_service(round_no, lane="jia")
    assert len(outcomes) == 2

    winners = [o for o in outcomes if o.get("ok") and o.get("status") == "won"]
    losers = [o for o in outcomes if not o.get("ok")]
    assert len(winners) == 1, f"第 {round_no} 轮：两张单都拿到 C2 或都失败: {outcomes}"
    assert len(losers) == 1
    assert losers[0]["code"] == "COOLING_SEAT_CONFLICT"
    assert losers[0].get("winner_request_no") == winners[0]["request"]["request_no"]

    # 最终事实：库里 C2 只有一条 occupied，令牌唯一
    rows = raw_sqlite(
        gd_db,
        "SELECT status, occupant_request_no, lock_token FROM cooling_seats WHERE seat_code=?",
        (SEAT,),
    )
    assert len(rows) == 1
    assert rows[0]["status"] == "occupied"
    assert rows[0]["occupant_request_no"] == winners[0]["request"]["request_no"]
    assert rows[0]["lock_token"] == f"CC-{SEAT}-{winners[0]['request']['request_no']}"

    state = cooling_svc.list_cooling_state()
    assert state["cooling_occupied_count"] == 1
    assert state["c2"]["occupant_request_no"] == winners[0]["request"]["request_no"]


def test_race_yi_salvo_loser_only_shadow(gd_db):
    """乙车道齐射：一胜一影，影子匣恰好一条，座位栏仍只认胜出一路。"""
    outcomes = _salvo_service(1, lane="yi")
    won = [o for o in outcomes if o.get("status") == "won"]
    shadow = [o for o in outcomes if o.get("status") == "shadow"]
    assert len(won) == 1 and len(shadow) == 1, outcomes

    from backend.anneal import cooling as cooling_svc

    state = cooling_svc.list_cooling_state()
    assert state["cooling_occupied_count"] == 1
    assert len(state["shadow_queue"]) == 1
    assert state["shadow_queue"][0]["request_no"] == shadow[0]["request"]["request_no"]


def test_race_script_real_http_double_request(gd_db: Path, tmp_path: Path):
    """运行 race_gd_f13_cool.py：真实 uvicorn + 真实并发双 HTTP 请求抢 C2。"""
    race_db = tmp_path / "race_http.db"
    result = run_race_script(race_db, port=13431, lane="jia")
    assert result.returncode == 0, (
        f"race 脚本退出码 {result.returncode}\n--- STDOUT ---\n{result.stdout}\n--- STDERR ---\n{result.stderr}"
    )
    assert "RACE_GD_F13_OK" in result.stdout, f"脚本未报告胜利口径:\n{result.stdout}\n{result.stderr}"
    assert "RACE_GD_F13_FAIL" not in result.stdout

    # 脚本自带库的最终落账也要满足唯一占用
    rows = raw_sqlite(race_db, "SELECT * FROM cooling_seats WHERE seat_code='C2'")
    assert len(rows) == 1 and rows[0]["status"] == "occupied"
    count = raw_sqlite(race_db, "SELECT COUNT(*) AS c FROM cooling_requests WHERE status='won'")
    assert count[0]["c"] == 1


def test_race_script_yi_lane_real_http(gd_db: Path, tmp_path: Path):
    """race 脚本乙车道模式：真实 HTTP 齐射后一胜一影。"""
    race_db = tmp_path / "race_http_yi.db"
    result = run_race_script(race_db, port=13432, lane="yi")
    assert result.returncode == 0, (
        f"race(yi) 退出码 {result.returncode}\n--- STDOUT ---\n{result.stdout}\n--- STDERR ---\n{result.stderr}"
    )
    assert "RACE_GD_F13_OK" in result.stdout
    queue = raw_sqlite(race_db, "SELECT COUNT(*) AS c FROM cooling_shadow_queue WHERE status='waiting'")
    assert queue[0]["c"] == 1
