"""认证 API — 登录 / 登出 / 改密 / 当前用户。

路由清单：
  GET  /login                       登录页面
  POST /api/auth/login              {username, password, remember}
  POST /api/auth/logout             登出（清 Cookie）
  GET  /api/auth/me                 当前登录用户
  POST /api/auth/change-password    {old_password, new_password}（需登录）
"""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse

from . import auth_db, auth_service

router = APIRouter()

_BASE_DIR = Path(__file__).parent


def _json(status: int, **payload) -> JSONResponse:
    return JSONResponse(status_code=status, content=payload)


@router.get("/login", response_class=HTMLResponse)
async def login_page():
    return (_BASE_DIR / "login.html").read_text(encoding="utf-8")


@router.post("/api/auth/login")
async def auth_login(request: Request):
    try:
        body = await request.json()
    except Exception:
        return _json(400, ok=False, detail="请求格式错误")
    username = str(body.get("username") or "").strip()
    password = str(body.get("password") or "")
    remember = bool(body.get("remember", True))
    if not username or not password:
        return _json(400, ok=False, detail="请输入用户名和密码")

    user = auth_db.get_user_by_name(username)
    if not user or not auth_db.verify_password(
            password, user["password_hash"], user["salt"]):
        return _json(401, ok=False, detail="用户名或密码错误")
    if user.get("status") != "active":
        return _json(403, ok=False, detail="账号已被禁用，请联系管理员")

    auth_db.update_last_login(user["id"])
    request.state.auth_username = user["username"]
    resp = _json(200, ok=True, username=user["username"], role=user["role"],
                 must_change_pwd=bool(user["must_change_pwd"]))
    auth_service.set_session_cookie(resp, user, remember=remember)
    return resp


@router.post("/api/auth/logout")
async def auth_logout():
    resp = _json(200, ok=True)
    auth_service.clear_session_cookie(resp)
    return resp


@router.get("/api/auth/me")
async def auth_me(request: Request):
    user = auth_service.get_session_user(request)
    if not user:
        return _json(401, ok=False, detail="未登录")
    return _json(200, ok=True, username=user["username"], role=user["role"],
                 must_change_pwd=bool(user["must_change_pwd"]))


@router.post("/api/auth/change-password")
async def auth_change_password(request: Request):
    user = auth_service.get_session_user(request)
    if not user:
        return _json(401, ok=False, detail="未登录")
    try:
        body = await request.json()
    except Exception:
        return _json(400, ok=False, detail="请求格式错误")
    old_pwd = str(body.get("old_password") or "")
    new_pwd = str(body.get("new_password") or "")
    if len(new_pwd) < 8:
        return _json(400, ok=False, detail="新密码至少 8 位")
    if new_pwd == old_pwd:
        return _json(400, ok=False, detail="新密码不能与旧密码相同")
    if not auth_db.verify_password(old_pwd, user["password_hash"], user["salt"]):
        return _json(400, ok=False, detail="当前密码错误")

    auth_db.change_password(user["id"], new_pwd)
    fresh = auth_db.get_user_by_id(user["id"])
    resp = _json(200, ok=True, detail="密码修改成功")
    auth_service.set_session_cookie(resp, fresh,
                                    remember=bool(user.get("_token_remember")))
    return resp
