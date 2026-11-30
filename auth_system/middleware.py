"""全局中间件 — 鉴权 + 访问日志。

AuthMiddleware：
  - API 未登录  → 401 JSON {"ok": false, "detail": "未登录或登录已过期"}
  - 页面未登录  → 302 跳转 /login
  - 白名单：登录页、登录/登出 API、favicon；OPTIONS 预检直接放行
  - 已登录用户挂到 request.state.user（供后续访问日志/归属使用）

AccessLogMiddleware：
  - 记录每次请求：用户 / IP / 方法 / 路径 / 状态码 / 耗时
  - 高频轮询接口与重复请求自动跳过，避免日志爆炸
  - 日志写入失败不影响业务
"""
from __future__ import annotations

import time

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse, RedirectResponse

from . import auth_db, auth_service

# 无需登录即可访问的路径（精确匹配）
PUBLIC_EXACT = {
    "/login",
    "/api/auth/login",
    "/api/auth/logout",
    "/favicon.ico",
}


def _is_public(path: str) -> bool:
    return path in PUBLIC_EXACT


class AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        path = request.url.path
        # CORS 预检与白名单直接放行
        if request.method == "OPTIONS" or _is_public(path):
            return await call_next(request)

        user = auth_service.get_session_user(request)
        if user is None:
            if path.startswith("/api/"):
                return JSONResponse(
                    status_code=401,
                    content={"ok": False, "detail": "未登录或登录已过期"},
                )
            return RedirectResponse(url="/login", status_code=302)

        request.state.user = user
        return await call_next(request)


# ─── 访问日志 ────────────────────────────────────────────────────────────────
# 高频轮询接口：不写日志（避免日志爆炸）
_SKIP_EXACT = {
    "/favicon.ico",
    "/api/tasks/active",
    "/api/subtitle/jobs",
    "/api/subtitle/poll",
    "/api/video/border-results",
    "/api/video/border-results-light",
}
_SKIP_PREFIXES = (
    "/api/upload/list/",              # 上传列表轮询
    "/api/drama/status/",             # 任务进度
    "/api/flash/status/",
    "/api/subtitle-position/status/",
)

# 相同 (用户, 方法, 路径) 在该秒数内只记一条
_DEDUPE_WINDOW_SEC = 300
_last_logged: dict[tuple, float] = {}


def _should_skip(path: str) -> bool:
    if path in _SKIP_EXACT:
        return True
    return any(path.startswith(p) for p in _SKIP_PREFIXES)


def _should_dedupe(user_id, method: str, path: str) -> bool:
    key = (user_id, method, path)
    now = time.time()
    last = _last_logged.get(key, 0)
    if now - last < _DEDUPE_WINDOW_SEC:
        return True
    _last_logged[key] = now
    # 防止字典无限增长
    if len(_last_logged) > 5000:
        cutoff = now - _DEDUPE_WINDOW_SEC
        for k in [k for k, v in _last_logged.items() if v < cutoff]:
            _last_logged.pop(k, None)
    return False


def _client_ip(request) -> str:
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else ""


class AccessLogMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        start = time.perf_counter()
        response = await call_next(request)
        try:
            path = request.url.path
            if request.method != "OPTIONS" and not _should_skip(path):
                user = getattr(request.state, "user", None)
                username = (user or {}).get("username") or \
                           getattr(request.state, "auth_username", None)
                user_id = (user or {}).get("id")
                # 仅对 GET 请求去重；登录、提交、删除等操作一律记录
                skip = (request.method == "GET"
                        and _should_dedupe(user_id, request.method, path))
                if not skip:
                    auth_db.log_access(
                        user_id=user_id,
                        username=username,
                        ip=_client_ip(request),
                        method=request.method,
                        path=path,
                        status=getattr(response, "status_code", 0),
                        cost_ms=int((time.perf_counter() - start) * 1000),
                    )
        except Exception as _e:
            print(f"[访问日志] 写入失败: {_e}")
        return response
