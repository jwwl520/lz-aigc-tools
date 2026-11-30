"""会话服务 — 基于 HMAC-SHA256 签名的 Cookie 会话（无第三方依赖）。

Token 结构： base64url(json_payload) + "." + hex(hmac_sha256(payload))
Payload：   {uid, username, role, mcp(是否需改密), exp(过期时间戳)}

密钥管理：
  - 环境变量 LZ_AIGC_SECRET 优先
  - 否则使用与数据库同目录的 secret.key（首次自动生成 32 字节随机密钥）
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path

from . import auth_db

COOKIE_NAME = "lz_session"
SESSION_TTL_SEC = 7 * 86400          # 记住我 7 天
_SECRET_PATH = Path(os.environ.get(
    "LZ_AIGC_SECRET_FILE",
    str(Path(auth_db.DB_PATH).parent / "secret.key"),
))


def _load_secret() -> bytes:
    env = os.environ.get("LZ_AIGC_SECRET")
    if env:
        return env.encode("utf-8")
    if _SECRET_PATH.is_file():
        return _SECRET_PATH.read_bytes()
    _SECRET_PATH.parent.mkdir(parents=True, exist_ok=True)
    key = secrets.token_bytes(32)
    _SECRET_PATH.write_bytes(key)
    return key


def _b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64d(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


# ─── Token 生成与校验 ────────────────────────────────────────────────────────
def make_token(user: dict, remember: bool = True) -> str:
    """根据用户记录生成签名 token。"""
    payload = {
        "uid": user["id"],
        "username": user["username"],
        "role": user["role"],
        "mcp": int(user.get("must_change_pwd") or 0),
        "exp": int(time.time() + (SESSION_TTL_SEC if remember else 12 * 3600)),
        "rmb": 1 if remember else 0,
    }
    body = _b64e(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = hmac.new(_load_secret(), body.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


def verify_token(token: str | None) -> dict | None:
    """校验 token，返回 payload；无效或过期返回 None。"""
    if not token or "." not in token:
        return None
    body, _, sig = token.rpartition(".")
    expect = hmac.new(_load_secret(), body.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expect):
        return None
    try:
        payload = json.loads(_b64d(body).decode("utf-8"))
    except Exception:
        return None
    if int(payload.get("exp") or 0) < time.time():
        return None
    return payload


def get_session_user(request) -> dict | None:
    """从请求 Cookie 中解析当前登录用户（返回 users 表的最新记录）。

    会校验用户状态（被禁用立即失效）与 token 本身。
    """
    token = request.cookies.get(COOKIE_NAME)
    payload = verify_token(token)
    if not payload:
        return None
    user = auth_db.get_user_by_id(int(payload.get("uid") or 0))
    if not user or user.get("status") != "active":
        return None
    # must_change_pwd 以数据库为准
    user["_token_remember"] = bool(payload.get("rmb"))
    return user


def set_session_cookie(response, user: dict, remember: bool = True) -> None:
    token = make_token(user, remember=remember)
    response.set_cookie(
        COOKIE_NAME,
        token,
        max_age=SESSION_TTL_SEC if remember else None,
        httponly=True,
        samesite="lax",
        path="/",
    )


def clear_session_cookie(response) -> None:
    response.delete_cookie(COOKIE_NAME, path="/")
