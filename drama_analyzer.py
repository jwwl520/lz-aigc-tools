"""
短剧拆解分析器 — 核心逻辑
供 main.py 的 API 端点调用，也供水印样本采集工具复用。
"""
from __future__ import annotations

import base64
import html as _h
from datetime import datetime
from pathlib import Path
from typing import Callable

import cv2
import numpy as np

VIDEO_EXTS = {".mp4", ".mov", ".avi", ".mkv", ".flv"}


def analyze_folder(
    folder: str,
    interval_sec: float = 1.0,
    strip_pct: float = 0.12,
    thumb_w: int = 320,
    progress_cb: Callable[[int, int, str], None] | None = None,
    stop_flag: Callable[[], bool] | None = None,
) -> list[dict]:
    """
    扫描 folder 下所有视频文件，返回 episodes 列表。
    每项格式：
      {"name": str, "duration": float,
       "frames": [{"time": float, "b64_top": str, "b64_bot": str}],
       "error": str | None}
    progress_cb(done, total, current_name) — 每完成一个文件调用一次。
    stop_flag() 返回 True 时提前退出。
    """
    folder_path = Path(folder)
    files = sorted(
        [p for p in folder_path.iterdir()
         if p.is_file() and p.suffix.lower() in VIDEO_EXTS],
        key=lambda p: p.name,
    )
    return analyze_files(
        files,
        interval_sec=interval_sec,
        strip_pct=strip_pct,
        thumb_w=thumb_w,
        progress_cb=progress_cb,
        stop_flag=stop_flag,
    )


def analyze_files(
    files: list[Path],
    interval_sec: float = 1.0,
    strip_pct: float = 0.12,
    thumb_w: int = 320,
    progress_cb: Callable[[int, int, str], None] | None = None,
    stop_flag: Callable[[], bool] | None = None,
) -> list[dict]:
    """分析指定的视频文件列表（支持任意目录层级），返回与 analyze_folder 相同的结构。"""
    files = sorted(files, key=lambda p: p.name)
    episodes: list[dict] = []

    for fi, vf in enumerate(files):
        if stop_flag and stop_flag():
            break

        cap = cv2.VideoCapture(str(vf))
        if not cap.isOpened():
            episodes.append({
                "name": vf.name, "frames": [],
                "error": "无法打开文件", "duration": 0,
            })
            if progress_cb:
                progress_cb(fi + 1, len(files), vf.name)
            continue

        fps   = cap.get(cv2.CAP_PROP_FPS) or 30.0
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        step  = max(1, int(fps * interval_sec))
        dur   = total / fps
        frames: list[dict] = []
        idx = 0

        while cap.isOpened():
            if stop_flag and stop_flag():
                break
            ret, frame = cap.read()
            if not ret:
                break
            if idx % step == 0:
                fh, fw = frame.shape[:2]
                sh = max(1, int(fh * strip_pct))
                top_strip = frame[0:sh, :]
                bot_strip = frame[fh - sh:fh, :]
                scale     = min(1.0, thumb_w / fw)
                tw        = max(1, int(fw * scale))
                top_small = cv2.resize(top_strip, (tw, max(1, int(sh * scale))))
                bot_small = cv2.resize(bot_strip, (tw, max(1, int(sh * scale))))
                ok_t, buf_t = cv2.imencode(".jpg", top_small, [cv2.IMWRITE_JPEG_QUALITY, 85])
                ok_b, buf_b = cv2.imencode(".jpg", bot_small, [cv2.IMWRITE_JPEG_QUALITY, 85])
                if ok_t and ok_b:
                    frames.append({
                        "time":    round(idx / fps, 1),
                        "b64_top": base64.b64encode(buf_t).decode(),
                        "b64_bot": base64.b64encode(buf_b).decode(),
                    })
            idx += 1

        cap.release()
        episodes.append({
            "name": vf.name, "frames": frames,
            "duration": dur, "error": None,
        })
        if progress_cb:
            progress_cb(fi + 1, len(files), vf.name)

    return episodes


def make_report_html(
    folder: str,
    episodes: list[dict],
    strip_pct: float = 0.12,
    api_base: str = "",          # 兼容旧调用，已不再使用
) -> str:
    folder_name = Path(folder).name
    now         = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def _fmt(sec: float) -> str:
        m = int(sec // 60); s = int(sec % 60)
        return f"{m}:{s:02d}"

    cards = ""
    for ep_idx, ep in enumerate(episodes):
        name   = ep["name"]
        frames = ep.get("frames") or []
        error  = ep.get("error")
        dur    = ep.get("duration") or 0

        if error:
            cards += (
                f'<div class="error-item">'
                f'<span class="vname">{_h.escape(name)}</span>'
                f'<span class="badge err">✗ {_h.escape(error)}</span>'
                f'</div>\n'
            )
            continue
        if not frames:
            continue

        ep_id = f"ep{ep_idx}"
        grid  = ""
        for i, frm in enumerate(frames):
            fid = f"{ep_id}_f{i}"
            grid += (
                f'<div class="thumb-item">'
                f'<img class="thumb" src="data:image/jpeg;base64,{frm["b64_top"]}"'
                f' id="{fid}_top" onclick="openLightbox(\'{fid}_top\')" title="上条带">'
                f'<div style="height:3px"></div>'
                f'<img class="thumb" src="data:image/jpeg;base64,{frm["b64_bot"]}"'
                f' id="{fid}_bot" onclick="openLightbox(\'{fid}_bot\')" title="下条带">'
                f'<div class="thumb-label">{_fmt(frm["time"])}</div>'
                f'</div>'
            )

        pct_lbl = f"{strip_pct * 100:.0f}%"
        cards += (
            f'<div class="episode-card">'
            f'<div class="ep-name">'
            f'<span>{_h.escape(name)}</span>'
            f'<span class="ep-meta">{len(frames)} 帧 · {_fmt(dur)} · 上下{pct_lbl}条带</span>'
            f'</div>'
            f'<div class="thumbs-grid">{grid}</div>'
            f'</div>\n'
        )

    return f'''<!DOCTYPE html>
<html lang="zh-CN"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>短剧拆解报告 — {_h.escape(folder_name)}</title>
<style>
*,*::before,*::after{{box-sizing:border-box;margin:0;padding:0}}
body{{font-family:"Microsoft YaHei","PingFang SC",system-ui,sans-serif;font-size:14px;color:#1f2328;background:#f9f7f3;padding:24px}}
h1{{font-size:20px;font-weight:700;color:#7c3aed;margin-bottom:8px}}
.meta{{font-size:12px;color:#6b7280;margin-bottom:20px;line-height:1.8}}
.episode-card{{background:#fff;border:1px solid #e2ddd4;border-radius:10px;padding:16px;margin-bottom:16px;transition:box-shadow .2s}}
.episode-card:hover{{box-shadow:0 4px 12px rgba(0,0,0,.08)}}
.ep-name{{font-size:14px;font-weight:700;color:#1f2328;margin-bottom:12px;padding-bottom:8px;border-bottom:2px solid #f0f0f0;display:flex;align-items:center;gap:10px;flex-wrap:wrap}}
.ep-meta{{font-size:12px;font-weight:400;color:#9ca3af;flex:1}}
.thumbs-grid{{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:10px}}
.thumb-item{{display:flex;flex-direction:column;align-items:stretch;gap:4px}}
.thumb{{width:100%;height:auto;display:block;border:2px solid #e2ddd4;border-radius:6px;cursor:zoom-in;transition:box-shadow .2s}}
.thumb:hover{{box-shadow:0 2px 8px rgba(0,0,0,.15)}}
.thumb-label{{font-size:12px;color:#6b7280;text-align:center}}
@media (max-width: 1500px){{.thumbs-grid{{grid-template-columns:repeat(5,minmax(0,1fr))}}}}
@media (max-width: 1100px){{.thumbs-grid{{grid-template-columns:repeat(4,minmax(0,1fr))}}}}
@media (max-width: 820px){{.thumbs-grid{{grid-template-columns:repeat(3,minmax(0,1fr))}}}}
@media (max-width: 560px){{.thumbs-grid{{grid-template-columns:repeat(2,minmax(0,1fr))}}}}
.badge{{display:inline-flex;align-items:center;padding:3px 10px;border-radius:99px;font-size:12px;font-weight:600}}
.badge.err{{background:#fee2e2;color:#b91c1c}}
.error-item{{background:#fff;border:1px solid #fca5a5;border-radius:10px;padding:12px 16px;margin-bottom:8px;display:flex;align-items:center;gap:10px}}
.error-item .vname{{flex:1;font-weight:600}}
.lightbox-overlay{{display:none;position:fixed;top:0;left:0;width:100%;height:100%;background:rgba(0,0,0,.88);z-index:9999;align-items:center;justify-content:center}}
.lightbox-overlay.active{{display:flex}}
.lightbox-img{{max-width:90vw;max-height:90vh;display:block;border-radius:6px}}
.lightbox-close{{position:fixed;top:16px;right:20px;width:38px;height:38px;background:#f3f4f6;border:none;border-radius:50%;cursor:pointer;font-size:22px;color:#374151}}
</style></head><body>
<h1>🎬 短剧拆解报告</h1>
<div class="meta">
  <div>来源文件夹：{_h.escape(folder)}</div>
  <div>生成时间：{now} &nbsp;|&nbsp; 共 {len([e for e in episodes if not e.get("error")])} 集 &nbsp;|&nbsp; 截图区域：上下各 {strip_pct*100:.0f}% 条带</div>
</div>

{cards}

<div id="lightbox" class="lightbox-overlay" onclick="closeLightbox()">
  <button class="lightbox-close" onclick="closeLightbox()">✕</button>
  <img id="lightbox-img" class="lightbox-img" src="" onclick="event.stopPropagation()">
</div>

<script>
function openLightbox(imgId) {{
  document.getElementById('lightbox-img').src = document.getElementById(imgId).src;
  document.getElementById('lightbox').classList.add('active');
}}
function closeLightbox() {{
  document.getElementById('lightbox').classList.remove('active');
  document.getElementById('lightbox-img').src = '';
}}
document.addEventListener('keydown', e => {{ if (e.key === 'Escape') closeLightbox(); }});
</script>
</body></html>'''
