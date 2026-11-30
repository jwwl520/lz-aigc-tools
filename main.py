"""LZ AIGC Tools — AI 短剧最终审核检查工具（本地服务）"""
from __future__ import annotations

import os
# 全局禁用 paddle 的 MKL-DNN / PIR 加速引擎，避免遇到 C++ 断言崩溃 (ConvertPirAttribute2RuntimeAttribute)
os.environ["FLAGS_use_mkldnn"] = "0"
os.environ["FLAGS_enable_pir_api"] = "0"

import asyncio
import gc
import json
# 全局禁用 paddle 的 MKL-DNN / PIR 加速引擎，避免遇到 C++ 断言崩溃 (ConvertPirAttribute2RuntimeAttribute)
import time
from contextlib import asynccontextmanager

import subtitle_worker
import video_checker
import border_checker
import shutil
import cover_checker
import flash_checker
import subtitle_position_checker
import task_registry
import cleanup_service
from auth_system import auth_db, auth_routes, admin_routes
from auth_system.middleware import AuthMiddleware, AccessLogMiddleware
from fastapi import FastAPI, HTTPException, Query, UploadFile, File, Form, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from pathlib import Path
from pydantic import BaseModel
import uuid as _uuid


@asynccontextmanager
async def lifespan(app: FastAPI):
    # ── 账号系统初始化 ──
    auth_db.init_db()
    _init_pwd = auth_db.ensure_admin()
    if _init_pwd:
        print("=" * 60)
        print("[账号系统] 首次启动，已创建默认管理员")
        print("  用户名: admin")
        print(f"  初始密码: {_init_pwd}")
        print("  请登录后立即修改密码（仅显示这一次）")
        print("=" * 60)
    asyncio.create_task(subtitle_worker.worker())
    # 启动定时清理服务：上传文件 24h、报告 3h、暂存残留 12h 自动删除
    cleanup_service.start_daemon(
        upload_sessions=_UPLOAD_SESSIONS,
        report_registry=_report_registry,
        stage_pool=_stage_pool,
    )

    # 账号系统数据清理：访问日志 30 天、任务历史 7 天（每小时检查一次）
    async def _auth_cleanup_loop():
        while True:
            try:
                auth_db.cleanup_old_access_logs()
                auth_db.cleanup_old_task_history()
            except Exception:
                pass
            await asyncio.sleep(3600)
    asyncio.create_task(_auth_cleanup_loop())

    # 检测历史收割：每 20 秒把完成的任务写入历史库
    asyncio.create_task(_history_harvester_loop())
    yield


app = FastAPI(title="本地任务触发器", docs_url="/docs", lifespan=lifespan)

app.include_router(auth_routes.router)
app.include_router(admin_routes.router)

# 鉴权中间件（内层：先注册的先被后注册的包裹）
app.add_middleware(AuthMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# 访问日志中间件（最外层：记录包含鉴权拒绝在内的所有请求）
app.add_middleware(AccessLogMiddleware)


@app.exception_handler(OSError)
async def oserror_handler(request, exc: OSError):
    """把文件系统/网络共享访问异常转成友好的 JSON 错误，避免前端收到纯文本 500 页面。"""
    win_err = getattr(exc, "winerror", None)
    if win_err == 1326:
        detail = ("无法访问网络共享目录（用户名或密码不正确）。"
                  "请改用「上传」方式把文件上传到服务器，"
                  "或联系管理员重新配置共享凭据后重启服务。")
    elif win_err in (53, 67):
        detail = ("找不到网络共享路径。"
                  "请确认共享电脑已开机且共享已开启，或改用「上传」方式发送文件。")
    elif isinstance(exc, (FileNotFoundError, NotADirectoryError)):
        detail = f"路径不存在或不是文件夹：{exc.filename or exc}"
    else:
        detail = f"访问路径失败：{exc}"
    return JSONResponse(status_code=400, content={"ok": False, "detail": detail})


@app.exception_handler(Exception)
async def unhandled_exception_handler(request, exc: Exception):
    """兜底异常处理：任何未捕获异常都返回 JSON，避免前端 JSON.parse 失败。"""
    import traceback
    traceback.print_exc()
    return JSONResponse(
        status_code=500,
        content={"ok": False, "detail": f"服务器内部错误：{exc}"},
    )


@app.get("/")
async def index():
    return {"ok": True, "message": "本地任务触发器已启动，端口 8765"}


@app.get("/monitor", response_class=HTMLResponse)
async def monitor_page():
    """实时字幕任务监控面板（在浏览器中独立打开）"""
    return Path(__file__).parent.joinpath("monitor.html").read_text(encoding="utf-8")


@app.get("/api/subtitle/jobs")
async def subtitle_jobs_all(request: Request):
    """返回当前用户可见的字幕任务状态快照（管理员可见全部）"""
    user = _current_user(request)
    jobs = []
    for jid, j in subtitle_worker.sub_jobs.items():
        if not _can_view(user, j):
            continue
        jobs.append({
            "job_id":        jid,
            "status":        j["status"],
            "progress":      j["progress"],
            "step":          j["step"],
            "file_name":     Path(j["file_path"]).name,
            "file_path":     j["file_path"],
            "error":         j["error"],
            "created_at":    j["created_at"],
            "finished_at":   j["finished_at"],
            "segment_count": j["segment_count"],
            "elapsed":       round(time.time() - j["created_at"], 1),
        })
    jobs.sort(key=lambda x: x["created_at"], reverse=True)
    return {"ok": True, "total": len(jobs), "jobs": jobs}


CLIENT_SHARE_ROOT = os.environ.get("LZ_AIGC_SHARE_ROOT", r"\\Jwwl")
CACHE_ROOT = Path(os.environ.get("LZ_AIGC_CACHE_ROOT", r"D:\缓存\检测"))
CACHE_ROOT.mkdir(parents=True, exist_ok=True)
# 本地上传根目录
UPLOAD_ROOT = Path(os.environ.get("LZ_AIGC_UPLOAD_ROOT", r"D:\缓存\上传"))
UPLOAD_ROOT.mkdir(parents=True, exist_ok=True)
CLIENT_STRIP_PREFIXES = tuple(
    p.strip().strip("\\/")
    for p in os.environ.get("LZ_AIGC_STRIP_PREFIXES", "临时").split(",")
    if p.strip().strip("\\/")
)

# 黑边检测结果缓存
_border_store: dict[str, dict] = {}
_report_registry: dict[str, str] = {}  # report_id -> html_file_path
_report_owners: dict[str, dict] = {}   # report_id -> {owner_id, owner_name}
_combined_owners: dict[str, dict] = {} # 合并报告 report_id -> {owner_id, owner_name}


# ─── 账号归属辅助 ─────────────────────────────────────────────────────────────
def _current_user(request) -> dict | None:
    """取中间件挂到 request.state 的当前用户。"""
    return getattr(request.state, "user", None)


def _is_admin(user: dict | None) -> bool:
    return bool(user) and user.get("role") == "admin"


def _owner_fields(user: dict | None) -> dict:
    if not user:
        return {}
    return {"owner_id": user.get("id"), "owner_name": user.get("username", "")}


def _can_view(user: dict | None, entry: dict | None) -> bool:
    """管理员可见全部；普通用户仅见自己创建的任务；无主数据仅管理员可见。"""
    if not entry:
        return False
    if _is_admin(user):
        return True
    uid = entry.get("owner_id")
    return uid is not None and uid == (user or {}).get("id")


def _filter_store(user: dict | None, store: dict) -> dict:
    """按归属过滤 store（管理员原样返回）。"""
    if _is_admin(user):
        return store
    uid = (user or {}).get("id")
    return {k: v for k, v in store.items() if v.get("owner_id") == uid}


def _record_task_history(entry: dict, feature: str, path: str,
                         *, total: int = 0, problems: int = 0,
                         summary: str = "", report_url: str = "") -> None:
    """任务完成时写入检测历史（失败不影响业务）。"""
    try:
        auth_db.add_task_history(
            user_id=entry.get("owner_id"),
            username=entry.get("owner_name"),
            feature=feature,
            path=str(path or ""),
            total=int(total or 0),
            problems=int(problems or 0),
            summary=str(summary or "")[:500],
            report_url=str(report_url or ""),
            started_at=time.time(),
            finished_at=time.time(),
        )
    except Exception:
        pass


def _resolve_client_path(path: str | Path) -> Path:
    """把客户端本地绝对路径映射到共享 UNC 路径；UNC 路径原样返回。"""
    import re

    raw = str(path).strip().strip('"')
    if not raw:
        return Path(raw)
    if raw.startswith("\\\\"):
        return Path(raw)

    normalized = raw.replace("/", "\\")
    match = re.match(r"^[A-Za-z]:\\?(.*)$", normalized)
    if not match:
        return Path(raw)

    tail = match.group(1).lstrip("\\")
    if not tail:
        return Path(CLIENT_SHARE_ROOT)
    parts = list(Path(tail).parts)
    # 常见客户端路径是 D:\临时\审片\...；共享侧通常从“审片/下载”开始。
    while parts and parts[0] in CLIENT_STRIP_PREFIXES:
        parts.pop(0)
    if not parts:
        return Path(CLIENT_SHARE_ROOT)
    return Path(CLIENT_SHARE_ROOT).joinpath(*parts)


# 暂存池：同源路径只复制一次，引用计数归零才真正删除
_stage_pool: dict[str, list] = {}  # resolved_source → [staged_path, refcount]

def _stage_folder(source: Path, tag: str) -> Path:
    """把共享目录复制到本机缓存目录（同源复用），返回缓存根目录。"""
    key = str(source.resolve())
    if key in _stage_pool:
        staged_path, count = _stage_pool[key]
        if staged_path.exists():
            _stage_pool[key][1] = count + 1
            return staged_path
        del _stage_pool[key]

    CACHE_ROOT.mkdir(parents=True, exist_ok=True)
    stage_root = CACHE_ROOT / f"{tag}_{int(time.time() * 1000)}_{os.getpid()}"
    if stage_root.exists():
        shutil.rmtree(stage_root, ignore_errors=True)
    shutil.copytree(source, stage_root)
    _stage_pool[key] = [stage_root, 1]
    return stage_root


def _cleanup_folder(path: Path) -> None:
    """递减暂存池引用计数；归零时真正删除目录。"""
    for key, (staged_path, count) in list(_stage_pool.items()):
        if staged_path == path:
            new_count = count - 1
            if new_count <= 0:
                del _stage_pool[key]
                shutil.rmtree(path, ignore_errors=True)
            else:
                _stage_pool[key][1] = new_count
            return
    # 不在池中（非暂存目录），直接删除
    shutil.rmtree(path, ignore_errors=True)


def _sync_matching_files(
    stage_root: Path,
    source_root: Path,
    *,
    suffixes: tuple[str, ...] = (),
    exact_names: set[str] | None = None,
    name_prefixes: tuple[str, ...] = (),
) -> list[Path]:
    """把缓存目录里匹配的输出文件回写到共享目录，返回写回后的文件列表。"""
    copied: list[Path] = []
    for src in stage_root.rglob("*"):
        if not src.is_file():
            continue
        name = src.name
        if suffixes and src.suffix.lower() not in suffixes:
            continue
        if exact_names is not None and name not in exact_names:
            continue
        if name_prefixes and not any(name.startswith(prefix) for prefix in name_prefixes):
            continue
        rel = src.relative_to(stage_root)
        dst = source_root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        copied.append(dst)
    return copied


async def _wait_for_subtitle_jobs(job_ids: list[str]) -> None:
    """等待字幕任务全部结束。"""
    while True:
        states = [subtitle_worker.sub_jobs.get(jid, {}).get("status") for jid in job_ids]
        if states and all(s not in ("pending", "running") for s in states):
            return
        await asyncio.sleep(2)


async def _finalize_subtitle_stage(job_ids: list[str], stage_root: Path, source_root: Path) -> None:
    """等待字幕任务结束后，把输出回写到共享目录并清理缓存。"""
    try:
        await _wait_for_subtitle_jobs(job_ids)
        _sync_matching_files(stage_root, source_root, suffixes=(".srt", ".vtt"))
        for jid in job_ids:
            job = subtitle_worker.sub_jobs.get(jid)
            if not job:
                continue
            file_path = job.get("file_path")
            if file_path:
                try:
                    rel = Path(file_path).relative_to(stage_root)
                except ValueError:
                    rel = None
                if rel is not None:
                    job["file_path"] = str(source_root / rel)
            for key in ("srt_path", "vtt_path"):
                cached_path = job.get(key)
                if not cached_path:
                    continue
                try:
                    rel = Path(cached_path).relative_to(stage_root)
                except ValueError:
                    continue
                job[key] = str(source_root / rel)
    finally:
        _cleanup_folder(stage_root)


def _safe_list_files(target: Path, exts: set[str]) -> list[str]:
    """安全地列举目录中的文件，跳过无法访问的子目录"""
    files = []
    try:
        for p in target.iterdir():
            try:
                if p.is_file() and p.suffix.lower() in exts:
                    files.append(str(p))
            except (FileNotFoundError, OSError, PermissionError):
                # 跳过无法访问的文件
                continue
    except (FileNotFoundError, OSError, PermissionError) as e:
        raise HTTPException(status_code=400, detail=f"无法访问文件夹：{e}")
    return sorted(files, key=lambda x: Path(x).name.lower())


# ─── 任务生命周期管理 ──────────────────────────────────────────────────────
TASK_MAX_SIZE = 500        # 每个缓存区最多保留 N 条完成的任务
TASK_TTL_HOURS = 24        # 任务超过 N 小时自动清理

def _cleanup_tasks():
    """定期清理过期任务，只保留最近 TASK_MAX_SIZE 条。"""
    now = time.time()
    cutoff_time = now - (TASK_TTL_HOURS * 3600)

    # 清理 _border_store
    to_delete = [k for k, v in _border_store.items()
                 if v.get("updated_at", 0) < cutoff_time]
    for k in to_delete:
        del _border_store[k]
    
    if len(_border_store) > TASK_MAX_SIZE:
        sorted_keys = sorted(_border_store.keys(), key=lambda k: _border_store[k].get("updated_at", 0))
        for k in sorted_keys[:len(_border_store) - TASK_MAX_SIZE]:
            del _border_store[k]
    
    # 清理 subtitle_worker.sub_jobs
    to_delete = [jid for jid, j in subtitle_worker.sub_jobs.items()
                 if j.get("status") in ("done", "failed") and (j.get("finished_at") or 0) < cutoff_time]
    for jid in to_delete:
        del subtitle_worker.sub_jobs[jid]
    
    if len(subtitle_worker.sub_jobs) > TASK_MAX_SIZE:
        sorted_ids = sorted(subtitle_worker.sub_jobs.keys(), key=lambda jid: subtitle_worker.sub_jobs[jid].get("created_at", 0))
        for jid in sorted_ids[:len(subtitle_worker.sub_jobs) - TASK_MAX_SIZE]:
            del subtitle_worker.sub_jobs[jid]
    
    gc.collect()


def _save_border_report(store: dict) -> str | None:
    """生成并保存报告 HTML，返回 report_id（失败返回 None）。"""
    import uuid
    try:
        html_content = border_checker.make_report_html(store)
        target = Path(store.get("path", "."))
        from datetime import datetime
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        fname = f"黑边报告_{target.name}_{ts}.html"
        out = target / fname
        out.write_text(html_content, encoding="utf-8")
        rid = uuid.uuid4().hex
        store["report_id"] = rid
        _report_registry[rid] = str(out)
        _report_owners[rid] = {"owner_id": store.get("owner_id"),
                               "owner_name": store.get("owner_name", "")}
        return rid
    except Exception:
        return None


# =============================================================================
# 合并报告：把多个检测报告整合为一个页面（顶部按钮切换内置报告）
# =============================================================================
COMBINE_ROOT = CACHE_ROOT / "合并报告"
COMBINE_ROOT.mkdir(parents=True, exist_ok=True)

_PART_META = {
    "cover":      ("🖼", "封面检测"),
    "videocheck": ("🔍", "视频基础检查"),
    "border":     ("🔲", "黑边检测"),
    "subtitle":   ("📝", "字幕翻译"),
    "drama":      ("🎬", "短剧拆解"),
    "flash":      ("⚡", "闪帧检测"),
    "spos":       ("📐", "字幕位置"),
}


def _make_simple_report_html(title: str, icon: str, path: str,
                             headers: list[str], rows: list[list[str]],
                             summary_html: str = "") -> str:
    """生成简单表格型报告 HTML（封面 / 视频基础 / 字幕等无独立报告的模块）。"""
    import html as _h
    from datetime import datetime

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    th = "".join(f"<th>{_h.escape(h)}</th>" for h in headers)
    body_rows = "".join(
        "<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows
    ) or f'<tr><td colspan="{len(headers)}" style="color:#9ca3af">无数据</td></tr>'
    tpl = '''<!DOCTYPE html><html lang="zh-CN"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__</title>
<style>
*,*::before,*::after{box-sizing:border-box;margin:0;padding:0}
body{font-family:"Microsoft YaHei","PingFang SC",system-ui,sans-serif;font-size:14px;color:#1f2328;background:#f9f7f3;padding:24px}
h1{font-size:20px;font-weight:700;color:#0f766e;margin-bottom:8px}
.meta{font-size:12px;color:#6b7280;margin-bottom:20px;line-height:1.8}
.sumbar{display:flex;gap:12px;flex-wrap:wrap;margin-bottom:20px;padding:12px 16px;background:#fff;border:1px solid #e2ddd4;border-radius:10px;align-items:center;font-size:13px;font-weight:600}
table{width:100%;border-collapse:collapse;background:#fff;border:1px solid #e2ddd4;border-radius:10px;overflow:hidden}
th{background:#f9fafb;font-size:12px;color:#6b7280;text-align:left;padding:8px 12px;border-bottom:1px solid #e5e7eb}
td{font-size:12px;padding:7px 12px;border-bottom:1px solid #f3f4f6;word-break:break-all;vertical-align:top}
tr:last-child td{border-bottom:none}
.ok{color:#166534}.err{color:#b91c1c}.warn{color:#c2410c}
</style></head><body>
<h1>__ICON__ __TITLE__</h1>
<div class="meta"><div>检测路径：__PATH__</div><div>生成时间：__NOW__</div></div>
<div class="sumbar">__SUMMARY__</div>
<table><thead><tr>__TH__</tr></thead><tbody>__ROWS__</tbody></table>
</body></html>'''
    return (tpl.replace("__TITLE__", _h.escape(title))
              .replace("__ICON__", icon)
              .replace("__PATH__", _h.escape(path))
              .replace("__NOW__", now)
              .replace("__SUMMARY__", summary_html or "")
              .replace("__TH__", th)
              .replace("__ROWS__", body_rows))


def _build_combined_part(it: dict, fallback_path: str,
                         user: dict | None = None) -> tuple[str, str, str] | None:
    """构建合并报告的一个子报告，返回 (label, icon, html)；无法生成或无权限返回 None。"""
    import html as _h

    t = str(it.get("type", ""))
    icon, label_def = _PART_META.get(t, ("📄", t or "报告"))
    label  = str(it.get("label") or label_def)
    data   = it.get("data")
    path   = str(it.get("path") or fallback_path or "")

    # 读取已生成的独立报告（校验归属）
    if t == "border":
        bid = str(it.get("id") or "")
        if bid == "__manual__":   # 兼容前端旧写法：本地面板黑边任务按用户区分 key
            bid = f"__manual__{(user or {}).get('id', 0)}"
        store = _border_store.get(bid)
        if not _can_view(user, store):
            return None
        rid   = store.get("report_id") if store else None
        p     = _report_registry.get(rid) if rid else None
        if p and Path(p).is_file():
            return label, icon, Path(p).read_text(encoding="utf-8")
        return None

    if t in ("drama", "flash", "spos"):
        store_map = {"drama": _drama_store, "flash": _flash_jobs, "spos": _spos_store}
        store = store_map[t].get(str(it.get("id") or ""))
        if not _can_view(user, store):
            return None
        p = store.get("report_path") if store else None
        if p and Path(p).is_file():
            return label, icon, Path(p).read_text(encoding="utf-8")
        return None

    if not isinstance(data, dict):
        return None

    if t == "cover":
        problems = data.get("problems") or []
        if data.get("error"):
            sum_html = f'<span class="err">✗ {_h.escape(str(data["error"]))}</span>'
            return label, icon, _make_simple_report_html(label, icon, path, ["项目", "状态"], [], sum_html)
        rows = []
        for itm in data.get("items") or []:
            st  = str(itm.get("status", ""))
            cls = "ok" if "✓" in st else "err"
            extra = []
            if itm.get("width") and itm.get("height"):
                extra.append(f'{itm["width"]}×{itm["height"]}')
            if itm.get("size_kb") is not None:
                extra.append(f'{itm["size_kb"]}KB')
            rows.append([
                _h.escape(str(itm.get("label", ""))),
                f'<span class="{cls}">{_h.escape(st)}</span>',
                _h.escape("  ".join(extra)),
                _h.escape("；".join(itm.get("problems") or [])),
            ])
        sum_html = (f'<span>共 <strong>{data.get("total", len(rows))}</strong> 项</span>'
                    + (f'<span class="warn">⚠ {len(problems)} 个问题</span>' if problems
                       else '<span class="ok">✓ 全部通过</span>'))
        return label, icon, _make_simple_report_html(
            label, icon, path, ["项目", "状态", "尺寸/大小", "问题"], rows, sum_html)

    if t == "videocheck":
        problems = data.get("problems") or []
        if data.get("error"):
            sum_html = f'<span class="err">✗ {_h.escape(str(data["error"]))}</span>'
            return label, icon, _make_simple_report_html(label, icon, path, ["视频", "状态"], [], sum_html)
        rows = []
        for v in data.get("video_data") or []:
            ok  = not (v.get("problems") or [])
            rows.append([
                _h.escape(str(v.get("name", ""))),
                f'<span class="{"ok" if ok else "err"}">{_h.escape(str(v.get("status", "")))}</span>',
                _h.escape("；".join(v.get("problems") or [])),
            ])
        sum_html = (f'<span>共 <strong>{data.get("total", len(rows))}</strong> 个视频</span>'
                    + (f'<span class="warn">⚠ {len(problems)} 个问题</span>' if problems
                       else '<span class="ok">✓ 全部通过</span>'))
        return label, icon, _make_simple_report_html(
            label, icon, path, ["视频", "状态", "问题"], rows, sum_html)

    if t == "subtitle":
        statuses = data.get("statuses") or []
        st_txt_map = {"done": "✓ 完成", "failed": "✗ 失败", "running": "进行中",
                      "pending": "等待中", "not_found": "不存在"}
        rows = []
        for s in statuses:
            st  = str(s.get("status", ""))
            cls = "ok" if st == "done" else ("err" if st in ("failed", "not_found") else "warn")
            rows.append([
                _h.escape(str(s.get("file_name") or s.get("job_id", ""))),
                f'<span class="{cls}">{st_txt_map.get(st, _h.escape(st))}</span>',
                str(s.get("segment_count") or ""),
                _h.escape(str(s.get("error") or "")),
            ])
        done_n = sum(1 for s in statuses if s.get("status") == "done")
        fail_n = sum(1 for s in statuses if s.get("status") == "failed")
        sum_html = (f'<span>共 <strong>{len(statuses)}</strong> 个任务</span>'
                    f'<span class="ok">✓ 完成 {done_n}</span>'
                    + (f'<span class="err">✗ 失败 {fail_n}</span>' if fail_n else ""))
        return label, icon, _make_simple_report_html(
            label, icon, path, ["文件", "状态", "字幕条数", "错误"], rows, sum_html)

    return None


def _make_combined_report_html(title: str, path: str,
                               parts: list[tuple[str, str, str]]) -> str:
    """生成合并报告 HTML：顶部按钮切换，内置报告以 base64 内嵌，单文件可离线查看。"""
    import base64 as _b64
    import html as _h
    import json as _json
    from datetime import datetime

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    payload = [{"label": lb, "icon": ic,
                "b64": _b64.b64encode(doc.encode("utf-8")).decode("ascii")}
               for lb, ic, doc in parts]
    data_json = _json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")

    tpl = '''<!DOCTYPE html><html lang="zh-CN"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__</title>
<style>
*,*::before,*::after{box-sizing:border-box;margin:0;padding:0}
body{font-family:"Microsoft YaHei","PingFang SC",system-ui,sans-serif;background:#f9f7f3;display:flex;flex-direction:column;height:100vh;overflow:hidden}
header{padding:10px 16px;background:#fff;border-bottom:1px solid #e2ddd4;display:flex;align-items:center;gap:12px;flex-wrap:wrap}
h1{font-size:15px;font-weight:700;color:#0f766e;white-space:nowrap}
.meta{font-size:11px;color:#9ca3af;flex:1;min-width:160px;line-height:1.5}
.tabs{display:flex;gap:6px;flex-wrap:wrap}
.tab{padding:5px 14px;border-radius:8px;border:1px solid #e2ddd4;background:#f9fafb;color:#374151;font-size:13px;font-weight:600;cursor:pointer;transition:all .15s}
.tab:hover{background:#e5e7eb}
.tab.active{background:#0f766e;border-color:#0f766e;color:#fff}
iframe{flex:1;width:100%;border:none;background:#fff}
</style></head><body>
<header>
  <h1>📦 合并报告</h1>
  <div class="meta">__TITLE__<br>__PATH____NOW__</div>
  <div class="tabs" id="tabs"></div>
</header>
<iframe id="view"></iframe>
<script>
const REPORTS = __DATA__;
const _cache = {};
const _view = document.getElementById('view');
const _tabs = document.getElementById('tabs');
function _decode(i) {
  if (_cache[i]) return _cache[i];
  const bin = atob(REPORTS[i].b64);
  const bytes = new Uint8Array(bin.length);
  for (let j = 0; j < bin.length; j++) bytes[j] = bin.charCodeAt(j);
  _cache[i] = new TextDecoder('utf-8').decode(bytes);
  return _cache[i];
}
function showTab(i) {
  _view.srcdoc = _decode(i);
  document.querySelectorAll('.tab').forEach((b, k) => b.classList.toggle('active', k === i));
}
REPORTS.forEach((r, i) => {
  const b = document.createElement('button');
  b.className = 'tab';
  b.textContent = r.icon + ' ' + r.label;
  b.onclick = () => showTab(i);
  _tabs.appendChild(b);
});
if (REPORTS.length) showTab(0);
</script>
</body></html>'''
    path_txt = f"检测路径：{_h.escape(path)} · " if path else ""
    return (tpl.replace("__TITLE__", _h.escape(title))
              .replace("__PATH__", path_txt)
              .replace("__NOW__", now)
              .replace("__DATA__", data_json))


@app.post("/api/reports/combine")
async def reports_combine(body: dict, request: Request):
    """把多份检测报告合并为一个页面。
    body: {title?, path?, items: [{type, id?, data?, path?, label?}]}
    - border/drama/flash/spos：传 id（border 为 job_id 或 __manual__{uid}），读取已生成的报告
    - cover/videocheck/subtitle：传 data（前端已有结果 JSON），现场生成表格报告
    """
    user  = _current_user(request)
    title = str(body.get("title") or "批量检测合并报告").strip()
    path  = str(body.get("path") or "").strip()
    items = body.get("items") or []
    if not isinstance(items, list):
        raise HTTPException(status_code=400, detail="items 必须是数组")

    parts: list[tuple[str, str, str]] = []
    skipped: list[str] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        try:
            built = _build_combined_part(it, path, user)
        except Exception:
            built = None
        if built:
            parts.append(built)
        else:
            skipped.append(_PART_META.get(str(it.get("type", "")), ("", str(it.get("type", ""))))[1])

    if not parts:
        raise HTTPException(status_code=400, detail="没有可合并的报告（检测任务可能尚未完成）")

    html_content = _make_combined_report_html(title, path, parts)
    from datetime import datetime
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    COMBINE_ROOT.mkdir(parents=True, exist_ok=True)  # 防止目录被清理服务删除后写入失败
    out = COMBINE_ROOT / f"合并报告_{ts}.html"
    out.write_text(html_content, encoding="utf-8")
    rid = _uuid.uuid4().hex
    _report_registry[rid] = str(out)
    _combined_owners[rid] = {"owner_id": (user or {}).get("id"),
                             "owner_name": (user or {}).get("username", "")}
    return {
        "ok": True,
        "report_id": rid,
        "url": f"/api/reports/combined/{rid}",
        "parts": [p[0] for p in parts],
        "skipped": skipped,
    }


@app.get("/api/reports/combined/{report_id}", response_class=HTMLResponse)
async def serve_combined_report(report_id: str, request: Request):
    """按 report_id 提供合并报告 HTML（支持下载，校验归属）。"""
    if not _can_view(_current_user(request), _combined_owners.get(report_id)):
        raise HTTPException(status_code=404, detail="报告不存在")
    path = _report_registry.get(report_id)
    if not path:
        raise HTTPException(status_code=404, detail="报告不存在")
    p = Path(path)
    if not p.exists():
        raise HTTPException(status_code=404, detail="报告文件已被删除")
    return HTMLResponse(p.read_text(encoding="utf-8"))



@app.get("/api/subtitle/submit-path")
async def subtitle_submit_by_path(request: Request, path: str = Query(...), enhance: bool = True):
    """直接按文件夹路径提交字幕翻译任务（供监控面板手动触发），只翻译没有 .srt 的视频"""
    user = _current_user(request)
    source_root = _resolve_client_path(path)
    if not source_root.is_dir():
        raise HTTPException(status_code=404, detail=f"路径不存在或不是文件夹：{path}")
    stage_root = _stage_folder(source_root, "subtitle")
    mp4_files = sorted({str(p) for p in stage_root.rglob("*")
                        if p.is_file() and p.suffix.lower() == ".mp4"},
                       key=lambda x: Path(x).name.lower())
    if not mp4_files:
        _cleanup_folder(stage_root)
        raise HTTPException(status_code=404, detail=f"未找到 .mp4 文件：{source_root}")

    to_translate = [f for f in mp4_files if not Path(f).with_suffix(".srt").exists()]
    skip_count   = len(mp4_files) - len(to_translate)

    if not to_translate:
        _cleanup_folder(stage_root)
        return {"ok": True, "file_count": len(mp4_files), "submitted": 0,
                "job_ids": [], "skipped": skip_count, "message": "所有文件均已有字幕，无需翻译"}

    job_ids = subtitle_worker.submit_jobs(to_translate, translate_model="qwen", source_lang="en", enhance_audio=enhance)
    for jid in job_ids:
        job = subtitle_worker.sub_jobs.get(jid)
        if job is not None:
            job.update(_owner_fields(user))
    asyncio.create_task(_finalize_subtitle_stage(job_ids, stage_root, source_root))
    return {
        "ok": True,
        "file_count": len(mp4_files),
        "submitted": len(job_ids),
        "job_ids": job_ids,
        "skipped": skip_count,
    }


@app.get("/api/video/border-results")
async def black_border_results(request: Request):
    """返回当前用户可见的黑边检测结果（管理员可见全部）"""
    store = _filter_store(_current_user(request), _border_store)
    items = sorted(store.values(), key=lambda x: x["updated_at"], reverse=True)
    return {"ok": True, "total": len(items), "items": items}


@app.get("/api/video/border-results-light")
async def black_border_results_light(request: Request):
    """轻量级接口：返回黑边检测结果摘要（不含截图，仅轮询用。手动检测任务包含 results）"""
    _cleanup_tasks()  # 每次轮询时顺便清理一下
    store = _filter_store(_current_user(request), _border_store)
    items = []
    for v in store.values():
        item = {
            "task_name":     v.get("task_name"),
            "vendor":        v.get("vendor"),
            "path":          v.get("path"),
            "running":       v.get("running", False),
            "done":          v.get("done", 0),
            "total":         v.get("total", 0),
            "fail_count":    v.get("fail_count", 0),
            "current_file":  v.get("current_file", ""),
            "updated_at":    v.get("updated_at", 0),
            "report_url":    v.get("report_url"),
            "owner_name":    v.get("owner_name", ""),
        }
        # 手动检测任务也返回 results（一般仅一个，数据量小）
        if v.get("task_name") == "手动检测":
            item["results"] = v.get("results", [])
        items.append(item)
    items.sort(key=lambda x: x["updated_at"], reverse=True)
    return {"ok": True, "total": len(items), "items": items}


@app.get("/api/video/border-report/{report_id}", response_class=HTMLResponse)
async def serve_border_report(report_id: str, request: Request):
    """按 report_id 提供静态黑边检测报告 HTML（校验归属）"""
    if not _can_view(_current_user(request), _report_owners.get(report_id)):
        raise HTTPException(status_code=404, detail="报告不存在")
    path = _report_registry.get(report_id)
    if not path:
        raise HTTPException(status_code=404, detail="报告不存在")
    p = Path(path)
    if not p.exists():
        raise HTTPException(status_code=404, detail="报告文件已被删除")
    return HTMLResponse(p.read_text(encoding="utf-8"))


@app.get("/api/subtitle/poll")
async def subtitle_poll(request: Request, jobs: str = Query(default="")):
    """轮询多个字幕任务状态，jobs=id1,id2,...（校验归属）"""
    user = _current_user(request)
    job_ids = [j.strip() for j in jobs.split(",") if j.strip()]
    if not job_ids:
        return {"statuses": []}
    statuses = []
    for jid in job_ids:
        j = subtitle_worker.sub_jobs.get(jid)
        if j is None or not _can_view(user, j):
            statuses.append({"job_id": jid, "status": "not_found", "error": "任务不存在"})
        else:
            statuses.append({
                "job_id":        jid,
                "status":        j["status"],
                "progress":      j["progress"],
                "step":          j["step"],
                "error":         j["error"],
                "srt_path":      j["srt_path"],
                "vtt_path":      j["vtt_path"],
                "segment_count": j["segment_count"],
                "elapsed":       round(time.time() - j["created_at"], 1),
            })
    return {"statuses": statuses}


@app.get("/api/video/check-path")
async def video_check_by_path(path: str = Query(...)):
    """直接按文件夹路径执行视频基础检查（供监控面板使用）"""
    target = _resolve_client_path(path)
    if not target.is_dir():
        raise HTTPException(status_code=404, detail=f"路径不存在或不是文件夹：{path}")
    logs: list[str] = []
    result = video_checker.check_folder(str(target), log=logs.append)
    return {
        "ok": True,
        "path": str(target),
        "total": len(result["video_data"]),
        "problems": result["problems"],
        "video_data": [
            {"name": v["name"], "status": v["status"], "problems": v["problems"]}
            for v in result["video_data"]
        ],
    }


@app.get("/api/cover/check-path")
async def cover_check_by_path(path: str = Query(...)):
    """检查封面文件夹（供监控面板使用）"""
    source_root = _resolve_client_path(path)
    if not source_root.is_dir():
        raise HTTPException(status_code=404, detail=f"路径不存在或不是文件夹：{path}")
    target = _stage_folder(source_root, "cover")
    loop = asyncio.get_event_loop()
    logs: list[str] = []
    try:
        result = await loop.run_in_executor(None, lambda: cover_checker.check_cover_folder(str(target), log=logs.append))
        return {
            "ok": result["ok"],
            "path": str(source_root),
            "total": result["total"],
            "missing": result["missing"],
            "problems": result["problems"],
            "items": result["items"],
        }
    finally:
        _cleanup_folder(target)


@app.post("/api/video/border-path")
async def black_border_by_path(body: dict, request: Request):
    """直接按文件夹路径执行黑边检测（后台任务，逐集更新进度，供监控面板使用）"""
    user = _current_user(request)
    path = body.get("path", "")
    min_px = int(body.get("min_px", 2))
    threshold = int(body.get("threshold", 16))
    source_root = _resolve_client_path(path)
    if not source_root.is_dir():
        raise HTTPException(status_code=400, detail=f"路径不存在或不是文件夹：{path}")
    target = _stage_folder(source_root, "border")
    VIDEO_EXTS = {".mp4", ".mov", ".avi", ".mkv", ".flv", ".wmv"}
    files = _safe_list_files(target, VIDEO_EXTS)
    key = f"__manual__{(user or {}).get('id', 0)}"
    _border_store[key] = {
        "ok": False, "running": True, "path": str(target),
        "task_name": "手动检测", "vendor": "",
        "updated_at": time.time(), "total": len(files),
        "done": 0, "current_file": "", "fail_count": 0, "results": [],
        "params": {"min_px": min_px, "threshold": threshold},
        **_owner_fields(user),
    }
    if not files:
        _cleanup_folder(target)
        raise HTTPException(status_code=400, detail="文件夹中没有视频文件")

    async def _run():
        loop = asyncio.get_event_loop()
        results: list = []
        try:
            for f in files:
                fname = Path(f).name
                _border_store[key]["current_file"] = fname
                _border_store[key]["updated_at"] = time.time()
                result = await loop.run_in_executor(
                    None, lambda fp=f: border_checker.check_video(fp, min_px=min_px, threshold=threshold)
                )
                results.append(result)
                _border_store[key]["done"] = len(results)
                _border_store[key]["results"] = list(results)
                _border_store[key]["updated_at"] = time.time()
            fail_count = sum(1 for r in results if not r["ok"] and not r.get("error"))
            _border_store[key].update({
                "ok": True, "running": False, "total": len(results),
                "done": len(results), "current_file": "",
                "fail_count": fail_count, "results": results,
                "updated_at": time.time(),
            })
            rid = _save_border_report(_border_store[key])
            if rid:
                copied = _sync_matching_files(target, source_root, name_prefixes=("黑边报告_",))
                if copied:
                    _report_registry[rid] = str(copied[0])
                    _border_store[key]["report_url"] = f"/api/video/border-report/{rid}"
        finally:
            _border_store[key]["running"] = False
            _cleanup_folder(target)

    asyncio.create_task(_run())
    return {"ok": True, "total": len(files)}


# =============================================================================
# 短剧拆解
# =============================================================================
import drama_analyzer as _drama

_drama_store: dict = {}   # job_id -> state dict


@app.post("/api/drama/start")
async def drama_start(body: dict, request: Request):
    """启动短剧拆解任务，后台扫描文件夹并生成 HTML 报告"""
    user         = _current_user(request)
    folder       = (body.get("path") or "").strip().strip('"')
    interval_sec = float(body.get("interval_sec", 1.0))
    strip_pct    = max(5, min(40, int(body.get("strip_pct", 12)))) / 100
    thumb_w      = int(body.get("thumb_w", 320))

    source_root = _resolve_client_path(folder)
    if not source_root.is_dir():
        raise HTTPException(status_code=400, detail=f"路径不存在：{folder}")
    target = _stage_folder(source_root, "drama")

    try:
        files = [p for p in target.iterdir()
                 if p.is_file() and p.suffix.lower() in _drama.VIDEO_EXTS]
    except (FileNotFoundError, OSError, PermissionError):
        files = []
    if not files:
        _cleanup_folder(target)
        raise HTTPException(status_code=400, detail="文件夹中没有视频文件")

    job_id = f"drama_{int(time.time() * 1000)}"
    _drama_store[job_id] = {
        "running": True, "total": len(files), "done": 0,
        "current_file": "", "report_path": None, "error": None,
        **_owner_fields(user),
    }

    async def _run():
        loop = asyncio.get_event_loop()

        def _progress(done, total, name):
            _drama_store[job_id]["done"]         = done
            _drama_store[job_id]["current_file"] = name

        try:
            episodes = await loop.run_in_executor(
                None,
                lambda: _drama.analyze_folder(
                    str(target),
                    interval_sec=interval_sec,
                    strip_pct=strip_pct,
                    thumb_w=thumb_w,
                    progress_cb=_progress,
                )
            )
            html_content = _drama.make_report_html(
                str(source_root), episodes, strip_pct=strip_pct,
                api_base="",   # 留空 → 报告用 window.location.origin（同源）
            )
            report_path = target / "短剧拆解报告.html"
            report_path.write_bytes(html_content.encode("utf-8"))
            copied = _sync_matching_files(target, source_root, exact_names={"短剧拆解报告.html"})
            _drama_store[job_id]["report_path"] = str(copied[0]) if copied else str(source_root / "短剧拆解报告.html")
        except Exception as exc:
            _drama_store[job_id]["error"] = str(exc)
        finally:
            _drama_store[job_id]["running"] = False
            _cleanup_folder(target)

    asyncio.create_task(_run())
    return {"ok": True, "job_id": job_id, "total": len(files)}


@app.get("/api/drama/status/{job_id}")
async def drama_status(job_id: str, request: Request):
    job = _drama_store.get(job_id)
    if not _can_view(_current_user(request), job):
        raise HTTPException(status_code=404, detail="任务不存在")
    return job


@app.get("/api/drama/report/{job_id}", response_class=HTMLResponse)
async def drama_report_view(job_id: str, request: Request):
    """在浏览器中直接查看报告（校验归属）"""
    job = _drama_store.get(job_id)
    if not _can_view(_current_user(request), job):
        raise HTTPException(status_code=404, detail="任务不存在")
    if not job.get("report_path"):
        raise HTTPException(status_code=404, detail="报告尚未生成，请等待任务完成")
    return Path(job["report_path"]).read_text(encoding="utf-8")


# =============================================================================
# 闪帧检测
# =============================================================================
_flash_jobs: dict[str, dict] = {}


@app.post("/api/flash/start")
async def flash_start(body: dict, request: Request):
    """启动闪帧检测任务（后台逐集扫描）"""
    user             = _current_user(request)
    folder           = (body.get("path") or "").strip().strip('"')
    max_flash_frames = int(body.get("max_flash_frames", 5))
    diff_threshold   = float(body.get("diff_threshold", 30.0))
    thumb_w          = int(body.get("thumb_w", 320))

    source_root = _resolve_client_path(folder)
    if not source_root.is_dir():
        raise HTTPException(status_code=400, detail=f"路径不存在：{folder}")
    target = _stage_folder(source_root, "flash")

    try:
        files = [p for p in target.iterdir()
                 if p.is_file() and p.suffix.lower() in flash_checker.VIDEO_EXTS]
    except (FileNotFoundError, OSError, PermissionError):
        files = []
    if not files:
        _cleanup_folder(target)
        raise HTTPException(status_code=400, detail="文件夹中没有视频文件")

    job_id = f"flash_{int(time.time() * 1000)}"
    store = {
        "running": True,
        "total": len(files),
        "done": 0,
        "current_file": "",
        "current_frame": 0,
        "results": [],
        **_owner_fields(user),
        "error": None,
    }
    _flash_jobs[job_id] = store

    async def _run():
        loop = asyncio.get_event_loop()
        try:
            results = await loop.run_in_executor(
                None,
                lambda: flash_checker.check_folder_flash(
                    str(target),
                    max_flash_frames=max_flash_frames,
                    diff_threshold=diff_threshold,
                    thumb_w=thumb_w,
                    store=store,
                )
            )
            # 生成 HTML 报告
            html = flash_checker.make_report_html(str(source_root), results)
            report_path = target / "闪帧检测报告.html"
            report_path.write_bytes(html.encode("utf-8"))
            copied = _sync_matching_files(target, source_root, exact_names={"闪帧检测报告.html"})
            store["report_path"] = str(copied[0]) if copied else str(source_root / "闪帧检测报告.html")
        except Exception as exc:
            store["error"]   = str(exc)
        finally:
            store["running"] = False
            _cleanup_folder(target)

    asyncio.create_task(_run())
    return {"ok": True, "job_id": job_id, "total": len(files)}


@app.get("/api/flash/status/{job_id}")
async def flash_status(job_id: str, request: Request):
    job = _flash_jobs.get(job_id)
    if not _can_view(_current_user(request), job):
        raise HTTPException(status_code=404, detail="任务不存在")
    # 运行中不返回截图，减少传输量
    if job["running"]:
        safe = {k: v for k, v in job.items() if k != "results"}
        safe["results"] = [
            {k2: v2 for k2, v2 in r.items() if k2 != "screenshot"
             and not (k2 == "flash_events")}
            | {"flash_count": len(r.get("flash_events", []))}
            for r in job["results"]
        ]
        return safe
    return job


@app.get("/api/flash/report/{job_id}", response_class=HTMLResponse)
async def flash_report_view(job_id: str, request: Request):
    job = _flash_jobs.get(job_id)
    if not _can_view(_current_user(request), job):
        raise HTTPException(status_code=404, detail="任务不存在")
    if not job.get("report_path"):
        raise HTTPException(status_code=404, detail="报告尚未生成，请等待任务完成")
    return Path(job["report_path"]).read_text(encoding="utf-8")


# =============================================================================
# 视频字幕位置检测
# =============================================================================
_spos_store: dict[str, dict] = {}  # job_id → state dict


@app.post("/api/subtitle-position/start")
async def spos_start(body: dict, request: Request):
    """启动字幕位置检测任务（后台逐集扫描，输出 HTML 报告）。"""
    user   = _current_user(request)
    folder = (body.get("path") or "").strip().strip('"')
    source_root = _resolve_client_path(folder)
    if not source_root.is_dir():
        raise HTTPException(status_code=400, detail=f"路径不存在：{folder}")
    target = _stage_folder(source_root, "spos")
    try:
        files = [p for p in target.iterdir()
                 if p.is_file() and p.suffix.lower() in subtitle_position_checker.VIDEO_EXTS]
    except (FileNotFoundError, OSError, PermissionError):
        files = []
    if not files:
        _cleanup_folder(target)
        raise HTTPException(status_code=400, detail="文件夹中没有视频文件")

    job_id = f"spos_{int(time.time() * 1000)}"
    _spos_store[job_id] = {
        "running": True, "total": len(files), "done": 0,
        **_owner_fields(user),
        "current_file": "", "report_path": None, "results": None, "error": None,
    }

    async def _run():
        loop = asyncio.get_event_loop()
        store = _spos_store[job_id]
        try:
            def _progress(done, total, name):
                store["done"] = done
                store["current_file"] = name

            results = await loop.run_in_executor(
                None,
                lambda: subtitle_position_checker.check_folder(
                    str(target), progress_cb=_progress
                ),
            )
            store["results"] = results
            html = subtitle_position_checker.make_report_html(str(source_root), results)
            report_path = target / "字幕位置检测报告.html"
            report_path.write_bytes(html.encode("utf-8"))
            copied = _sync_matching_files(target, source_root, exact_names={"字幕位置检测报告.html"})
            store["report_path"] = str(copied[0]) if copied else str(report_path)
        except Exception as exc:
            store["error"] = str(exc)
        finally:
            store["running"] = False
            _cleanup_folder(target)

    asyncio.create_task(_run())
    return {"ok": True, "job_id": job_id, "total": len(files)}


@app.get("/api/subtitle-position/status/{job_id}")
async def spos_status(job_id: str, request: Request):
    """查询字幕位置检测任务进度。"""
    job = _spos_store.get(job_id)
    if not _can_view(_current_user(request), job):
        raise HTTPException(status_code=404, detail="任务不存在")
    ok_cnt = 0
    offset_cnt = 0
    if job.get("results"):
        ys = [r["y_pct"] for r in job["results"] if r.get("ok")]
        if ys:
            main_y = sorted(ys)[len(ys) // 2]
            ok_cnt = len(ys)
            offset_cnt = sum(1 for y in ys if abs(y - main_y) > 1.0)
    return {
        "running":   job["running"],
        "total":     job["total"],
        "done":      job["done"],
        "current_file": job["current_file"],
        "report_path": job.get("report_path"),
        "ok_count":  ok_cnt,
        "offset_count": offset_cnt,
        "error":     job.get("error", ""),
        "results":   job.get("results", []) if not job["running"] else [],
    }


@app.get("/api/subtitle-position/report/{job_id}", response_class=HTMLResponse)
async def spos_report(job_id: str, request: Request):
    """查看/下载字幕位置检测报告（校验归属）。"""
    job = _spos_store.get(job_id)
    if not _can_view(_current_user(request), job):
        raise HTTPException(status_code=404, detail="任务不存在")
    if not job.get("report_path"):
        raise HTTPException(status_code=404, detail="报告尚未生成，请等待任务完成")
    return Path(job["report_path"]).read_text(encoding="utf-8")


# =============================================================================
# 全局任务状态（跨用户同步）
# =============================================================================

def _harvest_history() -> None:
    """扫描已完成的各模块任务，把未记录过的写入检测历史库（打 _hist 标记防重复）。"""
    # 黑边
    for jid, st in list(_border_store.items()):
        if st.get("running") or st.get("_hist"):
            continue
        if st.get("owner_id") is not None:
            fc = st.get("fail_count", 0)
            _record_task_history(st, "黑边检测", st.get("path", ""),
                                 total=st.get("total", 0), problems=fc,
                                 summary=(f"{fc} 集有黑边" if fc else "全部无黑边"),
                                 report_url=st.get("report_url", ""))
        st["_hist"] = 1

    # 短剧拆解
    for jid, st in list(_drama_store.items()):
        if st.get("running") or st.get("_hist"):
            continue
        if st.get("owner_id") is not None:
            rp = st.get("report_path") or ""
            _record_task_history(st, "短剧拆解",
                                 str(Path(rp).parent) if rp else "",
                                 total=st.get("total", 0), problems=0,
                                 summary=(st.get("error") or "拆解完成"),
                                 report_url=(f"/api/drama/report/{jid}" if rp else ""))
        st["_hist"] = 1

    # 闪帧检测
    for jid, st in list(_flash_jobs.items()):
        if st.get("running") or st.get("_hist"):
            continue
        if st.get("owner_id") is not None:
            cnt = sum(len(r.get("flash_events") or []) for r in (st.get("results") or []))
            rp = st.get("report_path") or ""
            _record_task_history(st, "闪帧检测",
                                 str(Path(rp).parent) if rp else "",
                                 total=st.get("total", 0), problems=cnt,
                                 summary=(st.get("error") or (f"{cnt} 处闪帧" if cnt else "未发现闪帧")),
                                 report_url=(f"/api/flash/report/{jid}" if rp else ""))
        st["_hist"] = 1

    # 字幕位置
    for jid, st in list(_spos_store.items()):
        if st.get("running") or st.get("_hist"):
            continue
        if st.get("owner_id") is not None:
            done_cnt = len(st.get("results") or [])
            rp = st.get("report_path") or ""
            _record_task_history(st, "字幕位置",
                                 str(Path(rp).parent) if rp else "",
                                 total=st.get("total", 0), problems=0,
                                 summary=(st.get("error") or f"{done_cnt} 集完成"),
                                 report_url=(f"/api/subtitle-position/report/{jid}" if rp else ""))
        st["_hist"] = 1

    # 字幕翻译（按任务逐条记录）
    for jid, j in list(subtitle_worker.sub_jobs.items()):
        if j.get("status") not in ("done", "failed") or j.get("_hist"):
            continue
        if j.get("owner_id") is not None:
            ok = j.get("status") == "done"
            _record_task_history(j, "字幕翻译", j.get("file_path", ""),
                                 total=1, problems=(0 if ok else 1),
                                 summary=(f"{j.get('segment_count') or 0} 条字幕" if ok
                                          else (j.get("error") or "失败")))
        j["_hist"] = 1


async def _history_harvester_loop() -> None:
    while True:
        try:
            _harvest_history()
        except Exception:
            pass
        await asyncio.sleep(20)


@app.get("/api/history")
async def my_history(request: Request, days: int = 7, page: int = 1, page_size: int = 50):
    """当前用户的检测历史（管理员可见全部，默认最近 7 天）。"""
    user = _current_user(request)
    uid = None if _is_admin(user) else (user or {}).get("id")
    days = max(1, min(365, int(days)))
    page = max(1, int(page))
    page_size = max(10, min(200, int(page_size)))
    rows, total = auth_db.query_task_history(
        user_id=uid, days=days, limit=page_size, offset=(page - 1) * page_size)
    return {"ok": True, "total": total, "page": page,
            "page_size": page_size, "rows": rows}


@app.get("/api/tasks/active")
async def tasks_active(request: Request):
    """返回当前用户可见的活跃任务（管理员可见全部），供处理进度 Tab 轮询。"""
    user = _current_user(request)
    tasks = task_registry.collect_active(
        border_store=_filter_store(user, _border_store),
        drama_store=_filter_store(user, _drama_store),
        flash_jobs=_filter_store(user, _flash_jobs),
        subtitle_jobs=_filter_store(user, subtitle_worker.sub_jobs),
        spos_store=_filter_store(user, _spos_store),
    )
    return {
        "ok": True,
        "tasks": tasks,
        "active_projects": task_registry.get_active_projects(tasks),
    }


@app.post("/api/tasks/stop-all")
async def tasks_stop_all(request: Request):
    """停止当前用户正在运行的异步任务（管理员停止全部）。"""
    user = _current_user(request)
    cnt = task_registry.stop_all_submit(
        border_store=_filter_store(user, _border_store),
        drama_store=_filter_store(user, _drama_store),
        flash_jobs=_filter_store(user, _flash_jobs),
    )
    return {"ok": True, "stopped": cnt}


# =============================================================================
# 本地上传
# =============================================================================

_UPLOAD_SESSIONS: dict[str, dict] = {}  # session_id → {path, files, created_at}


@app.post("/api/upload/session")
async def upload_create_session(request: Request):
    """创建上传会话，返回 session_id 和目标目录。"""
    user = _current_user(request)
    sid = _uuid.uuid4().hex[:8]
    session_dir = UPLOAD_ROOT / sid
    session_dir.mkdir(parents=True, exist_ok=True)
    _UPLOAD_SESSIONS[sid] = {
        "path": str(session_dir),
        "files": [],
        "created_at": time.time(),
        **_owner_fields(user),
    }
    return {"ok": True, "session_id": sid, "path": str(session_dir)}


@app.post("/api/upload/file")
def upload_file(
    request: Request,
    session_id: str = Form(...),
    rel_path: str = Form(""),
    file: UploadFile = File(...),
):
    """上传单个文件到指定会话目录（支持相对路径子目录，保留文件夹结构）。

    使用同步 def：FastAPI 会把它丢到线程池执行，多文件并发上传才能真正并行；
    若用 async def 并在此处同步写盘，会阻塞事件循环导致串行化。
    """
    session = _UPLOAD_SESSIONS.get(session_id)
    if not session or not _can_view(_current_user(request), session):
        raise HTTPException(status_code=404, detail="会话不存在，请先创建上传会话")
    session_dir = Path(session["path"])

    # 相对路径安全处理：过滤路径穿越
    # rel_path = 目标相对路径，末段即文件名（前端拖拽文件夹时传入「相对目录/文件名」）
    rel_clean = Path(rel_path.replace("\\", "/") if rel_path else "")
    parts = [p for p in rel_clean.parts if p not in ("", ".", "..")]

    safe_name = Path(file.filename or "unknown").name
    if parts:
        # 末段是文件名，其余是目录
        file_name = parts[-1]
        dest_dir = session_dir
        for p in parts[:-1]:
            dest_dir = dest_dir / p
        dest_dir.mkdir(parents=True, exist_ok=True)
    else:
        file_name = safe_name
        dest_dir = session_dir
    dest = dest_dir / file_name

    chunk_size = 1024 * 1024  # 1MB 分块
    total = 0
    try:
        with open(dest, "wb", buffering=chunk_size) as f:
            src = file.file
            while True:
                chunk = src.read(chunk_size)
                if not chunk:
                    break
                f.write(chunk)
                total += len(chunk)
    except Exception as e:
        dest.unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail=f"写入文件失败: {e}")
    finally:
        try:
            file.file.close()
        except Exception:
            pass

    size_mb = round(total / 1024 / 1024, 1)
    session["files"].append({"name": safe_name, "size_mb": size_mb, "path": str(dest)})
    return {"ok": True, "name": safe_name, "size_mb": size_mb, "session_file_count": len(session["files"])}


@app.get("/api/upload/list/{session_id}")
async def upload_list(session_id: str, request: Request):
    """列出会话中已上传的文件（校验归属）。"""
    session = _UPLOAD_SESSIONS.get(session_id)
    if not session or not _can_view(_current_user(request), session):
        raise HTTPException(status_code=404, detail="会话不存在")
    return {"ok": True, "session_id": session_id, "path": session["path"], "files": session["files"]}


@app.delete("/api/upload/session/{session_id}")
async def upload_delete_session(session_id: str, request: Request):
    """删除上传会话及其所有文件（校验归属）。"""
    session = _UPLOAD_SESSIONS.get(session_id)
    if not session or not _can_view(_current_user(request), session):
        raise HTTPException(status_code=404, detail="会话不存在")
    _UPLOAD_SESSIONS.pop(session_id, None)
    shutil.rmtree(Path(session["path"]), ignore_errors=True)
    return {"ok": True}


# =============================================================================
# 本地上传 → 批量检测（跳过 UNC 映射，直接用已上传的本地路径）
# =============================================================================

@app.post("/api/upload/run-check")
async def upload_run_check(body: dict, request: Request):
    """对已上传的本地文件夹执行批量检测。body: {session_id, features, mode?}"""
    user       = _current_user(request)
    session_id = body.get("session_id", "")
    features   = body.get("features", [])
    mode       = body.get("mode", "opening")

    session = _UPLOAD_SESSIONS.get(session_id)
    if not session or not _can_view(user, session):
        raise HTTPException(status_code=404, detail="上传会话不存在")
    local_root = Path(session["path"])
    if not local_root.is_dir():
        raise HTTPException(status_code=404, detail="上传目录已被删除")

    # 直接使用本地路径，无需 UNC 映射和暂存
    dist_path  = local_root  # tail 模式直接就是视频文件夹
    cover_path = local_root / "封面" if mode != "tail" else None

    results: dict[str, dict] = {}

    # ── 封面检测 ──
    if "cover" in features:
        # 优先用「封面」子文件夹；没有则直接在会话根目录找图片
        if cover_path and cover_path.is_dir():
            target = cover_path
        elif local_root.is_dir():
            target = local_root
        else:
            target = None
        if target:
            try:
                r = cover_checker.check_cover_folder(str(target), log=lambda x: None)
                results["cover"] = {"ok": r["ok"], "total": r["total"], "missing": r.get("missing", 0),
                                    "problems": r.get("problems", []), "items": r.get("items", [])}
            except Exception as e:
                results["cover"] = {"ok": False, "error": str(e)}

    # ── 视频基础检查（递归找视频，支持子目录）──
    if "videocheck" in features and dist_path.is_dir():
        try:
            vc_files = sorted(
                [str(p) for p in dist_path.rglob("*")
                 if p.is_file() and p.suffix.lower() in video_checker.VIDEO_EXTENSIONS],
                key=lambda p: Path(p).name.lower(),
            )
            r = video_checker.check_files(vc_files, log=lambda x: None)
            results["videocheck"] = {"ok": len(r.get("problems", [])) == 0, "total": len(r.get("video_data", [])),
                                      "problems": r.get("problems", []),
                                      "video_data": [{"name": v["name"], "status": v["status"], "problems": v.get("problems", [])} for v in r.get("video_data", [])]}
        except Exception as e:
            results["videocheck"] = {"ok": False, "error": str(e)}

    # ── 黑边检测、字幕、短剧、闪帧（走后台异步，复用现有 staging 管道但跳过 UNC 解析）──
    async_jobs: dict[str, dict] = {}

    # ── 字幕位置检测（异步，递归找视频）──
    if "spos" in features and dist_path.is_dir():
        spos_files = sorted(
            [p for p in dist_path.rglob("*")
             if p.is_file() and p.suffix.lower() in subtitle_position_checker.VIDEO_EXTS],
            key=lambda p: p.name.lower(),
        )
        if spos_files:
            job_id = f"ul_sp_{int(time.time()*1000)}"
            _spos_store[job_id] = {
                "running": True, "total": len(spos_files), "done": 0,
                "current_file": "", "report_path": None, "results": None, "error": None,
                **_owner_fields(user),
            }
            asyncio.create_task(_run_spos_local(job_id, dist_path, cleanup=False, files=spos_files))
            async_jobs["spos"] = {"ok": True, "job_id": job_id, "total": len(spos_files)}
        else:
            async_jobs["spos"] = {"ok": True, "total": 0, "message": "上传目录中未找到视频文件"}

    for func in ["border", "subtitle", "drama", "flash"]:
        if func not in features:
            continue
        if not dist_path.is_dir():
            async_jobs[func] = {"ok": False, "error": "目录不存在"}
            continue
        try:
            VIDEO_EXTS = {".mp4", ".mov", ".avi", ".mkv", ".flv", ".wmv"}
            files = sorted(
                [p for p in dist_path.rglob("*")
                 if p.is_file() and p.suffix.lower() in VIDEO_EXTS],
                key=lambda p: p.name.lower(),
            )
            if not files:
                async_jobs[func] = {"ok": True, "total": 0, "message": "无视频文件"}
                continue

            if func == "border":
                job_id = f"ul_bd_{int(time.time()*1000)}"
                _border_store[job_id] = {"ok": False, "running": True, "path": str(dist_path),
                    "task_name": "本地上传", "vendor": "", "updated_at": time.time(),
                    "total": len(files), "done": 0, "current_file": "", "fail_count": 0, "results": [],
                    "params": {"min_px": 2, "threshold": 16}, **_owner_fields(user)}
                asyncio.create_task(_run_border_local(job_id, files, dist_path))
                async_jobs[func] = {"ok": True, "job_id": job_id, "total": len(files)}

            elif func == "subtitle":
                job_ids = subtitle_worker.submit_jobs(
                    [f for f in files if not Path(f).with_suffix(".srt").exists()],
                    translate_model="qwen", source_lang="en", enhance_audio=True
                )
                for jid in job_ids:
                    job = subtitle_worker.sub_jobs.get(jid)
                    if job is not None:
                        job.update(_owner_fields(user))
                async_jobs[func] = {"ok": True, "job_ids": job_ids, "total": len(files)}

            elif func == "drama":
                import drama_analyzer as _d
                job_id = f"ul_dr_{int(time.time()*1000)}"
                _drama_store[job_id] = {"running": True, "total": len(files), "done": 0,
                    "current_file": "", "report_path": None, "error": None, **_owner_fields(user)}
                asyncio.create_task(_run_drama_local(job_id, files, dist_path))
                async_jobs[func] = {"ok": True, "job_id": job_id, "total": len(files)}

            elif func == "flash":
                job_id = f"ul_fl_{int(time.time()*1000)}"
                store = {
                    "running": True, "total": len(files), "done": 0,
                    "current_file": "", "current_frame": 0,
                    "results": [], "error": None, **_owner_fields(user),
                }
                _flash_jobs[job_id] = store
                asyncio.create_task(_run_flash_local(job_id, files, dist_path))
                async_jobs[func] = {"ok": True, "job_id": job_id, "total": len(files)}

        except Exception as e:
            async_jobs[func] = {"ok": False, "error": str(e)}

    results["async"] = async_jobs
    return {"ok": True, "sync_results": results, "session_id": session_id}


async def _run_border_local(job_id: str, files: list, root: Path):
    loop = asyncio.get_event_loop()
    try:
        for f in files:
            fname = Path(f).name
            _border_store[job_id]["current_file"] = fname
            _border_store[job_id]["updated_at"] = time.time()
            result = await loop.run_in_executor(None, lambda fp=f: border_checker.check_video(fp, min_px=2, threshold=16))
            _border_store[job_id]["results"].append(result)
            _border_store[job_id]["done"] = len(_border_store[job_id]["results"])
    finally:
        _border_store[job_id]["running"] = False
        _border_store[job_id]["ok"] = True
        fc = sum(1 for r in _border_store[job_id]["results"] if not r["ok"])
        _border_store[job_id]["fail_count"] = fc
        # 生成报告
        rid = _save_border_report(_border_store[job_id])
        if rid:
            _border_store[job_id]["report_url"] = f"/api/video/border-report/{rid}"


async def _run_drama_local(job_id: str, files: list, root: Path):
    import drama_analyzer as _d
    loop = asyncio.get_event_loop()
    try:
        def _progress(done, total, name):
            _drama_store[job_id]["done"] = done
            _drama_store[job_id]["current_file"] = name
        episodes = await loop.run_in_executor(
            None,
            lambda: _d.analyze_files(
                [Path(f) for f in files], progress_cb=_progress
            ),
        )
        html = _d.make_report_html(str(root), episodes)
        report_path = root / "短剧拆解报告.html"
        report_path.write_bytes(html.encode("utf-8"))
        _drama_store[job_id]["report_path"] = str(report_path)
    except Exception as e:
        _drama_store[job_id]["error"] = str(e)
    finally:
        _drama_store[job_id]["running"] = False


async def _run_flash_local(job_id: str, files: list, root: Path):
    loop = asyncio.get_event_loop()
    store = _flash_jobs[job_id]
    try:
        # 逐文件检测（支持子目录），进度回填 store
        results = []
        sorted_files = sorted(files, key=lambda p: Path(p).name.lower())
        for i, f in enumerate(sorted_files):
            store["current_file"] = Path(f).name
            r = await loop.run_in_executor(
                None,
                lambda fp=f: flash_checker.detect_flash_frames(
                    fp, max_flash_frames=5, diff_threshold=30.0, thumb_w=320,
                ),
            )
            results.append({
                "file": Path(f).name,
                "flash_events": r.get("flash_events", []),
                "ok": r.get("ok", False),
                "error": r.get("error"),
            })
            store["done"] = i + 1
        store["results"] = results
        # 生成 HTML 报告（保存到上传会话目录，供 /api/flash/report 读取）
        html = flash_checker.make_report_html(str(root), results)
        report_path = root / "闪帧检测报告.html"
        report_path.write_bytes(html.encode("utf-8"))
        store["report_path"] = str(report_path)
    except Exception as e:
        store["error"] = str(e)
    finally:
        store["running"] = False


async def _run_spos_local(job_id: str, root: Path, cleanup: bool = False, files: list | None = None):
    """远程/上传场景的字幕位置检测 runner：不走暂存清理（目录由会话生命周期管理）。
    files 传入时逐文件检测（支持子目录），否则按 root 顶层扫描。"""
    loop = asyncio.get_event_loop()
    store = _spos_store[job_id]
    try:
        if files:
            results = []
            sorted_files = sorted(files, key=lambda p: p.name.lower())
            for i, vf in enumerate(sorted_files):
                store["done"] = i
                store["current_file"] = vf.name
                r = await loop.run_in_executor(
                    None, subtitle_position_checker.check_video, str(vf)
                )
                results.append(r)
            store["done"] = len(results)
        else:
            def _progress(done, total, name):
                store["done"] = done
                store["current_file"] = name
            results = await loop.run_in_executor(
                None,
                lambda: subtitle_position_checker.check_folder(str(root), progress_cb=_progress),
            )
        store["results"] = results
        html = subtitle_position_checker.make_report_html(str(root), results)
        report_path = root / "字幕位置检测报告.html"
        report_path.write_bytes(html.encode("utf-8"))
        store["report_path"] = str(report_path)
    except Exception as e:
        store["error"] = str(e)
    finally:
        store["running"] = False
        if cleanup:
            _cleanup_folder(root)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8765, reload=False)
