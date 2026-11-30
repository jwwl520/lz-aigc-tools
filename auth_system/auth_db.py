"""
账号系统数据库层 — auth_db.py

SQLite 存储：
  - users        用户账号（PBKDF2 加盐密码、角色、状态）
  - access_logs  访问日志（谁在何时访问了什么，保留 30 天）
  - task_history 任务历史（检测记录，保留 7 天）

用法（main.py）：
    import auth_db
    auth_db.init_db()                       # 启动时初始化建表
    pwd = auth_db.ensure_admin()            # 首次启动自动创建 admin 并返回初始密码
"""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import sqlite3
import threading
import time
from pathlib import Path

# ─── 配置 ─────────────────────────────────────────────────────────────────────
DB_PATH = Path(os.environ.get("LZ_AIGC_DB", r"D:\缓存\账号\auth.db"))
_ITERATIONS = 200_000          # PBKDF2 迭代次数
ACCESS_LOG_TTL_DAYS = 30       # 访问日志保留天数
TASK_HISTORY_TTL_DAYS = 7      # 任务历史保留天数

_lock = threading.RLock()


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


# ─── 初始化 ───────────────────────────────────────────────────────────────────
def init_db() -> None:
    """建库建表（幂等，可重复调用）。"""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with _lock, _conn() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            username        TEXT UNIQUE NOT NULL,
            password_hash   TEXT NOT NULL,
            salt            TEXT NOT NULL,
            role            TEXT NOT NULL DEFAULT 'user',
            status          TEXT NOT NULL DEFAULT 'active',
            must_change_pwd INTEGER NOT NULL DEFAULT 1,
            created_at      REAL NOT NULL,
            last_login_at   REAL
        );

        CREATE TABLE IF NOT EXISTS access_logs (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id    INTEGER,
            username   TEXT,
            ip         TEXT,
            method     TEXT,
            path       TEXT,
            status     INTEGER,
            cost_ms    INTEGER,
            created_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_access_logs_time ON access_logs(created_at);
        CREATE INDEX IF NOT EXISTS idx_access_logs_user ON access_logs(user_id);

        CREATE TABLE IF NOT EXISTS task_history (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id     INTEGER,
            username    TEXT,
            feature     TEXT,
            path        TEXT,
            total       INTEGER DEFAULT 0,
            problems    INTEGER DEFAULT 0,
            summary     TEXT,
            report_url  TEXT,
            started_at  REAL,
            finished_at REAL
        );
        CREATE INDEX IF NOT EXISTS idx_task_history_time ON task_history(finished_at);
        CREATE INDEX IF NOT EXISTS idx_task_history_user ON task_history(user_id);
        """)


# ─── 密码哈希 ────────────────────────────────────────────────────────────────
def hash_password(password: str, salt: str | None = None) -> tuple[str, str]:
    """返回 (password_hash, salt)，均为 hex 字符串。"""
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                             bytes.fromhex(salt), _ITERATIONS)
    return dk.hex(), salt


def verify_password(password: str, password_hash: str, salt: str) -> bool:
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                             bytes.fromhex(salt), _ITERATIONS)
    return hmac.compare_digest(dk.hex(), password_hash)


def gen_password(length: int = 12) -> str:
    """生成随机初始密码（大小写字母+数字，去除易混淆字符）。"""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789"
    return "".join(secrets.choice(alphabet) for _ in range(length))


# ─── 用户 CRUD ───────────────────────────────────────────────────────────────
def _row_to_user(row: sqlite3.Row | None) -> dict | None:
    return dict(row) if row else None


def create_user(username: str, password: str, role: str = "user",
                must_change: bool = True) -> int:
    """创建用户，返回 user_id。用户名重复会抛 sqlite3.IntegrityError。"""
    pwd_hash, salt = hash_password(password)
    with _lock, _conn() as conn:
        cur = conn.execute(
            """INSERT INTO users (username, password_hash, salt, role,
                                  status, must_change_pwd, created_at)
               VALUES (?, ?, ?, ?, 'active', ?, ?)""",
            (username.strip(), pwd_hash, salt, role,
             1 if must_change else 0, time.time()),
        )
        return int(cur.lastrowid)


def get_user_by_name(username: str) -> dict | None:
    with _lock, _conn() as conn:
        return _row_to_user(conn.execute(
            "SELECT * FROM users WHERE username = ?", (username.strip(),)
        ).fetchone())


def get_user_by_id(user_id: int) -> dict | None:
    with _lock, _conn() as conn:
        return _row_to_user(conn.execute(
            "SELECT * FROM users WHERE id = ?", (user_id,)
        ).fetchone())


def list_users() -> list[dict]:
    with _lock, _conn() as conn:
        rows = conn.execute(
            "SELECT id, username, role, status, must_change_pwd, "
            "created_at, last_login_at FROM users ORDER BY id"
        ).fetchall()
        return [dict(r) for r in rows]


def set_status(user_id: int, status: str) -> None:
    """status: active | disabled"""
    with _lock, _conn() as conn:
        conn.execute("UPDATE users SET status = ? WHERE id = ?", (status, user_id))


def reset_password(user_id: int, new_password: str,
                   must_change: bool = True) -> None:
    pwd_hash, salt = hash_password(new_password)
    with _lock, _conn() as conn:
        conn.execute(
            "UPDATE users SET password_hash = ?, salt = ?, must_change_pwd = ? "
            "WHERE id = ?",
            (pwd_hash, salt, 1 if must_change else 0, user_id),
        )


def change_password(user_id: int, new_password: str) -> None:
    pwd_hash, salt = hash_password(new_password)
    with _lock, _conn() as conn:
        conn.execute(
            "UPDATE users SET password_hash = ?, salt = ?, must_change_pwd = 0 "
            "WHERE id = ?",
            (pwd_hash, salt, user_id),
        )


def update_last_login(user_id: int) -> None:
    with _lock, _conn() as conn:
        conn.execute("UPDATE users SET last_login_at = ? WHERE id = ?",
                     (time.time(), user_id))


def count_users() -> int:
    with _lock, _conn() as conn:
        return int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])


def ensure_admin(username: str = "admin") -> str | None:
    """首次启动时创建默认管理员，返回随机初始密码；已存在则返回 None。"""
    if get_user_by_name(username):
        return None
    pwd = gen_password(12)
    create_user(username, pwd, role="admin", must_change=True)
    return pwd


# ─── 访问日志 ────────────────────────────────────────────────────────────────
def log_access(user_id: int | None, username: str | None, ip: str,
               method: str, path: str, status: int, cost_ms: int) -> None:
    with _lock, _conn() as conn:
        conn.execute(
            """INSERT INTO access_logs
               (user_id, username, ip, method, path, status, cost_ms, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (user_id, username, ip, method, path, status, cost_ms, time.time()),
        )


def query_access_logs(*, user_id: int | None = None,
                      username_like: str | None = None,
                      path_like: str | None = None,
                      ts_from: float | None = None,
                      ts_to: float | None = None,
                      limit: int = 50, offset: int = 0) -> tuple[list[dict], int]:
    """查询访问日志，返回 (rows, total)。"""
    where, args = [], []
    if user_id is not None:
        where.append("user_id = ?"); args.append(user_id)
    if username_like:
        where.append("username LIKE ?"); args.append(f"%{username_like}%")
    if path_like:
        where.append("path LIKE ?"); args.append(f"%{path_like}%")
    if ts_from is not None:
        where.append("created_at >= ?"); args.append(ts_from)
    if ts_to is not None:
        where.append("created_at <= ?"); args.append(ts_to)
    cond = ("WHERE " + " AND ".join(where)) if where else ""
    with _lock, _conn() as conn:
        total = int(conn.execute(
            f"SELECT COUNT(*) FROM access_logs {cond}", args).fetchone()[0])
        rows = conn.execute(
            f"SELECT * FROM access_logs {cond} ORDER BY created_at DESC "
            f"LIMIT ? OFFSET ?", args + [limit, offset]).fetchall()
        return [dict(r) for r in rows], total


def cleanup_old_access_logs(days: int = ACCESS_LOG_TTL_DAYS) -> int:
    cutoff = time.time() - days * 86400
    with _lock, _conn() as conn:
        cur = conn.execute("DELETE FROM access_logs WHERE created_at < ?", (cutoff,))
        return cur.rowcount


# ─── 任务历史 ────────────────────────────────────────────────────────────────
def add_task_history(*, user_id: int | None, username: str | None,
                     feature: str, path: str, total: int = 0,
                     problems: int = 0, summary: str = "",
                     report_url: str = "",
                     started_at: float | None = None,
                     finished_at: float | None = None) -> int:
    with _lock, _conn() as conn:
        cur = conn.execute(
            """INSERT INTO task_history
               (user_id, username, feature, path, total, problems, summary,
                report_url, started_at, finished_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (user_id, username, feature, path, total, problems, summary,
             report_url, started_at or time.time(), finished_at or time.time()),
        )
        return int(cur.lastrowid)


def query_task_history(*, user_id: int | None = None,
                       feature: str | None = None,
                       days: int = TASK_HISTORY_TTL_DAYS,
                       limit: int = 50, offset: int = 0) -> tuple[list[dict], int]:
    """查询任务历史（默认最近 7 天），返回 (rows, total)。"""
    where, args = ["finished_at >= ?"], [time.time() - days * 86400]
    if user_id is not None:
        where.append("user_id = ?"); args.append(user_id)
    if feature:
        where.append("feature = ?"); args.append(feature)
    cond = "WHERE " + " AND ".join(where)
    with _lock, _conn() as conn:
        total = int(conn.execute(
            f"SELECT COUNT(*) FROM task_history {cond}", args).fetchone()[0])
        rows = conn.execute(
            f"SELECT * FROM task_history {cond} ORDER BY finished_at DESC "
            f"LIMIT ? OFFSET ?", args + [limit, offset]).fetchall()
        return [dict(r) for r in rows], total


def cleanup_old_task_history(days: int = TASK_HISTORY_TTL_DAYS) -> int:
    cutoff = time.time() - days * 86400
    with _lock, _conn() as conn:
        cur = conn.execute("DELETE FROM task_history WHERE finished_at < ?", (cutoff,))
        return cur.rowcount
