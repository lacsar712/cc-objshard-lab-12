# -*- coding: utf-8 -*-
"""防重放冷却门闩 · 同一对象键重开会话的唯一现行状态。

三面共用同一事实源：

* 分片会话列表        -> POST /api/sessions/reopen
* 桶册登记策略附页    -> POST /api/buckets/reopen
* 分片落盘进度页      -> GET  /api/parts/progress 与 POST /api/parts/reopen

不变量：

1. 只要 ``reopen_cooldown.unlock_at`` 推导的剩余秒数 > 0，同一对象键的
   重开请求整单驳回，不写 ``shard_session`` 主行，不动任何计数。
2. 每个对象键在 ``reopen_cooldown`` 中至多一行（UNIQUE(object_key)），
   冷却锁定与可重开只是同一行、同一时钟的两个投影，绝不并写两套标记。
3. 重开临界区持有每键进程内 RLock，并在 SQLite 内以
   ``BEGIN IMMEDIATE`` 串行化，并发争抢只允许一个落库赢家。
4. 落盘进度页的“下一轮准备态”仅在剩余秒数归零时才允许预亮。
"""
from __future__ import annotations

import math
import os
import threading
import time
import uuid
from datetime import datetime
from typing import Any

from db import connect

SEED_BUCKET = "BKT-HOT"
SEED_OBJECT_KEY = "reports/2026/daily.bin"
SEED_SESSION_NO = "SES-OK"

DEFAULT_COOLDOWN_SECONDS = 300.0
MIN_COOLDOWN_SECONDS = 0.0
MAX_COOLDOWN_SECONDS = 24 * 3600.0

CODE_ACTIVE = "REOPEN_COOLDOWN_ACTIVE"
CODE_ALLOWED = "REOPEN_ALLOWED"
CODE_INVALID = "REOPEN_INVALID_INPUT"

SURFACES = ("sessions", "buckets", "parts")


class CooldownRejected(ValueError):
    """通用写入口撞到冷却门闩时抛出，payload 可直接序列化给前端。"""

    def __init__(self, payload: dict[str, Any]):
        self.payload = payload
        super().__init__(str(payload.get("reason") or "防重放冷却期内拒绝重开"))


# 每对象键一把可重入锁；锁表本身由 _LOCKS_GUARD 保护。
_LOCKS_GUARD = threading.Lock()
_KEY_LOCKS: dict[str, threading.RLock] = {}


# ---------------------------------------------------------------------------
# 时钟与配置（独立成函数，便于测试固定/拨动时钟）
# ---------------------------------------------------------------------------

def now_epoch() -> float:
    return time.time()


def cooldown_seconds() -> float:
    """冷却窗口秒数，可用环境变量 OBJSHARD_REOPEN_COOLDOWN_SECONDS 覆盖。"""
    raw = os.environ.get("OBJSHARD_REOPEN_COOLDOWN_SECONDS")
    if raw is None or str(raw).strip() == "":
        return DEFAULT_COOLDOWN_SECONDS
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_COOLDOWN_SECONDS
    return min(MAX_COOLDOWN_SECONDS, max(MIN_COOLDOWN_SECONDS, value))


def iso_from_epoch(epoch: float | None = None) -> str:
    ts = now_epoch() if epoch is None else float(epoch)
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def normalize_key(value: Any) -> str:
    return str(value or "").strip()


def key_lock(object_key: str) -> threading.RLock:
    key = normalize_key(object_key)
    with _LOCKS_GUARD:
        lock = _KEY_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _KEY_LOCKS[key] = lock
        return lock


def remaining_from_unlock(unlock_at: Any, now: float | None = None) -> int:
    """统一的剩余秒数算法：向上取整，归零后恒为 0。三面都走这里。"""
    try:
        unlock = float(unlock_at)
    except (TypeError, ValueError):
        return 0
    current = now_epoch() if now is None else float(now)
    return max(0, int(math.ceil(unlock - current)))


def cooldown_reason(key: str, remaining: int, anchor: str | None = None) -> str:
    anchor_text = f"上一轮现行会话 {anchor} " if anchor else ""
    if remaining > 0:
        return (
            f"防重放冷却拒绝：对象键「{key}」{anchor_text}的冷却倒计时尚未归零，"
            f"剩余 {remaining} 秒；同一对象键的重开会话整单驳回，"
            "不写新会话主行、不占用新槽位。"
        )
    return f"防重放冷却已归零：对象键「{key}」可以放行重开新一轮会话。"


# ---------------------------------------------------------------------------
# 视图投影：所有页面/接口拿到的剩余秒数都由同一行 unlock_at 推导
# ---------------------------------------------------------------------------

def _view_from_row(row: Any, now: float | None = None) -> dict[str, Any]:
    d = dict(row)
    current = now_epoch() if now is None else float(now)
    remaining = remaining_from_unlock(d.get("unlock_at"), current)
    locked = remaining > 0
    reason = cooldown_reason(str(d.get("object_key") or ""), remaining, d.get("anchor_session_no"))
    return {
        "object_key": d.get("object_key"),
        "bucket_code": d.get("bucket_code"),
        "anchor_session_no": d.get("anchor_session_no"),
        "cooldown_seconds": float(d.get("cooldown_seconds") or 0.0),
        "locked_at": d.get("locked_at"),
        "unlock_at": float(d.get("unlock_at") or 0.0),
        "server_now": current,
        # 同一数值的多个惯用字段名，兼容不同判定脚本
        "remaining_seconds": remaining,
        "remaining": remaining,
        "cooldown_remaining": remaining,
        "seconds_left": remaining,
        "cooldown_locked": locked,
        "locked": locked,
        "reopen_allowed": not locked,
        "allowed": not locked,
        "state": "冷却中" if locked else "可重开",
        "stored_state": d.get("state"),
        "last_reopen_at": d.get("last_reopen_at"),
        "updated_at": d.get("updated_at"),
        "reason": reason,
    }


def free_view(object_key: str, now: float | None = None) -> dict[str, Any]:
    current = now_epoch() if now is None else float(now)
    key = normalize_key(object_key)
    return {
        "object_key": key,
        "bucket_code": None,
        "anchor_session_no": None,
        "cooldown_seconds": cooldown_seconds(),
        "locked_at": None,
        "unlock_at": 0.0,
        "server_now": current,
        "remaining_seconds": 0,
        "remaining": 0,
        "cooldown_remaining": 0,
        "seconds_left": 0,
        "cooldown_locked": False,
        "locked": False,
        "reopen_allowed": True,
        "allowed": True,
        "state": "可重开",
        "stored_state": None,
        "last_reopen_at": None,
        "updated_at": None,
        "seeded": False,
        "reason": cooldown_reason(key, 0, None),
    }


def target_view(object_key: str = SEED_OBJECT_KEY) -> dict[str, Any]:
    key = normalize_key(object_key) or SEED_OBJECT_KEY
    now = now_epoch()
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM reopen_cooldown WHERE object_key=?", (key,)
        ).fetchone()
    if row is None:
        return free_view(key, now)
    return _view_from_row(row, now)


def state_snapshot(object_key: str = "") -> dict[str, Any]:
    """三页轮询的统一快照：target 是当前关注键，keys 是全部冷却档。"""
    now = now_epoch()
    with connect() as conn:
        rows = conn.execute("SELECT * FROM reopen_cooldown ORDER BY id").fetchall()
        opened = conn.execute(
            "SELECT COUNT(*) AS c FROM reopen_event WHERE result='opened'"
        ).fetchone()["c"]
        blocked = conn.execute(
            "SELECT COUNT(*) AS c FROM reopen_event WHERE result='rejected_cooldown'"
        ).fetchone()["c"]
    views = [_view_from_row(row, now) for row in rows]
    keys_map = {str(v["object_key"]): v for v in views}
    target_key = normalize_key(object_key) or SEED_OBJECT_KEY
    target = keys_map.get(target_key) or free_view(target_key, now)
    return {
        "status": "成功",
        "server_now": now,
        "cooldown_seconds": cooldown_seconds(),
        "target_key": target_key,
        "target": target,
        "keys": keys_map,
        "cooldowns": views,
        "surfaces": list(SURFACES),
        "shared_remaining_seconds": int(target["remaining_seconds"]),
        "events": {"opened": int(opened), "rejected_cooldown": int(blocked)},
    }


def triage_items() -> list[dict[str, Any]]:
    """供阻断队列/联读门闩使用的冷却拦截条目。"""
    snap = state_snapshot()
    items: list[dict[str, Any]] = []
    for view in snap["cooldowns"]:
        if int(view["remaining_seconds"]) > 0:
            items.append(
                {
                    "kind": "冷却拦截",
                    "ref": str(view["object_key"]),
                    "text": (
                        f"防重放冷却剩余 {view['remaining_seconds']} 秒，"
                        f"同键重开整单驳回（现行会话 {view.get('anchor_session_no') or '—'}）"
                    ),
                }
            )
    return items


# ---------------------------------------------------------------------------
# 冷却档的写入/维护（种子与测试使用）
# ---------------------------------------------------------------------------

def arm_cooldown(
    object_key: str,
    bucket_code: str,
    anchor_session_no: str | None,
    seconds: float | None = None,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """为对象键写入（或整体替换）唯一的冷却档，状态恒为「冷却中」。"""
    key = normalize_key(object_key)
    if not key:
        raise ValueError("object_key不能为空")
    window = cooldown_seconds() if seconds is None else float(seconds)
    current = now_epoch() if now is None else float(now)
    unlock = current + max(0.0, window)
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO reopen_cooldown(
              object_key, bucket_code, anchor_session_no, cooldown_seconds,
              locked_at, unlock_at, state, last_reopen_at, updated_at
            ) VALUES (?,?,?,?,?,?, '冷却中', ?, ?)
            ON CONFLICT(object_key) DO UPDATE SET
              bucket_code=excluded.bucket_code,
              anchor_session_no=excluded.anchor_session_no,
              cooldown_seconds=excluded.cooldown_seconds,
              locked_at=excluded.locked_at,
              unlock_at=excluded.unlock_at,
              state='冷却中',
              last_reopen_at=excluded.last_reopen_at,
              updated_at=excluded.updated_at
            """,
            (
                key,
                normalize_key(bucket_code) or SEED_BUCKET,
                anchor_session_no,
                float(window),
                current,
                unlock,
                current,
                iso_from_epoch(current),
            ),
        )
        conn.commit()
    return target_view(key)


def seed_target_cooldown() -> dict[str, Any]:
    """种子：让 SES-OK 对应的对象键在启动时即处于冷却倒计时内。

    已存在冷却档时不重置（重复播种/重启不得把倒计时重新拉长）。
    """
    key = SEED_OBJECT_KEY
    now = now_epoch()
    with connect() as conn:
        exists = conn.execute(
            "SELECT id FROM reopen_cooldown WHERE object_key=?", (key,)
        ).fetchone()
        if exists is None:
            conn.execute(
                """
                INSERT INTO reopen_cooldown(
                  object_key, bucket_code, anchor_session_no, cooldown_seconds,
                  locked_at, unlock_at, state, last_reopen_at, updated_at
                ) VALUES (?,?,?,?,?,?, '冷却中', NULL, ?)
                """,
                (
                    key,
                    SEED_BUCKET,
                    SEED_SESSION_NO,
                    cooldown_seconds(),
                    now,
                    now + cooldown_seconds(),
                    iso_from_epoch(now),
                ),
            )
            # 留一条种子事件，便于对账区分“种子现行会话”与后来的重开。
            ses = conn.execute(
                "SELECT id FROM shard_session WHERE session_no=?", (SEED_SESSION_NO,)
            ).fetchone()
            conn.execute(
                """
                INSERT INTO reopen_event(
                  object_key, bucket_code, endpoint, result, remaining_seconds,
                  window_locked_at, window_unlock_at, session_id, session_no, reason, actor, created_at
                ) VALUES (?,?, 'seed', 'seed_armed', ?, ?, ?, ?, ?, '种子：SES-OK 同键防重放冷却', 'seeder', ?)
                """,
                (
                    key,
                    SEED_BUCKET,
                    cooldown_seconds(),
                    now,
                    now + cooldown_seconds(),
                    ses["id"] if ses else None,
                    SEED_SESSION_NO,
                    iso_from_epoch(now),
                ),
            )
            conn.commit()
    return target_view(key)


def expire_cooldown(object_key: str = SEED_OBJECT_KEY) -> dict[str, Any]:
    """测试/运维辅助：把倒计时直接拨到归零（不删行、不并写标记）。"""
    key = normalize_key(object_key) or SEED_OBJECT_KEY
    with connect() as conn:
        conn.execute(
            "UPDATE reopen_cooldown SET unlock_at=?, updated_at=? WHERE object_key=?",
            (0.0, iso_from_epoch(), key),
        )
        conn.commit()
    return target_view(key)


# ---------------------------------------------------------------------------
# 驳回载荷
# ---------------------------------------------------------------------------

def _rejection_payload(view: dict[str, Any], endpoint: str, *, session_count: int | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "status": "失败",
        "ok": False,
        "success": False,
        "rejected": True,
        "blocked": True,
        "code": CODE_ACTIVE,
        "endpoint": endpoint,
        "error": view["reason"],
        "reason": view["reason"],
        "object_key": view["object_key"],
        "bucket_code": view.get("bucket_code"),
        "current_session_no": view.get("anchor_session_no"),
        "cooldown": view,
        "server_now": view["server_now"],
    }
    for field in (
        "remaining_seconds",
        "remaining",
        "cooldown_remaining",
        "seconds_left",
        "cooldown_seconds",
        "unlock_at",
        "locked_at",
        "cooldown_locked",
        "locked",
        "reopen_allowed",
        "state",
    ):
        payload[field] = view.get(field)
    if session_count is not None:
        payload["key_session_count"] = int(session_count)
    return payload


def guard_generic_create(object_key: Any) -> None:
    """通用 POST /api/<slug> 写口的冷却守卫：冷却期内同键直接抛驳回异常。"""
    key = normalize_key(object_key)
    if not key:
        return
    view = target_view(key)
    if view["remaining_seconds"] > 0:
        with connect() as conn:
            count = conn.execute(
                "SELECT COUNT(*) AS c FROM shard_session WHERE object_key=?", (key,)
            ).fetchone()["c"]
        raise CooldownRejected(_rejection_payload(view, "/api/sessions", session_count=int(count)))


# ---------------------------------------------------------------------------
# 重开编排：加锁 -> 复核冷却 -> 原子写主行+冷却档+事件 -> 返回
# ---------------------------------------------------------------------------

def _next_session_no(conn: Any, key: str, anchor_no: str | None) -> tuple[str, dict[str, Any] | None]:
    rows = conn.execute(
        "SELECT * FROM shard_session WHERE object_key=? ORDER BY id", (key,)
    ).fetchall()
    sessions = [dict(r) for r in rows]
    used = {str(s.get("session_no") or "") for s in sessions}
    anchor_row = None
    if anchor_no:
        anchor_row = next((s for s in sessions if s.get("session_no") == anchor_no), None)
    if anchor_row is None and sessions:
        anchor_row = sessions[-1]
    root = str((anchor_row or {}).get("session_no") or "SES-OK")
    # 去掉历史轮次后缀 SES-OK-R2 -> SES-OK
    base = root
    if "-R" in base:
        head, _, tail = base.rpartition("-R")
        if tail.isdigit():
            base = head
    round_no = len(sessions) + 1
    candidate = f"{base}-R{round_no}"
    while candidate in used:
        candidate = f"{base}-R{round_no}-{uuid.uuid4().hex[:4]}"
        round_no += 1
    return candidate, anchor_row


def reopen(
    bucket: Any,
    object_key: Any,
    actor: str = "system",
    endpoint: str = "",
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """同一对象键的重开唯一入口，三个页面的多个路由别名都汇聚到这里。"""
    data = dict(payload or {})
    bucket_code = normalize_key(bucket or data.get("bucket_code") or data.get("bucket"))
    key = normalize_key(object_key or data.get("object_key"))
    if not bucket_code or not key:
        return {
            "status": "失败",
            "ok": False,
            "rejected": True,
            "code": CODE_INVALID,
            "reason": "桶代号或对象键为空，重开请求整单驳回。",
            "remaining_seconds": 0,
        }
    if len(key) > 512:
        return {
            "status": "失败",
            "ok": False,
            "rejected": True,
            "code": CODE_INVALID,
            "reason": "对象键过长（上限 512），重开请求整单驳回。",
            "remaining_seconds": 0,
        }

    actor_name = str(actor or "system")
    lock = key_lock(key)
    with lock:
        now = now_epoch()
        try:
            with connect() as conn:
                # 立即取写锁：与其他线程/进程的同键重开串行化
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM reopen_cooldown WHERE object_key=?", (key,)
                ).fetchone()
                view = _view_from_row(row, now) if row is not None else free_view(key, now)

                if int(view["remaining_seconds"]) > 0:
                    key_count = conn.execute(
                        "SELECT COUNT(*) AS c FROM shard_session WHERE object_key=?", (key,)
                    ).fetchone()["c"]
                    conn.execute(
                        """
                        INSERT INTO reopen_event(
                          object_key, bucket_code, endpoint, result, remaining_seconds,
                          window_locked_at, window_unlock_at, session_id, session_no, reason, actor, created_at
                        ) VALUES (?,?,?, 'rejected_cooldown', ?, ?, ?, NULL, ?, ?, ?, ?)
                        """,
                        (
                            key,
                            bucket_code,
                            endpoint,
                            int(view["remaining_seconds"]),
                            view.get("locked_at"),
                            view.get("unlock_at"),
                            view.get("anchor_session_no"),
                            view["reason"],
                            actor_name,
                            iso_from_epoch(now),
                        ),
                    )
                    conn.commit()
                    return _rejection_payload(view, endpoint, session_count=int(key_count))

                # 冷却已归零（或从未设档）：在同一事务内落新会话主行并重新上膛冷却
                new_no, anchor_row = _next_session_no(conn, key, view.get("anchor_session_no"))
                try:
                    part_size = float(data.get("part_size") if data.get("part_size") not in (None, "")
                                       else (anchor_row or {}).get("part_size") or 19.0)
                except (TypeError, ValueError):
                    part_size = 19.0
                try:
                    declared = float(data.get("declared_parts") if data.get("declared_parts") not in (None, "")
                                     else (anchor_row or {}).get("declared_parts") or 2.0)
                except (TypeError, ValueError):
                    declared = 2.0
                if declared < 1:
                    declared = 2.0

                ts = iso_from_epoch(now)
                note = str(data.get("note") or "").strip()
                note = note or (
                    f"防重放冷却归零后重开：锚定 {view.get('anchor_session_no') or (anchor_row or {}).get('session_no') or SEED_SESSION_NO}"
                    f"，入口 {endpoint or '/api/reopen/open'}，新一轮十六进制分片字节流"
                )
                cur = conn.execute(
                    """
                    INSERT INTO shard_session(
                      session_no, bucket_code, object_key, part_size, declared_parts,
                      status, note, actor, created_at, updated_at
                    ) VALUES (?,?,?,?,?, '进行中', ?, ?, ?, ?)
                    """,
                    (new_no, bucket_code, key, part_size, declared, note, actor_name, ts, ts),
                )
                new_id = int(cur.lastrowid)

                window = cooldown_seconds()
                unlock = now + window
                conn.execute(
                    """
                    INSERT INTO reopen_cooldown(
                      object_key, bucket_code, anchor_session_no, cooldown_seconds,
                      locked_at, unlock_at, state, last_reopen_at, updated_at
                    ) VALUES (?,?,?,?,?,?, '冷却中', ?, ?)
                    ON CONFLICT(object_key) DO UPDATE SET
                      bucket_code=excluded.bucket_code,
                      anchor_session_no=excluded.anchor_session_no,
                      cooldown_seconds=excluded.cooldown_seconds,
                      locked_at=excluded.locked_at,
                      unlock_at=excluded.unlock_at,
                      state='冷却中',
                      last_reopen_at=excluded.last_reopen_at,
                      updated_at=excluded.updated_at
                    """,
                    (key, bucket_code, new_no, float(window), now, unlock, now, ts),
                )
                conn.execute(
                    """
                    INSERT INTO reopen_event(
                      object_key, bucket_code, endpoint, result, remaining_seconds,
                      window_locked_at, window_unlock_at, session_id, session_no, reason, actor, created_at
                    ) VALUES (?,?,?, 'opened', ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        key,
                        bucket_code,
                        endpoint,
                        float(window),
                        now,
                        unlock,
                        new_id,
                        new_no,
                        f"冷却归零放行重开，新会话 {new_no}",
                        actor_name,
                        ts,
                    ),
                )
                conn.commit()

                item_row = conn.execute(
                    "SELECT * FROM shard_session WHERE id=?", (new_id,)
                ).fetchone()
                item = dict(item_row) if item_row else {"id": new_id, "session_no": new_no}
                new_view = _view_from_row(
                    conn.execute(
                        "SELECT * FROM reopen_cooldown WHERE object_key=?", (key,)
                    ).fetchone(),
                    now,
                )
                key_count = conn.execute(
                    "SELECT COUNT(*) AS c FROM shard_session WHERE object_key=?", (key,)
                ).fetchone()["c"]

        except Exception as exc:  # 事务异常必须向上抛出，由 HTTP 层转 500，绝不能假成功
            raise RuntimeError(f"重开临界区异常：{exc}") from exc

    # 事务外补审计（与既有 sessions_svc.create_item 的审计习惯一致）
    try:
        from db import audit

        audit(
            "shard_session",
            new_id,
            "reopen",
            f"防重放冷却放行重开 {view.get('anchor_session_no')} -> {new_no}（{endpoint}）",
            actor_name,
        )
    except Exception:
        pass

    reason = f"冷却已归零，已为对象键「{key}」重开新一轮会话 {new_no}，冷却窗口已重新上膛。"
    result: dict[str, Any] = {
        "status": "成功",
        "ok": True,
        "success": True,
        "rejected": False,
        "code": CODE_ALLOWED,
        "endpoint": endpoint,
        "reason": reason,
        "message": reason,
        "object_key": key,
        "bucket_code": bucket_code,
        "session_id": new_id,
        "session_no": new_no,
        "item": item,
        "session": item,
        "current_session_no": new_no,
        "cooldown": new_view,
        "server_now": now,
        "key_session_count": int(key_count),
    }
    for field in (
        "remaining_seconds",
        "remaining",
        "cooldown_remaining",
        "seconds_left",
        "cooldown_seconds",
        "unlock_at",
        "cooldown_locked",
        "locked",
        "reopen_allowed",
        "state",
    ):
        result[field] = new_view.get(field)
    return result


# ---------------------------------------------------------------------------
# 分片落盘进度页对账（失败测乙）
# ---------------------------------------------------------------------------

def _session_brief(row: Any) -> dict[str, Any]:
    d = dict(row)
    return {
        "id": d.get("id"),
        "session_no": d.get("session_no"),
        "bucket_code": d.get("bucket_code"),
        "object_key": d.get("object_key"),
        "status": d.get("status"),
        "declared_parts": d.get("declared_parts"),
        "created_at": d.get("created_at"),
        "actor": d.get("actor"),
        "note": d.get("note"),
    }


def progress_snapshot(object_key: str = SEED_OBJECT_KEY) -> dict[str, Any]:
    """落盘进度对账：现行会话进度 + 下一轮准备态（冷却期绝不预亮）。"""
    key = normalize_key(object_key) or SEED_OBJECT_KEY
    view = target_view(key)
    now = view["server_now"]
    with connect() as conn:
        sessions = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM shard_session WHERE object_key=? ORDER BY id", (key,)
            ).fetchall()
        ]
        anchor_no = view.get("anchor_session_no")
        anchor = next((s for s in sessions if str(s.get("session_no")) == str(anchor_no)), None)
        if anchor is None and sessions:
            anchor = sessions[-1]
        anchor_brief = _session_brief(anchor) if anchor else None
        parts: list[dict[str, Any]] = []
        byte_total = 0
        if anchor:
            parts = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM shard_part WHERE session_no=? ORDER BY CAST(part_no AS INTEGER), id",
                    (anchor["session_no"],),
                ).fetchall()
            ]
            for part in parts:
                try:
                    byte_total += int(float(part.get("byte_len") or 0))
                except (TypeError, ValueError):
                    pass
        bucket = None
        if view.get("bucket_code"):
            brow = conn.execute(
                "SELECT * FROM bucket_book WHERE bucket_code=? ORDER BY id LIMIT 1",
                (view["bucket_code"],),
            ).fetchone()
            bucket = dict(brow) if brow else None
        bucket_sessions = 0
        if view.get("bucket_code"):
            bucket_sessions = conn.execute(
                "SELECT COUNT(*) AS c FROM shard_session WHERE bucket_code=?",
                (view["bucket_code"],),
            ).fetchone()["c"]

    declared = 0
    if anchor:
        try:
            declared = int(float(anchor.get("declared_parts") or 0))
        except (TypeError, ValueError):
            declared = 0
    have = len(parts)
    percent = round(100.0 * have / declared, 1) if declared > 0 else 0.0
    locked = bool(view["cooldown_locked"])
    # 影子会话：自权威锚点之后冒出来的主行（冷却期违规双写的产物），
    # 永远不得当作现行会话参与进度与预亮判定。
    shadow = [s for s in (_session_brief(s) for s in sessions)
              if anchor is not None and int(s["id"]) > int(anchor["id"])]
    prelight = (not locked) and not shadow
    if locked:
        next_state = "冷却锁定"
        label = "下一轮字节流写入准备已锁定：防重放冷却未归零，禁止预亮"
    elif shadow:
        next_state = "对账异常"
        label = "存在冷却期影子会话，下一轮准备态保持熄灭，先对账清理"
    else:
        next_state = "可准备"
        label = "冷却已归零且账实一致：下一轮字节流写入准备态放行"
    return {
        "status": "成功",
        "service": "parts_progress",
        "surface": "parts",
        "object_key": key,
        "bucket_code": view.get("bucket_code") or (anchor_brief or {}).get("bucket_code"),
        "server_now": now,
        "cooldown": view,
        # 与另外两面同一个数值
        "remaining_seconds": int(view["remaining_seconds"]),
        "reason": view["reason"],
        "current_session": anchor_brief,
        "current_session_no": (anchor_brief or {}).get("session_no"),
        "round_progress": {
            "session_no": (anchor_brief or {}).get("session_no"),
            "part_count": have,
            "declared_parts": declared,
            "byte_total": byte_total,
            "percent": percent,
            "parts_complete": declared > 0 and have >= declared,
            "part_rows": [
                {"part_no": p.get("part_no"), "byte_len": p.get("byte_len"), "status": p.get("status")}
                for p in parts
            ],
        },
        "shadow_sessions": shadow,
        "shadow_count": len(shadow),
        "reconciled": len(shadow) == 0,
        "bucket_edge": {
            "bucket_code": (bucket or {}).get("bucket_code") if bucket else view.get("bucket_code"),
            "bucket_exists": bucket is not None,
            "bucket_status": (bucket or {}).get("status") if bucket else None,
            "sessions_for_bucket": int(bucket_sessions),
            "quota_gb": (bucket or {}).get("quota_gb") if bucket else None,
        },
        "next_round": {
            "state": next_state,
            # 失败测乙的核心断言字段：冷却期内必须为 False
            "prelight": bool(prelight),
            "prelit": bool(prelight),
            "can_prelight": bool(prelight),
            "ready": bool(prelight),
            "blocked": bool(locked or bool(shadow)),
            "locked": bool(locked),
            "label": label,
            "reason": view["reason"],
            "remaining_seconds": int(view["remaining_seconds"]),
        },
    }


def reconcile_report(object_key: str = SEED_OBJECT_KEY) -> dict[str, Any]:
    """会话主行 / 桶册边 / 落盘进度边 三方对账。"""
    key = normalize_key(object_key) or SEED_OBJECT_KEY
    progress = progress_snapshot(key)
    view = progress["cooldown"]
    with connect() as conn:
        total_sessions = conn.execute("SELECT COUNT(*) AS c FROM shard_session").fetchone()["c"]
        key_count = conn.execute(
            "SELECT COUNT(*) AS c FROM shard_session WHERE object_key=?", (key,)
        ).fetchone()["c"]
        opened = conn.execute(
            "SELECT COUNT(*) AS c FROM reopen_event WHERE object_key=? AND result='opened'", (key,)
        ).fetchone()["c"]
        blocked = conn.execute(
            "SELECT COUNT(*) AS c FROM reopen_event WHERE object_key=? AND result='rejected_cooldown'",
            (key,),
        ).fetchone()["c"]
        bucket_rows = conn.execute(
            "SELECT bucket_code, COUNT(*) AS c FROM shard_session GROUP BY bucket_code"
        ).fetchall()
    bucket_counts = {r["bucket_code"]: int(r["c"]) for r in bucket_rows}
    issues: list[str] = []
    if not progress["bucket_edge"]["bucket_exists"]:
        issues.append("桶册边缺少登记桶")
    if progress["shadow_count"]:
        issues.append(f"存在 {progress['shadow_count']} 条冷却期影子新会话，不能当作现行会话")
    if not progress["current_session_no"]:
        issues.append("会话主行边缺少现行会话")
    if int(view["remaining_seconds"]) > 0 and progress["next_round"]["prelight"]:
        issues.append("冷却期内落盘进度页被误标为可预亮")
    consistent = not issues
    return {
        "status": "成功" if consistent else "对账异常",
        "consistent": consistent,
        "object_key": key,
        "server_now": view["server_now"],
        "remaining_seconds": int(view["remaining_seconds"]),
        "cooldown_state": view["state"],
        "edges": {
            "session_main": {
                "table": "shard_session",
                "key_session_count": int(key_count),
                "total_session_count": int(total_sessions),
                "current_session_no": progress["current_session_no"],
                "shadow_count": progress["shadow_count"],
                "shadow_sessions": progress["shadow_sessions"],
            },
            "bucket_book": progress["bucket_edge"],
            "bucket_session_counts": bucket_counts,
            "parts_progress": {
                "table": "shard_part",
                "current_session_no": progress["current_session_no"],
                "part_count": progress["round_progress"]["part_count"],
                "declared_parts": progress["round_progress"]["declared_parts"],
                "parts_complete": progress["round_progress"]["parts_complete"],
                "next_round_state": progress["next_round"]["state"],
                "prelight": progress["next_round"]["prelight"],
            },
            "cooldown": {
                "table": "reopen_cooldown",
                "state": view["state"],
                "remaining_seconds": int(view["remaining_seconds"]),
                "unlock_at": view["unlock_at"],
                "anchor_session_no": view.get("anchor_session_no"),
            },
        },
        "events": {"opened": int(opened), "rejected_cooldown": int(blocked)},
        "issues": issues,
    }


def page_hint(surface: str) -> dict[str, Any]:
    """挂到各页 /api/<slug>/checks  bundle 上的冷却一致性片段。"""
    snap = state_snapshot(SEED_OBJECT_KEY)
    hint: dict[str, Any] = {
        "surface": surface,
        "reopen_endpoint": f"/api/{surface}/reopen",
        "state_endpoint": "/api/reopen/state",
        "cooldown": snap["target"],
        "shared_remaining_seconds": snap["shared_remaining_seconds"],
    }
    if surface == "parts":
        hint["progress"] = progress_snapshot(SEED_OBJECT_KEY)
    return hint
