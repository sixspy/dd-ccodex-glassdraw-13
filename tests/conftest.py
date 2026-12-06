"""glassdraw-13 测试共享夹具。

所有 gd_f13_* 测试都使用独立临时库，通过 monkeypatch 把
``backend.db.connection.DB_PATH`` 指向临时文件，绝不污染 data/ 下的库。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend"
NODE_HARNESS = Path(__file__).with_name("gd_f13_page_render.js")
NODE_MODULE_CANDIDATES = [
    ROOT / ".gd_web" / "node_modules",
    Path("/tmp/gd_node/node_modules"),
]


@pytest.fixture
def gd_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """初始化一份带种子的临时 SQLite 库，并把连接层指过去。"""
    db_path = tmp_path / "gd_f13_cool.db"
    monkeypatch.setenv("GLASSDRAW_DB", str(db_path))
    monkeypatch.setattr("backend.db.connection.DB_PATH", str(db_path))
    monkeypatch.setattr("backend.config.DB_PATH", str(db_path))
    from backend.db.connection import init_database

    init_database(force_seed=True)
    return db_path


@pytest.fixture
def gd_client():
    from fastapi.testclient import TestClient

    from backend.main import app

    return TestClient(app)


def login_token(client, username: str = "op01", password: str = "op01") -> str:
    r = client.post(
        "/api/v1/auth/login", json={"username": username, "password": password}
    )
    assert r.status_code == 200, f"登录失败: {r.status_code} {r.text}"
    return r.json()["token"]


def auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def raw_sqlite(db_path: Path, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    import sqlite3

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.execute(sql, params)
        return [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


def node_available() -> bool:
    return shutil.which("node") is not None


def run_page_render(fixture: dict[str, Any], tmp_path: Path) -> dict[str, Any]:
    """用 jsdom + 真实 Vue 渲染真实 frontend 视图，返回灯位/计数断言数据。

    fixture 结构: {"state": <GET /anneal/cooling/state 真实响应>,
                   "stats": <GET /anneal/stats 真实响应>,
                   "overview_parts": {furnace,anneal,gauges,shipping},
                   "curves": [...]}
    """
    fixture_path = tmp_path / "gd_page_fixture.json"
    fixture_path.write_text(json.dumps(fixture, ensure_ascii=False), encoding="utf-8")
    env = dict(os.environ)
    node_path = os.pathsep.join(str(p) for p in NODE_MODULE_CANDIDATES if p.exists())
    if node_path:
        env["NODE_PATH"] = node_path + (os.pathsep + env["NODE_PATH"] if env.get("NODE_PATH") else "")
    try:
        proc = subprocess.run(
            ["node", str(NODE_HARNESS), str(fixture_path), str(FRONTEND)],
            capture_output=True,
            text=True,
            env=env,
            timeout=90,
            cwd=str(ROOT),
        )
    except OSError as exc:  # node 不存在
        return {"fatal": True, "stderr": f"无法启动 node: {exc}", "stdout": ""}
    if proc.returncode != 0:
        return {
            "fatal": True,
            "returncode": proc.returncode,
            "stderr": proc.stderr[-4000:],
            "stdout": proc.stdout[-4000:],
        }
    for line in reversed(proc.stdout.splitlines()):
        if line.startswith("GD_RENDER_JSON="):
            return json.loads(line.split("=", 1)[1])
    return {"fatal": True, "stderr": "未找到渲染结果标记", "stdout": proc.stdout[-4000:]}


def run_race_script(db_path: Path, port: int = 13429, lane: str = "jia") -> subprocess.CompletedProcess:
    """以子进程方式运行 race_gd_f13_cool.py（真实 uvicorn + 真实双请求齐射）。"""
    script = ROOT / "race_gd_f13_cool.py"
    return subprocess.run(
        [sys.executable, str(script), "--db", str(db_path), "--port", str(port), "--lane", lane],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=str(ROOT),
    )
