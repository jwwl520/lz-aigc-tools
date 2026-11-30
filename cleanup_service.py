"""
定时清理服务 — cleanup_service.py
模块化后台清理线程，定期删除过期文件：

  - 上传会话目录：超过 UPLOAD_TTL_HOURS 小时自动删除（从最后上传时间算起，默认 2 天）
  - 检测报告文件：超过 REPORT_TTL_HOURS 小时自动删除（默认 7 天）
  - 暂存缓存残留：超过 STAGING_TTL_HOURS 小时自动删除（默认 12 小时）

所有 TTL 均可通过环境变量覆盖，示例：
  LZ_AIGC_UPLOAD_TTL=48    上传文件保留 2 天
  LZ_AIGC_REPORT_TTL=168   报告保留 7 天
  LZ_AIGC_CLEAN_INTERVAL=600  扫描间隔（秒）

用法（main.py lifespan）:
    import cleanup_service
    cleanup_service.start_daemon(
        upload_sessions=...,      # main.py 的 _UPLOAD_SESSIONS
        report_registry=...,      # main.py 的 _report_registry
        stage_pool=...,           # main.py 的 _stage_pool（可选）
    )
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

# ─── 配置 ─────────────────────────────────────────────────────────────────────
UPLOAD_ROOT   = Path(os.environ.get("LZ_AIGC_UPLOAD_ROOT", r"D:\缓存\上传"))
CACHE_ROOT    = Path(os.environ.get("LZ_AIGC_CACHE_ROOT", r"D:\缓存\检测"))

UPLOAD_TTL_HOURS  = float(os.environ.get("LZ_AIGC_UPLOAD_TTL", "48"))     # 上传视频保留 2 天
REPORT_TTL_HOURS  = float(os.environ.get("LZ_AIGC_REPORT_TTL", "168"))    # 报告保留 7 天
STAGING_TTL_HOURS = float(os.environ.get("LZ_AIGC_STAGING_TTL", "12"))
CLEAN_INTERVAL_SEC = float(os.environ.get("LZ_AIGC_CLEAN_INTERVAL", "600"))

_STOP = threading.Event()


def _age_hours(path: Path) -> float:
    """文件/目录最后修改距现在的小时数。"""
    try:
        return (time.time() - path.stat().st_mtime) / 3600
    except OSError:
        return float("inf")


def _rm(path: Path) -> bool:
    """删除文件或目录（静默失败返回 False）。"""
    try:
        if path.is_dir():
            import shutil
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)
        return True
    except Exception:
        return False


def cleanup_uploads(upload_sessions: dict | None = None) -> int:
    """删除过期的上传会话目录，并同步清理会话表。"""
    cnt = 0
    if not UPLOAD_ROOT.is_dir():
        return cnt
    for child in UPLOAD_ROOT.iterdir():
        if not child.is_dir():
            continue
        if _age_hours(child) > UPLOAD_TTL_HOURS:
            if _rm(child):
                cnt += 1
                if upload_sessions is not None and child.name in upload_sessions:
                    del upload_sessions[child.name]
    # 会话表里残留但目录已不存在的也清掉
    if upload_sessions is not None:
        stale = [sid for sid, s in upload_sessions.items()
                 if not Path(s.get("path", "")).is_dir()]
        for sid in stale:
            del upload_sessions[sid]
    return cnt


def cleanup_reports(report_registry: dict | None = None) -> int:
    """删除过期的报告文件，并同步清理注册表。"""
    cnt = 0
    if not report_registry:
        return cnt
    stale_ids = []
    for rid, html_path in list(report_registry.items()):
        p = Path(html_path)
        if not p.exists():
            stale_ids.append(rid)
            continue
        if _age_hours(p) > REPORT_TTL_HOURS:
            if _rm(p):
                cnt += 1
            stale_ids.append(rid)
    for rid in stale_ids:
        report_registry.pop(rid, None)
    return cnt


def cleanup_staging(stage_pool: dict | None = None) -> int:
    """清理暂存缓存目录残留（含引用计数池中已失效的条目）。"""
    cnt = 0
    if stage_pool is not None:
        stale_keys = []
        for key, (staged, _count) in list(stage_pool.items()):
            if not Path(staged).exists():
                stale_keys.append(key)
            elif _age_hours(Path(staged)) > STAGING_TTL_HOURS:
                if _rm(Path(staged)):
                    cnt += 1
                stale_keys.append(key)
        for key in stale_keys:
            stage_pool.pop(key, None)

    if CACHE_ROOT.is_dir():
        for child in CACHE_ROOT.iterdir():
            if child.is_dir() and _age_hours(child) > STAGING_TTL_HOURS:
                if _rm(child):
                    cnt += 1
    return cnt


def run_once(upload_sessions=None, report_registry=None, stage_pool=None) -> dict:
    """执行一轮清理，返回各分类删除数量。"""
    result = {
        "uploads_deleted": cleanup_uploads(upload_sessions),
        "reports_deleted": cleanup_reports(report_registry),
        "staging_deleted": cleanup_staging(stage_pool),
    }
    return result


def _loop(upload_sessions, report_registry, stage_pool) -> None:
    """后台循环，定期扫描清理。"""
    while not _STOP.is_set():
        try:
            r = run_once(upload_sessions, report_registry, stage_pool)
            total = sum(r.values())
            if total:
                print(f"[清理] 上传:{r['uploads_deleted']} 报告:{r['reports_deleted']} 暂存:{r['staging_deleted']}")
        except Exception as exc:
            print(f"[清理] 异常: {exc}")
        _STOP.wait(CLEAN_INTERVAL_SEC)


def start_daemon(upload_sessions=None, report_registry=None, stage_pool=None) -> threading.Thread:
    """启动后台清理线程（daemon，进程退出自动结束）。"""
    t = threading.Thread(
        target=_loop,
        args=(upload_sessions, report_registry, stage_pool),
        daemon=True,
        name="cleanup-service",
    )
    t.start()
    return t
