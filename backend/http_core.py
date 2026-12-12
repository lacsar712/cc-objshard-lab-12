# -*- coding: utf-8 -*-
"""Framework-agnostic handlers for the object shard lab."""
from __future__ import annotations

import json
from importlib import import_module
from pathlib import Path
import os
from urllib.parse import unquote_plus

from auth import ensure_users, login, user_of
from db import ensure_db
from seed import seed_data
from session_util import COOKIE, current_user, require_login, require_write
from services.policy import policy_bundle
from services import reopen_gate

FRONTEND = Path(os.environ.get("LAB_FRONTEND") or str(Path(__file__).resolve().parents[1] / "frontend"))


def boot() -> None:
    ensure_users()
    ensure_db()
    seed_data()


def json_bytes(data, status: int = 200):
    return status, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8"


def html_bytes(name: str):
    path = FRONTEND / name
    if not path.is_file():
        return 404, "页面不存在".encode("utf-8"), "text/plain; charset=utf-8"
    return 200, path.read_text(encoding="utf-8").encode("utf-8"), "text/html; charset=utf-8"


def static_bytes(rel: str):
    base = FRONTEND.resolve()
    fp = (FRONTEND / rel).resolve()
    if not fp.is_relative_to(base) or not fp.is_file():
        return 404, b"not found", "text/plain"
    ctype = "application/octet-stream"
    if fp.suffix == ".css":
        ctype = "text/css; charset=utf-8"
    elif fp.suffix == ".js":
        ctype = "application/javascript; charset=utf-8"
    return 200, fp.read_bytes(), ctype


def _finish(triple, cookie=None, clear=None, redir=None):
    status, payload, ctype = triple
    return status, payload, ctype, cookie, clear, redir


def handle(method: str, path: str, body: dict | None, cookies: dict, headers: dict, path_params: dict | None = None):
    class Req:
        pass

    req = Req()
    req.cookies = cookies or {}
    req.headers = headers or {}
    req.json_body = body or {}
    req.query = {}
    if "?" in path:
        path, qs = path.split("?", 1)
        for part in qs.split("&"):
            if "=" in part:
                key, value = part.split("=", 1)
                # 前端对对象键做 encodeURIComponent（/ -> %2F），必须解码，
                # 否则会按编码后的键查不到冷却档而错误回退为“归零可重开”。
                req.query[unquote_plus(key)] = unquote_plus(value)

    if method == "GET" and path == "/login":
        return _finish(html_bytes("login.html"))
    if method == "GET" and path in ("/", ""):
        if not current_user(req):
            return 302, b"", "text/plain", None, None, "/login"
        from services import FIRST_PAGE

        return _finish(html_bytes(f"{FIRST_PAGE}.html"))
    if method == "GET" and path.endswith(".html"):
        if not current_user(req):
            return 302, b"", "text/plain", None, None, "/login"
        return _finish(html_bytes(path.lstrip("/")))
    if method == "GET" and path.startswith("/static/"):
        return _finish(static_bytes(path[len("/static/") :]))

    if method == "POST" and path == "/api/login":
        token = login(str((body or {}).get("username") or ""), str((body or {}).get("password") or ""))
        if not token:
            return _finish(json_bytes({"error": "用户名或密码错误"}, 401))
        return _finish(json_bytes({"ok": True, "user": user_of(token), "token": token}), (COOKIE, token))
    if method == "POST" and path == "/api/logout":
        return _finish(json_bytes({"ok": True}), clear=COOKIE)
    if method == "GET" and path == "/api/me":
        try:
            user = require_login(req)
        except PermissionError:
            return _finish(json_bytes({"error": "未登录"}, 401))
        return _finish(json_bytes({"user": user}))
    if method == "GET" and path == "/api/policy":
        try:
            require_login(req)
        except PermissionError:
            return _finish(json_bytes({"error": "未登录"}, 401))
        return _finish(json_bytes(policy_bundle()))

    # ---- 防重放冷却：分片会话 / 桶册策略附页 / 分片落盘进度 三面共用 ----
    _cooldown_get_routes = {
        "/api/reopen/state": "state",
        "/api/reopen/status": "status",
        "/api/sessions/cooldown": "status",
        "/api/buckets/cooldown": "status",
        "/api/reopen/progress": "progress",
        "/api/parts/progress": "progress",
        "/api/reopen/reconcile": "reconcile",
    }
    if method == "GET" and path in _cooldown_get_routes:
        try:
            require_login(req)
        except PermissionError:
            return _finish(json_bytes({"error": "未登录"}, 401))
        kind = _cooldown_get_routes[path]
        key = str(req.query.get("object_key") or "")
        if kind == "state":
            data = reopen_gate.state_snapshot(key)
        elif kind == "progress":
            data = reopen_gate.progress_snapshot(key or reopen_gate.SEED_OBJECT_KEY)
        elif kind == "reconcile":
            data = reopen_gate.reconcile_report(key or reopen_gate.SEED_OBJECT_KEY)
        else:
            data = reopen_gate.target_view(key or reopen_gate.SEED_OBJECT_KEY)
        return _finish(json_bytes(data))

    _reopen_post_routes = {
        "/api/reopen/open",
        "/api/reopen",
        "/api/sessions/reopen",
        "/api/buckets/reopen",
        "/api/parts/reopen",
        "/api/shard/reopen",
    }
    if method == "POST" and path in _reopen_post_routes:
        try:
            user = require_write(req)
        except PermissionError as exc:
            return _finish(json_bytes({"error": str(exc)}, 403))
        payload = body or {}
        try:
            result = reopen_gate.reopen(
                payload.get("bucket") or payload.get("bucket_code"),
                payload.get("object_key"),
                actor=user["username"],
                endpoint=path,
                payload=payload,
            )
        except Exception as exc:  # 临界区意外异常不得伪装成业务成功
            return _finish(json_bytes({"status": "失败", "code": "REOPEN_ERROR", "reason": "重开处理异常：" + str(exc)}, 500))
        # 业务驳回沿用 /api/shard/* 约定：HTTP 200 + body.status=失败，
        # 结构化载荷中带 code/remaining_seconds/reason 供三面一致渲染。
        return _finish(json_bytes(result))

    from services import GATE_MOD

    gate = import_module(f"services.{GATE_MOD}")
    if method == "GET" and path.startswith("/api/gate/snapshot"):
        try:
            require_login(req)
        except PermissionError:
            return _finish(json_bytes({"error": "未登录"}, 401))
        return _finish(json_bytes(gate.snapshot(req.query.get("ref") or "")))
    if method == "GET" and path == "/api/gate/triage":
        try:
            require_login(req)
        except PermissionError:
            return _finish(json_bytes({"error": "未登录"}, 401))
        return _finish(json_bytes(gate.triage()))
    if method == "GET" and path == "/api/gate/board":
        try:
            require_login(req)
        except PermissionError:
            return _finish(json_bytes({"error": "未登录"}, 401))
        return _finish(json_bytes(gate.board()))
    if method == "POST" and path == "/api/gate/probe":
        try:
            require_login(req)
        except PermissionError:
            return _finish(json_bytes({"error": "未登录"}, 401))
        return _finish(json_bytes(gate.run_probe(body or {})))

    if path.startswith("/api/shard/") and method == "POST":
        try:
            require_login(req)
        except PermissionError:
            return _finish(json_bytes({"error": "未登录"}, 401))
        from services import shard_core

        payload = body or {}
        action = path.rsplit("/", 1)[-1]
        if action == "open":
            result = shard_core.new_upload_id(str(payload.get("bucket") or ""), str(payload.get("object_key") or ""))
        elif action == "accept":
            hx = str(payload.get("hex") or "")
            try:
                data = bytes.fromhex(hx) if hx else b""
            except ValueError:
                result = {"status": "失败", "reason": "分片十六进制无法解析"}
            else:
                declared = payload.get("declared_size")
                result = shard_core.accept_part(
                    payload.get("part_number"),
                    data,
                    is_last=shard_core._as_bool(payload.get("is_last")),
                    declared_size=declared,
                )
        elif action in {"etag", "merge", "probe"}:
            loaded = shard_core.load_parts(payload.get("parts") or [])
            if action == "probe":
                result = shard_core.probe_manifest(payload)
            elif loaded.get("status") != "成功":
                result = loaded
            elif action == "etag":
                result = shard_core.public_dict(
                    shard_core.verify_etag(loaded.get("parts") or [], str(payload.get("expect") or ""))
                )
            else:
                result = shard_core.complete_merge(loaded.get("parts") or [], str(payload.get("expect") or ""))
        elif action == "lifecycle":
            result = shard_core.judge_lifecycle(
                payload.get("abort_days"),
                payload.get("expire_days"),
                payload.get("age_days"),
                payload.get("incomplete"),
                str(payload.get("storage_class") or "标准"),
                payload.get("to_cold_days") or 14,
            )
        else:
            return _finish(json_bytes({"error": "未知分片动作"}, 404))
        return _finish(json_bytes(shard_core.public_dict(result) if isinstance(result, dict) else result))

    from services import API_MAP

    for slug, modname in API_MAP.items():
        base = f"/api/{slug}"
        if path == base and method == "GET":
            try:
                require_login(req)
            except PermissionError:
                return _finish(json_bytes({"error": "未登录"}, 401))
            svc = import_module(f"services.{modname}")
            return _finish(json_bytes({"items": svc.list_items()}))
        if path == base + "/summary" and method == "GET":
            try:
                require_login(req)
            except PermissionError:
                return _finish(json_bytes({"error": "未登录"}, 401))
            svc = import_module(f"services.{modname}")
            return _finish(json_bytes(svc.summarize()))
        if path == base + "/checks" and method == "GET":
            try:
                require_login(req)
            except PermissionError:
                return _finish(json_bytes({"error": "未登录"}, 401))
            svc = import_module(f"services.{modname}")
            return _finish(json_bytes(svc.page_bundle()))
        if path == base and method == "POST":
            try:
                user = require_write(req)
            except PermissionError as exc:
                return _finish(json_bytes({"error": str(exc)}, 403))
            svc = import_module(f"services.{modname}")
            try:
                item = svc.create_item(body or {}, user["username"])
            except reopen_gate.CooldownRejected as exc:
                return _finish(json_bytes(exc.payload, 409))
            except ValueError as exc:
                return _finish(json_bytes({"error": str(exc)}, 400))
            return _finish(json_bytes({"item": item}))
        if path.startswith(base + "/") and path.endswith("/status") and method == "POST":
            try:
                user = require_write(req)
            except PermissionError as exc:
                return _finish(json_bytes({"error": str(exc)}, 403))
            parts = path.strip("/").split("/")
            try:
                item_id = int(parts[2])
            except Exception:
                return _finish(json_bytes({"error": "bad id"}, 400))
            svc = import_module(f"services.{modname}")
            try:
                item = svc.update_status(item_id, str((body or {}).get("status") or ""), user["username"])
            except ValueError as exc:
                return _finish(json_bytes({"error": str(exc)}, 400))
            return _finish(json_bytes({"item": item}))

    return 404, "未找到".encode("utf-8"), "text/plain; charset=utf-8", None, None, None
