"""
任务注册中心 — task_registry.py
跨用户/跨会话统一任务视图，从各模块 store 聚合活跃任务。

供 main.py /api/tasks/active 轮询，前端处理进度 Tab 展示。
"""
from __future__ import annotations

import time
from pathlib import Path


def _project_name(raw_path: str | None) -> str:
    if not raw_path:
        return ""
    try:
        return Path(raw_path).name or raw_path
    except Exception:
        return ""


def collect_active(  # noqa: C901
    border_store: dict,
    drama_store: dict,
    flash_jobs: dict,
    subtitle_jobs: dict,
    spos_store: dict | None = None,
) -> list[dict]:
    """从各模块 store 聚合所有活跃/最近任务，返回统一列表。"""
    tasks: list[dict] = []
    now = time.time()

    # ── 字幕位置检测 ──
    if spos_store:
        for sid, sp in spos_store.items():
            tasks.append({
                "task_id":      sid,
                "project":      _project_name(sp.get("report_path", "")) or _project_name(sp.get("current_file", "")),
                "type":         "spos",
                "source":       "local",
                "status":       "running" if sp.get("running") else ("done" if sp.get("report_path") else "failed"),
                "progress":     int(sp.get("done", 0) / max(sp.get("total", 1), 1) * 100),
                "total":        sp.get("total", 0),
                "done":         sp.get("done", 0),
                "current_file": sp.get("current_file", ""),
                "step":         "字幕位置检测",
                "error":        sp.get("error", ""),
                "elapsed":      0,
            })

    # ── 黑边检测 ──
    for bid, b in border_store.items():
        if bid.startswith("__manual__"):
            proj = _project_name(b.get("path", ""))
        else:
            proj = b.get("task_name", "")
        tasks.append({
            "task_id":      bid,
            "project":      proj,
            "type":         "border",
            "source":       "local",
            "status":       "running" if b.get("running") else ("done" if b.get("ok") else "failed"),
            "progress":     int(b.get("done", 0) / max(b.get("total", 1), 1) * 100),
            "total":        b.get("total", 0),
            "done":         b.get("done", 0),
            "current_file": b.get("current_file", ""),
            "step":         "黑边检测",
            "error":        "",
            "elapsed":      round(now - b.get("updated_at", now), 1) if b.get("running") else 0,
        })

    # ── 短剧拆解 ──
    for did, d in drama_store.items():
        tasks.append({
            "task_id":      did,
            "project":      _project_name(d.get("report_path", "")),
            "type":         "drama",
            "source":       "local",
            "status":       "running" if d.get("running") else ("done" if d.get("report_path") else "failed"),
            "progress":     int(d.get("done", 0) / max(d.get("total", 1), 1) * 100),
            "total":        d.get("total", 0),
            "done":         d.get("done", 0),
            "current_file": d.get("current_file", ""),
            "step":         "短剧拆解",
            "error":        d.get("error", ""),
            "elapsed":      0,
        })

    # ── 闪帧检测 ──
    for fid, f in flash_jobs.items():
        tasks.append({
            "task_id":      fid,
            "project":      _project_name(f.get("path", "")),
            "type":         "flash",
            "source":       "local",
            "status":       "running" if f.get("running") else "done",
            "progress":     int(f.get("done", 0) / max(f.get("total", 1), 1) * 100),
            "total":        f.get("total", 0),
            "done":         f.get("done", 0),
            "current_file": f.get("current_file", ""),
            "step":         "闪帧检测",
            "error":        f.get("error", ""),
            "elapsed":      0,
        })

    # ── 字幕翻译 ──
    for jid, j in subtitle_jobs.items():
        if j.get("status") in ("pending", "running"):
            tasks.append({
                "task_id":      jid,
                "project":      _project_name(j.get("file_path", "")),
                "type":         "subtitle",
                "source":       "local",
                "status":       j.get("status", "running"),
                "progress":     j.get("progress", 0),
                "total":        1,
                "done":         1 if j.get("progress", 0) >= 100 else 0,
                "current_file": Path(j.get("file_path", "")).name,
                "step":         j.get("step", "字幕翻译"),
                "error":        j.get("error", ""),
                "elapsed":      round(now - j.get("created_at", now), 1),
            })

    # 按时间排序
    tasks.sort(key=lambda t: t.get("elapsed", 0), reverse=True)
    return tasks


def get_active_projects(tasks: list[dict]) -> list[str]:
    """提取正在运行的项目名列表。"""
    projects: dict[str, bool] = {}
    for t in tasks:
        if t["status"] == "running" and t["project"]:
            projects[t["project"]] = True
    return list(projects.keys())


def stop_all_submit(
    border_store: dict,
    drama_store: dict,
    flash_jobs: dict,
) -> int:
    """将所有运行中的异步任务标记为停止。返回停止数量。"""
    cnt = 0
    for s in [border_store, drama_store, flash_jobs]:
        for v in s.values():
            if v.get("running"):
                v["running"] = False
                cnt += 1
    return cnt

