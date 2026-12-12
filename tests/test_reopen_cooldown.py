# -*- coding: utf-8 -*-
"""objshard-12 防重放冷却三道关 + 并发互斥 + 吞吐压测。

对应交付要求：
  失败测甲：冷却剩余秒数 > 0 时重开不得写新会话主行、不得抬高会话计数；
  失败测乙：分片落盘进度对账不得把冷却期内的违规重开标成可预亮；
  争用失败测：会话列表与桶册策略附页两路并发同键重开不得双写；
  收尾：会话主行 / 桶册边 / 落盘进度边账实一致，三面剩余秒数同值；
  压测：冷却窗口并发争用零失败且吞吐达标。
"""
from __future__ import annotations

import json
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from db import connect  # noqa: E402
from http_core import boot, handle  # noqa: E402
from services import reopen_gate as rg  # noqa: E402

KEY = rg.SEED_OBJECT_KEY
BUCKET = rg.SEED_BUCKET
ADMIN = {"username": "admin", "password": "admin123"}
OBSERVER = {"username": "observer", "password": "admin123"}
COOLDOWN = 300.0


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------

def _login(body=ADMIN):
    _st, payload, _ct, cookie, *_ = handle("POST", "/api/login", body, {}, {})
    assert _st == 200, payload
    return {"objshard_session": cookie[1]}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("OBJSHARD_DATA", str(tmp_path / "cooldown-db"))
    monkeypatch.setenv("LAB_FRONTEND", str(ROOT / "frontend"))
    boot()
    cookies = _login()
    return {"cookies": cookies, "tmp": tmp_path}


class Clock:
    def __init__(self, start: float = 1_800_000_000.0):
        self.t = start

    def __call__(self) -> float:
        return self.t


@pytest.fixture()
def frozen_env(tmp_path, monkeypatch):
    """把冷却时钟固定在 t0，播种出的剩余秒数三面严格同值。"""
    monkeypatch.setenv("OBJSHARD_DATA", str(tmp_path / "frozen-db"))
    monkeypatch.setenv("LAB_FRONTEND", str(ROOT / "frontend"))
    clock = Clock()
    monkeypatch.setattr(rg, "now_epoch", clock)
    boot()
    cookies = _login()
    return {"cookies": cookies, "clock": clock}


@pytest.fixture()
def mutable_clock_env(tmp_path, monkeypatch):
    """时钟可手动拨过冷却窗口，用于归零放行与单赢家验证。"""
    monkeypatch.setenv("OBJSHARD_DATA", str(tmp_path / "clock-db"))
    monkeypatch.setenv("LAB_FRONTEND", str(ROOT / "frontend"))
    clock = Clock()
    monkeypatch.setattr(rg, "now_epoch", clock)
    boot()
    cookies = _login()
    return {"cookies": cookies, "clock": clock}


def call(method: str, path: str, cookies: dict, body=None):
    status, payload, _ctype, *_rest = handle(
        method, path, body if method == "POST" else None, cookies, {}
    )
    if isinstance(payload, bytes):
        payload = payload.decode("utf-8")
    try:
        return status, json.loads(payload)
    except (TypeError, ValueError):
        return status, {"_raw": payload}


def session_counts():
    with connect() as conn:
        key_n = conn.execute(
            "SELECT COUNT(*) AS c FROM shard_session WHERE object_key=?", (KEY,)
        ).fetchone()["c"]
        total = conn.execute("SELECT COUNT(*) AS c FROM shard_session").fetchone()["c"]
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT id, session_no, status FROM shard_session WHERE object_key=? ORDER BY id",
                (KEY,),
            ).fetchall()
        ]
    return int(key_n), int(total), rows


REOPEN_ROUTES = [
    "/api/sessions/reopen",
    "/api/buckets/reopen",
    "/api/parts/reopen",
    "/api/reopen/open",
    "/api/shard/reopen",
]


# ---------------------------------------------------------------------------
# 三面同值 + 种子冷却态
# ---------------------------------------------------------------------------

def test_seed_cooldown_live_on_ses_ok_key(frozen_env):
    ck = frozen_env["cookies"]
    st, snap = call("GET", "/api/reopen/state", ck)
    assert st == 200
    target = snap["target"]
    assert target["object_key"] == KEY
    assert target["anchor_session_no"] == "SES-OK"
    assert target["remaining_seconds"] == COOLDOWN
    assert target["cooldown_locked"] is True
    assert target["reopen_allowed"] is False
    assert snap["shared_remaining_seconds"] == COOLDOWN

    for route in ("/api/sessions/cooldown", "/api/buckets/cooldown"):
        st, view = call("GET", route, ck)
        assert st == 200 and view["remaining_seconds"] == COOLDOWN

    st, progress = call("GET", "/api/parts/progress", ck)
    assert st == 200
    assert progress["remaining_seconds"] == COOLDOWN
    assert progress["current_session_no"] == "SES-OK"
    assert progress["round_progress"]["part_count"] == 2
    assert progress["round_progress"]["declared_parts"] == 2
    # 失败测乙的总闸：冷却期绝不预亮
    assert progress["next_round"]["prelight"] is False
    assert progress["next_round"]["can_prelight"] is False
    assert progress["next_round"]["blocked"] is True

    # 三个页面的 checks  bundle 也带同一事实源
    for slug, surface in (("sessions", "sessions"), ("buckets", "buckets"), ("parts", "parts")):
        st, bundle = call("GET", f"/api/{slug}/checks", ck)
        assert st == 200
        hint = bundle["reopen"]
        assert hint["shared_remaining_seconds"] == COOLDOWN
        if surface == "parts":
            assert hint["progress"]["next_round"]["prelight"] is False

    st, snap2 = call("GET", "/api/gate/snapshot", ck)
    assert snap2["reopen"]["target"]["remaining_seconds"] == COOLDOWN
    st, triage = call("GET", "/api/gate/triage", ck)
    cold = [i for i in triage["items"] if i["kind"] == "冷却拦截"]
    assert cold and KEY in cold[0]["ref"] and "300" in cold[0]["text"]


# ---------------------------------------------------------------------------
# 浏览器真实 URL 形态：encodeURIComponent 会把 / 编码成 %2F，服务端必须解码
# ---------------------------------------------------------------------------

def test_encoded_query_like_browser_resolves_same_key(frozen_env):
    ck = frozen_env["cookies"]
    encoded = urllib.parse.quote(KEY, safe="")
    assert "%2F" in encoded  # 与前端 encodeURIComponent 一致的全编码形态

    encoded_paths = [
        f"/api/reopen/state?object_key={encoded}",
        f"/api/reopen/status?object_key={encoded}",
        f"/api/sessions/cooldown?object_key={encoded}",
        f"/api/buckets/cooldown?object_key={encoded}",
        f"/api/reopen/progress?object_key={encoded}",
        f"/api/parts/progress?object_key={encoded}",
        f"/api/reopen/reconcile?object_key={encoded}",
    ]
    for path in encoded_paths:
        st, data = call("GET", path, ck)
        assert st == 200, (path, st, data)
        # 解码后必须命中真实种子键，而不是回退成“未知键=归零可重开”的自由视图
        rem = data.get("remaining_seconds")
        if rem is None and isinstance(data.get("target"), dict):
            rem = data["target"]["remaining_seconds"]
        assert rem == COOLDOWN, (path, data)
        key_seen = data.get("object_key") or (data.get("target") or {}).get("object_key")
        assert key_seen == KEY, (path, data)

    st, progress = call("GET", f"/api/parts/progress?object_key={encoded}", ck)
    assert progress["object_key"] == KEY
    assert progress["current_session_no"] == "SES-OK"
    assert progress["next_round"]["prelight"] is False

    st, report = call("GET", f"/api/reopen/reconcile?object_key={encoded}", ck)
    assert report["consistent"] is True
    assert report["remaining_seconds"] == COOLDOWN


# ---------------------------------------------------------------------------
# 失败测甲：冷却中重开必须整单驳回，主行与计数不得变化
# ---------------------------------------------------------------------------

def test_failure_a_cooldown_rejects_every_entrypoint_and_keeps_counts(frozen_env):
    ck = frozen_env["cookies"]
    before_key, before_total, before_rows = session_counts()
    assert (before_key, before_total) == (1, 2)
    assert [r["session_no"] for r in before_rows] == ["SES-OK"]

    st, summary = call("GET", "/api/sessions/summary", ck)
    assert st == 200 and summary["total"] == 2

    for route in REOPEN_ROUTES:
        st, data = call("POST", route, ck, {"bucket": BUCKET, "object_key": KEY})
        assert st == 200, (route, st, data)
        assert data["status"] == "失败", route
        assert data["code"] == rg.CODE_ACTIVE, route
        assert data["rejected"] is True
        assert data["remaining_seconds"] == COOLDOWN, route
        assert data["cooldown"]["remaining_seconds"] == COOLDOWN
        assert "冷却" in data["reason"] and "300" in data["reason"]
        assert data["current_session_no"] == "SES-OK"

    # 通用会话写入表单（POST /api/sessions）同样不能借道落库
    st, data = call(
        "POST",
        "/api/sessions",
        ck,
        {
            "session_no": "SES-SHADOW-FORM",
            "bucket_code": BUCKET,
            "object_key": KEY,
            "part_size": 19,
            "declared_parts": 2,
            "status": "进行中",
        },
    )
    assert st == 409 and data["code"] == rg.CODE_ACTIVE
    assert data["remaining_seconds"] == COOLDOWN

    after_key, after_total, after_rows = session_counts()
    assert (after_key, after_total) == (1, 2)
    assert [r["session_no"] for r in after_rows] == ["SES-OK"]

    with connect() as conn:
        blocked = conn.execute(
            "SELECT COUNT(*) AS c FROM reopen_event WHERE result='rejected_cooldown'"
        ).fetchone()["c"]
        shadows = conn.execute(
            "SELECT COUNT(*) AS c FROM shard_session WHERE session_no LIKE 'SES-OK-R%' OR session_no LIKE 'SES-SHADOW%'"
        ).fetchone()["c"]
    assert blocked >= len(REOPEN_ROUTES)
    assert shadows == 0


def test_cooldown_guard_is_scoped_to_same_object_key(frozen_env):
    ck = frozen_env["cookies"]
    # 别的对象键不受 SES-OK 冷却档影响，普通登记写入照常
    st, data = call(
        "POST",
        "/api/sessions",
        ck,
        {
            "session_no": "SES-OTHER-1",
            "bucket_code": BUCKET,
            "object_key": "reports/2026/other.bin",
            "part_size": 8,
            "declared_parts": 1,
            "status": "草稿",
        },
    )
    assert st == 200 and data["item"]["session_no"] == "SES-OTHER-1"


def test_observer_readonly_cannot_reopen(env):
    ck = _login(OBSERVER)
    st, data = call("POST", "/api/sessions/reopen", ck, {"bucket": BUCKET, "object_key": KEY})
    assert st == 403 and "只读" in data["error"]
    st, view = call("GET", "/api/reopen/state", ck)
    assert st == 200 and view["target"]["remaining_seconds"] > 0


# ---------------------------------------------------------------------------
# 失败测乙：落盘进度对账不得预亮；影子会话不得充当现行会话
# ---------------------------------------------------------------------------

def test_failure_b_parts_progress_never_prelights_during_cooldown(frozen_env):
    ck = frozen_env["cookies"]
    st, progress = call("GET", "/api/parts/progress", ck)
    assert st == 200
    nr = progress["next_round"]
    assert nr["prelight"] is False
    assert nr["prelit"] is False
    assert nr["ready"] is False
    assert "锁定" in nr["state"]
    assert progress["remaining_seconds"] == COOLDOWN

    # 模拟基线缺陷：冷却期内有一条绕过门闩的影子新会话主行被直接插进库
    from db import now_iso

    with connect() as conn:
        conn.execute(
            "INSERT INTO shard_session(session_no,bucket_code,object_key,part_size,declared_parts,"
            "status,note,actor,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                "SES-SHADOW-ROGUE",
                BUCKET,
                KEY,
                19.0,
                2.0,
                "进行中",
                "冷却期违规双写影子",
                "rogue",
                now_iso(),
                now_iso(),
            ),
        )
        conn.commit()

    st, progress2 = call("GET", "/api/parts/progress", ck)
    assert st == 200
    # 现行会话仍锚定 SES-OK，影子被识别并排除
    assert progress2["current_session_no"] == "SES-OK"
    assert progress2["shadow_count"] == 1
    assert progress2["shadow_sessions"][0]["session_no"] == "SES-SHADOW-ROGUE"
    assert progress2["reconciled"] is False
    # 乙侧假绿防护：哪怕存在违规影子，冷却期依旧不得预亮
    assert progress2["next_round"]["prelight"] is False
    assert progress2["next_round"]["blocked"] is True

    st, report = call("GET", "/api/reopen/reconcile", ck)
    assert st == 200
    assert report["consistent"] is False
    assert report["remaining_seconds"] == COOLDOWN
    assert report["edges"]["session_main"]["shadow_count"] == 1
    assert report["edges"]["parts_progress"]["prelight"] is False
    assert any("影子" in issue for issue in report["issues"])

    # 清掉影子后三方恢复账实一致
    with connect() as conn:
        conn.execute("DELETE FROM shard_session WHERE session_no='SES-SHADOW-ROGUE'")
        conn.commit()
    st, report2 = call("GET", "/api/reopen/reconcile", ck)
    assert report2["consistent"] is True
    assert report2["issues"] == []


# ---------------------------------------------------------------------------
# 争用失败测：会话列表 + 策略附页两路并发同键争抢
# ---------------------------------------------------------------------------

def test_contention_two_ui_surfaces_simultaneous(frozen_env):
    ck = frozen_env["cookies"]
    barrier = threading.Barrier(2)

    def hit(route):
        barrier.wait()
        st, data = call("POST", route, ck, {"bucket": BUCKET, "object_key": KEY})
        assert st == 200
        return data

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_sessions = pool.submit(hit, "/api/sessions/reopen")
        f_buckets = pool.submit(hit, "/api/buckets/reopen")
        r_sessions, r_buckets = f_sessions.result(), f_buckets.result()

    for data in (r_sessions, r_buckets):
        assert data["status"] == "失败"
        assert data["code"] == rg.CODE_ACTIVE
        assert data["remaining_seconds"] == COOLDOWN

    key_n, total, rows = session_counts()
    assert key_n == 1 and total == 2
    assert [r["session_no"] for r in rows] == ["SES-OK"]


def test_contention_four_pairs_both_routes_no_double_write(env):
    ck = env["cookies"]
    pairs = 4
    barrier = threading.Barrier(pairs * 2)

    def hit(i):
        barrier.wait()
        route = "/api/sessions/reopen" if i % 2 == 0 else "/api/buckets/reopen"
        st, data = call("POST", route, ck, {"bucket": BUCKET, "object_key": KEY})
        return st, data

    with ThreadPoolExecutor(max_workers=pairs * 2) as pool:
        results = list(pool.map(hit, range(pairs * 2)))

    assert all(st == 200 and d["code"] == rg.CODE_ACTIVE and d["remaining_seconds"] > 0 for st, d in results)
    key_n, total, _ = session_counts()
    assert key_n == 1 and total == 2


# ---------------------------------------------------------------------------
# 归零放行 + 互斥单赢家 + 两面同时恢复
# ---------------------------------------------------------------------------

def test_after_zero_both_surfaces_release_and_mutex_single_winner(mutable_clock_env):
    ck = mutable_clock_env["cookies"]
    clock = mutable_clock_env["clock"]
    # 播种窗口 300s，拨到真正归零之后
    clock.t += COOLDOWN + 1.0

    st, state = call("GET", "/api/reopen/state", ck)
    assert state["target"]["remaining_seconds"] == 0
    assert state["target"]["reopen_allowed"] is True
    for route in ("/api/sessions/cooldown", "/api/buckets/cooldown"):
        _st, view = call("GET", route, ck)
        assert view["remaining_seconds"] == 0 and view["reopen_allowed"] is True
    st, progress = call("GET", "/api/parts/progress", ck)
    assert progress["next_round"]["prelight"] is True
    assert progress["next_round"]["state"] == "可准备"

    # 8 路并发（覆盖全部入口别名）争抢同一对象键的新会话槽位
    routes = REOPEN_ROUTES
    n = 8
    barrier = threading.Barrier(n)

    def hit(i):
        barrier.wait()
        st, data = call("POST", routes[i % len(routes)], ck, {"bucket": BUCKET, "object_key": KEY})
        return data

    with ThreadPoolExecutor(max_workers=n) as pool:
        results = list(pool.map(hit, range(n)))

    winners = [d for d in results if d.get("status") == "成功"]
    losers = [d for d in results if d.get("status") == "失败"]
    assert len(winners) == 1, results
    winner = winners[0]
    assert winner["session_no"] == "SES-OK-R2"
    assert winner["key_session_count"] == 2
    assert len(losers) == n - 1
    assert all(d["code"] == rg.CODE_ACTIVE and d["remaining_seconds"] == COOLDOWN for d in losers)

    key_n, total, rows = session_counts()
    assert key_n == 2
    assert [r["session_no"] for r in rows] == ["SES-OK", "SES-OK-R2"]

    # 赢家已重新上膛：紧接着会话列表与策略附页两路并发必须再次双双驳回
    barrier2 = threading.Barrier(2)

    def pair(i):
        barrier2.wait()
        route = ["/api/sessions/reopen", "/api/buckets/reopen"][i]
        _st, data = call("POST", route, ck, {"bucket": BUCKET, "object_key": KEY})
        return data

    with ThreadPoolExecutor(max_workers=2) as pool:
        pair_results = list(pool.map(pair, range(2)))
    assert all(d["code"] == rg.CODE_ACTIVE and d["remaining_seconds"] == COOLDOWN for d in pair_results)
    key_n, total, _ = session_counts()
    assert key_n == 2 and total == 3  # SES-OK / SES-GAP / SES-OK-R2

    st, report = call("GET", "/api/reopen/reconcile", ck)
    assert report["consistent"] is True
    assert report["edges"]["session_main"]["current_session_no"] == "SES-OK-R2"
    assert report["edges"]["bucket_book"]["bucket_exists"] is True
    assert report["edges"]["parts_progress"]["prelight"] is False


# ---------------------------------------------------------------------------
# 冷却窗口并发争用吞吐压测：零失败 + 达标吞吐
# ---------------------------------------------------------------------------

def test_stress_cooldown_contention_zero_failures_and_throughput(env):
    ck = env["cookies"]
    n_requests = 300
    workers = 16
    routes = ["/api/sessions/reopen", "/api/buckets/reopen"]
    barrier = threading.Barrier(workers)
    errors = []

    def one(i):
        if i < workers:
            barrier.wait()
        route = routes[i % 2]
        status, data = call("POST", route, ck, {"bucket": BUCKET, "object_key": KEY})
        if status != 200 or data.get("code") != rg.CODE_ACTIVE or int(data.get("remaining_seconds") or 0) <= 0:
            errors.append((i, status, data))
        return status

    start = time.perf_counter()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        statuses = list(pool.map(one, range(n_requests)))
    elapsed = time.perf_counter() - start
    rps = n_requests / elapsed

    assert not errors, errors[:3]
    assert all(s == 200 for s in statuses)
    # 保守达标线：本机 WAL 实测约 200+ RPS，留足 CI/慢盘余量
    assert elapsed < 20.0, f"压测耗时过长: {elapsed:.2f}s"
    assert rps >= 25.0, f"吞吐不达标: {rps:.1f} req/s"

    key_n, total, _ = session_counts()
    assert key_n == 1 and total == 2
    with connect() as conn:
        blocked = conn.execute(
            "SELECT COUNT(*) AS c FROM reopen_event WHERE result='rejected_cooldown'"
        ).fetchone()["c"]
    assert blocked >= n_requests


# ---------------------------------------------------------------------------
# 三页前端契约：冷却原因 / 一致秒数钩子 / 不预亮标记 / 脚本接线
# ---------------------------------------------------------------------------

def test_three_pages_carry_cooldown_contract(env):
    ck = env["cookies"]
    page_markers = {
        "/sessions.html": [
            'id="reopen-card"', 'id="reopen-cooldown"', 'id="btn-reopen-session"',
            "重开会话", "防重放冷却", KEY, "/static/js/pages/sessions.js",
        ],
        "/buckets.html": [
            'id="policy-appendix"', 'id="policy-cooldown"', 'id="btn-reopen-bucket"',
            "桶册登记策略附页", "同键重开槽位", KEY, "/static/js/pages/buckets.js",
        ],
        "/parts.html": [
            'id="progress-card"', 'id="parts-progress"', 'id="btn-progress-reconcile"',
            'id="btn-reopen-parts"', "下一轮字节流写入准备态", KEY,
            "/static/js/pages/parts.js",
        ],
    }
    for path, markers in page_markers.items():
        status, body, ctype, *_ = handle("GET", path, None, ck, {})
        assert status == 200 and "html" in ctype
        text = body.decode("utf-8")
        for marker in markers:
            assert marker in text, (path, marker)

    assets = {
        "/static/js/common.js": ["renderCooldownBox", "startCooldownPoll", "renderProgressBox", "data-cooldown-remaining"],
        "/static/js/pages/sessions.js": ["/api/sessions/reopen", "data-row-reopen", "startCooldownPoll"],
        "/static/js/pages/buckets.js": ["/api/buckets/reopen", "policy-cooldown"],
        "/static/js/pages/parts.js": ["/api/parts/progress", "renderProgressBox", "prelight"],
        "/static/css/objshard.css": ["cooldown-box", "progress-bar", "btn-reopen"],
    }
    for path, markers in assets.items():
        status, body, _ctype, *_ = handle("GET", path, None, {}, {})
        assert status == 200, path
        text = body.decode("utf-8")
        for marker in markers:
            assert marker in text, (path, marker)
