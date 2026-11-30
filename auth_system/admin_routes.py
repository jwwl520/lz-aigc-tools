"""管理后台路由 — 仅管理员可访问。

接口清单：
  GET  /admin                              管理后台页面
  GET  /api/admin/users                    用户列表
  POST /api/admin/users                    新增用户（不传密码则自动生成随机密码）
  POST /api/admin/users/{id}/status        启用/禁用用户
  POST /api/admin/users/{id}/reset-password 重置密码（返回新随机密码）
  GET  /api/admin/logs                     访问日志查询（用户/路径/日期/分页）
  GET  /api/admin/history                  检测历史查询（管理员看所有人的）
"""
from __future__ import annotations

import sqlite3
import time
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from . import auth_db, auth_service

router = APIRouter()

_BASE_DIR = Path(__file__).parent


def _json(status: int, **payload) -> JSONResponse:
    return JSONResponse(status_code=status, content=payload)


def _require_admin(request: Request):
    """返回 (user, None) 或 (None, 错误响应)。"""
    user = auth_service.get_session_user(request)
    if not user:
        return None, _json(401, ok=False, detail="未登录或登录已过期")
    if user.get("role") != "admin":
        return None, _json(403, ok=False, detail="需要管理员权限")
    return user, None


@router.get("/admin", response_class=HTMLResponse)
async def admin_page(request: Request):
    user = auth_service.get_session_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    if user.get("role") != "admin":
        return RedirectResponse(url="/monitor", status_code=302)
    return HTMLResponse((_BASE_DIR / "admin.html").read_text(encoding="utf-8"))


@router.get("/api/admin/users")
async def admin_users(request: Request):
    _, err = _require_admin(request)
    if err:
        return err
    return {"ok": True, "users": auth_db.list_users()}


@router.post("/api/admin/users")
async def admin_create_user(request: Request):
    _, err = _require_admin(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        return _json(400, ok=False, detail="请求格式错误")

    username = str(body.get("username") or "").strip()
    role = "admin" if body.get("role") == "admin" else "user"
    password = str(body.get("password") or "").strip() or auth_db.gen_password(12)

    if not username or len(username) > 32 or any(ch.isspace() for ch in username):
        return _json(400, ok=False, detail="用户名不合法（1-32 个字符，不能含空格）")
    if len(password) < 8:
        return _json(400, ok=False, detail="密码至少 8 位")
    try:
        uid = auth_db.create_user(username, password, role=role, must_change=True)
    except sqlite3.IntegrityError:
        return _json(400, ok=False, detail=f"用户名已存在：{username}")
    return {"ok": True, "id": uid, "username": username,
            "role": role, "password": password}


@router.post("/api/admin/users/{user_id}/status")
async def admin_set_status(user_id: int, request: Request):
    me, err = _require_admin(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        return _json(400, ok=False, detail="请求格式错误")
    status = str(body.get("status") or "")
    if status not in ("active", "disabled"):
        return _json(400, ok=False, detail="status 只能是 active 或 disabled")
    target = auth_db.get_user_by_id(user_id)
    if not target:
        return _json(404, ok=False, detail="用户不存在")
    if target["id"] == me["id"]:
        return _json(400, ok=False, detail="不能修改自己的状态")
    if status == "disabled" and target.get("role") == "admin":
        active_admins = sum(1 for u in auth_db.list_users()
                            if u.get("role") == "admin" and u.get("status") == "active")
        if active_admins <= 1:
            return _json(400, ok=False, detail="至少保留一个启用的管理员")
    auth_db.set_status(user_id, status)
    return {"ok": True, "username": target["username"], "status": status}


@router.post("/api/admin/users/{user_id}/reset-password")
async def admin_reset_password(user_id: int, request: Request):
    _, err = _require_admin(request)
    if err:
        return err
    target = auth_db.get_user_by_id(user_id)
    if not target:
        return _json(404, ok=False, detail="用户不存在")
    pwd = auth_db.gen_password(12)
    auth_db.reset_password(user_id, pwd, must_change=True)
    return {"ok": True, "username": target["username"], "password": pwd}


def _parse_date(text: str, end_of_day: bool = False) -> float | None:
    """'YYYY-MM-DD' → 时间戳（本地时区）；无效返回 None。"""
    text = (text or "").strip()
    if not text:
        return None
    try:
        dt = datetime.strptime(text, "%Y-%m-%d")
        ts = dt.timestamp()
        return ts + 86400 if end_of_day else ts
    except ValueError:
        return None


@router.get("/api/admin/logs")
async def admin_logs(request: Request, username: str = "", path: str = "",
                     date_from: str = "", date_to: str = "",
                     page: int = 1, page_size: int = 50):
    _, err = _require_admin(request)
    if err:
        return err
    page = max(1, int(page))
    page_size = max(10, min(200, int(page_size)))
    rows, total = auth_db.query_access_logs(
        username_like=username.strip() or None,
        path_like=path.strip() or None,
        ts_from=_parse_date(date_from),
        ts_to=_parse_date(date_to, end_of_day=True),
        limit=page_size,
        offset=(page - 1) * page_size,
    )
    return {"ok": True, "total": total, "page": page,
            "page_size": page_size, "rows": rows}


@router.get("/api/admin/history")
async def admin_history(request: Request, username: str = "", feature: str = "",
                        days: int = 7, page: int = 1, page_size: int = 50):
    _, err = _require_admin(request)
    if err:
        return err
    page = max(1, int(page))
    page_size = max(10, min(200, int(page_size)))
    user_id = None
    if username.strip():
        u = auth_db.get_user_by_name(username.strip())
        if not u:
            return {"ok": True, "total": 0, "page": page,
                    "page_size": page_size, "rows": []}
        user_id = u["id"]
    days = max(1, min(365, int(days)))
    rows, total = auth_db.query_task_history(
        user_id=user_id,
        feature=feature.strip() or None,
        days=days,
        limit=page_size,
        offset=(page - 1) * page_size,
    )
    return {"ok": True, "total": total, "page": page,
            "page_size": page_size, "rows": rows}
