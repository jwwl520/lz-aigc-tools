"""视频黑边检测模块（供 main.py 调用）

逐帧扫描视频，将连续有黑边的帧归并为片段，每个片段附带截图和时间信息。
依赖：opencv-python, numpy
"""
from __future__ import annotations
import base64
import cv2
import numpy as np
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed

# ─── 配置 ──────────────────────────────────────────────────────────────────
BLACK_THRESHOLD = 16     # 亮度 < 此值视为黑色（0-255）
BLACK_RATIO     = 0.98   # 一行/列中黑色像素占比 ≥ 此值才认定为黑边
MAX_SCAN_RATIO  = 0.15   # 最多向内扫描到边长的 15%，避免暗场景误判
REPORT_MIN_PX   = 2      # 黑边厚度 ≥ 此像素才报告（排除 1px 压缩噪声）
VIDEO_EXTS      = {'.mp4', '.mov', '.avi', '.mkv', '.flv', '.wmv'}
# ───────────────────────────────────────────────────────────────────────────


def _is_black_line(line: np.ndarray, threshold: int = BLACK_THRESHOLD, ratio: float = BLACK_RATIO) -> bool:
    return float(np.mean(line < threshold)) >= ratio


def detect_borders(gray: np.ndarray,
                   threshold: int = BLACK_THRESHOLD,
                   ratio: float = BLACK_RATIO,
                   max_scan: float = MAX_SCAN_RATIO) -> dict:
    h, w = gray.shape
    max_v = max(1, int(h * max_scan))
    max_h = max(1, int(w * max_scan))
    result = {'top': 0, 'bottom': 0, 'left': 0, 'right': 0}

    for y in range(max_v):
        if _is_black_line(gray[y, :], threshold, ratio): result['top'] = y + 1
        else: break

    for y in range(h - 1, h - 1 - max_v, -1):
        if _is_black_line(gray[y, :], threshold, ratio): result['bottom'] = h - y
        else: break

    for x in range(max_h):
        if _is_black_line(gray[:, x], threshold, ratio): result['left'] = x + 1
        else: break

    for x in range(w - 1, w - 1 - max_h, -1):
        if _is_black_line(gray[:, x], threshold, ratio): result['right'] = w - x
        else: break

    return result


def _encode_jpg(frame: np.ndarray) -> str:
    """将 BGR 帧编码为 base64 JPEG 字符串（质量 70）。"""
    _, buf = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 70])
    return base64.b64encode(buf).decode()


def check_video(video_path: str, *,
                threshold: int = BLACK_THRESHOLD,
                min_px: int = REPORT_MIN_PX) -> dict:
    """逐帧扫描视频，将连续有黑边的帧归并为片段，每个片段含截图和时间信息。"""
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        return {
            'name': Path(video_path).name,
            'file': video_path,
            'ok': False,
            'error': '无法打开文件',
            'segments': [],
            'resolution': [0, 0],
            'total_frames': 0,
            'fps': 0,
        }

    w   = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    h   = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    fps = cap.get(cv2.CAP_PROP_FPS) or 25.0

    EDGES = ('top', 'bottom', 'left', 'right')
    # 每条边的片段追踪状态
    active     = {e: False for e in EDGES}
    seg_start  = {e: 0     for e in EDGES}
    seg_max_px = {e: 0     for e in EDGES}
    seg_frame  = {e: None  for e in EDGES}   # 片段第一帧用于截图
    segments: list[dict] = []

    frame_idx = 0
    while True:
        ret, frame = cap.read()
        if not ret:
            break
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        bd = detect_borders(gray, threshold=threshold)

        for e in EDGES:
            px = bd[e]
            is_black = px >= min_px
            if is_black and not active[e]:
                # 新片段开始
                active[e]     = True
                seg_start[e]  = frame_idx
                seg_max_px[e] = px
                seg_frame[e]  = frame.copy()
            elif is_black and active[e]:
                # 继续当前片段，记录最大厚度
                if px > seg_max_px[e]:
                    seg_max_px[e] = px
            elif not is_black and active[e]:
                # 片段结束
                active[e] = False
                start_t = seg_start[e] / fps
                end_t   = frame_idx / fps
                segments.append({
                    'edge':        e,
                    'start_frame': seg_start[e],
                    'end_frame':   frame_idx - 1,
                    'start_time':  round(start_t, 2),
                    'end_time':    round(end_t,   2),
                    'duration':    round(end_t - start_t, 2),
                    'max_px':      seg_max_px[e],
                    'screenshot':  _encode_jpg(seg_frame[e]),
                })
        frame_idx += 1

    # 视频结束时关闭还未结束的片段
    for e in EDGES:
        if active[e]:
            start_t = seg_start[e] / fps
            end_t   = frame_idx / fps
            segments.append({
                'edge':        e,
                'start_frame': seg_start[e],
                'end_frame':   frame_idx - 1,
                'start_time':  round(start_t, 2),
                'end_time':    round(end_t,   2),
                'duration':    round(end_t - start_t, 2),
                'max_px':      seg_max_px[e],
                'screenshot':  _encode_jpg(seg_frame[e]),
            })

    cap.release()
    segments.sort(key=lambda s: (s['start_time'], s['edge']))

    return {
        'name':         Path(video_path).name,
        'file':         video_path,
        'ok':           len(segments) == 0,
        'resolution':   [w, h],
        'total_frames': frame_idx,
        'fps':          round(fps, 3),
        'segments':     segments,
        'error':        None,
    }


def check_folder(folder: str, max_workers: int = 4, *,
                 threshold: int = BLACK_THRESHOLD,
                 min_px: int = REPORT_MIN_PX) -> list[dict]:
    """检测文件夹内所有视频，返回结果列表（按文件名排序，多线程并行）。"""
    files = sorted(
        [str(p) for p in Path(folder).iterdir()
         if p.is_file() and p.suffix.lower() in VIDEO_EXTS],
        key=lambda x: Path(x).name.lower(),
    )
    if not files:
        return []
    kw = dict(threshold=threshold, min_px=min_px)
    results: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=min(max_workers, len(files))) as pool:
        futures = {pool.submit(check_video, f, **kw): f for f in files}
        for fut in as_completed(futures):
            results[futures[fut]] = fut.result()
    return [results[f] for f in files]


# ─────────────────────────────────────────────────────────────────────────────
# 报告生成：黑边检测 HTML 报告（完全自包含，截图内嵌 base64）
# ─────────────────────────────────────────────────────────────────────────────
def make_report_html(store: dict) -> str:
    """生成黑边检测报告的静态 HTML 字符串（完全自包含，截图内嵌 base64）。"""
    import html as _h
    from datetime import datetime

    path = store.get("path", "")
    results = store.get("results", [])
    fail_count = store.get("fail_count", 0)
    total = store.get("total", len(results))
    params = store.get("params", {})
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    folder_name = Path(path).name if path else "未知"

    EDGE = {"top": "上", "bottom": "下", "left": "左", "right": "右"}

    def _tc(s: float) -> str:
        h = int(s // 3600); m = int((s % 3600) // 60); sec = int(s % 60)
        return f"{h}:{m:02d}:{sec:02d}" if h > 0 else f"{m}:{sec:02d}"

    def _dur(s: float) -> str:
        return f"{int(s//60)}m{round(s%60)}s" if s >= 60 else f"{s:.1f}s"

    cards = ""
    for v in results:
        if v.get("error"):
            cards += (f'<div class="error-item"><span class="vname">{_h.escape(v["name"])}</span>'
                      f'<span class="badge err">✗ 错误：{_h.escape(str(v["error"]))}</span></div>\n')
            continue
        segs = v.get("segments", [])
        if not segs:
            continue
        # 每集生成一个卡片，内部是黑边段的缩略图网格
        thumbs_grid = ""
        for seg in segs:
            ss = seg.get("screenshot", "")
            if not ss:
                continue
            img_id = _h.escape(f"img_{id(seg)}")
            edge_txt = EDGE.get(seg.get("edge", ""), seg.get("edge", ""))
            max_px = seg.get("max_px", 0)
            dur = seg.get("duration", 0)
            dur_txt = f"{int(dur//60)}m{round(dur%60)}s" if dur >= 60 else f"{dur:.1f}s"
            thumbs_grid += (f'<div class="thumb-item">'
                           f'<img class="thumb" src="data:image/jpeg;base64,{ss}" id="{img_id}" '
                           f'onclick="openLightbox(\'{img_id}\')" title="{_h.escape(edge_txt)}边 {max_px}px">'
                           f'<div class="thumb-label">{_h.escape(edge_txt)}边<br>{max_px}px<br>{_tc(seg.get("start_time",0))}—{_tc(seg.get("end_time",0))}<br>{dur_txt}</div>'
                           f'</div>')
        if thumbs_grid:
            cards += (f'<div class="episode-card"><div class="ep-name">{_h.escape(v["name"])}</div>'
                     f'<div class="thumbs-grid">{thumbs_grid}</div></div>\n')

    sum_cls = "ok" if fail_count == 0 else "warn"
    sum_txt = "✓ 全部无黑边" if fail_count == 0 else f"⚠ {fail_count} 个有黑边"
    return f'''<!DOCTYPE html><html lang="zh-CN"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>黑边检测报告 — {_h.escape(folder_name)}</title>
<style>
*,*::before,*::after{{box-sizing:border-box;margin:0;padding:0}}
body{{font-family:"Microsoft YaHei","PingFang SC",system-ui,sans-serif;font-size:14px;color:#1f2328;background:#f9f7f3;padding:24px}}
h1{{font-size:20px;font-weight:700;color:#0f766e;margin-bottom:8px}}
.meta{{font-size:12px;color:#6b7280;margin-bottom:20px;line-height:1.8}}
.sumbar{{display:flex;gap:10px;flex-wrap:wrap;margin-bottom:24px;padding:12px 16px;background:#fff;border:1px solid #e2ddd4;border-radius:10px;align-items:center}}
.sitem{{font-size:13px;font-weight:600}}
.badge{{display:inline-flex;align-items:center;padding:3px 10px;border-radius:99px;font-size:12px;font-weight:600}}
.badge.ok{{background:#dcfce7;color:#166534}}.badge.warn{{background:#fff7ed;color:#c2410c}}.badge.err{{background:#fee2e2;color:#b91c1c}}
.episode-card{{background:#fff;border:1px solid #e2ddd4;border-radius:10px;padding:16px;margin-bottom:16px;transition:box-shadow 0.2s}}
.episode-card:hover{{box-shadow:0 4px 12px rgba(0,0,0,0.1)}}
.ep-name{{font-size:14px;font-weight:700;color:#1f2328;margin-bottom:12px;padding-bottom:8px;border-bottom:2px solid #f0f0f0}}
.thumbs-grid{{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:12px}}
.thumb-item{{display:flex;flex-direction:column;align-items:stretch;gap:6px}}
.thumb{{width:100%;height:auto;display:block;border:1px solid #e2ddd4;border-radius:6px;cursor:pointer;transition:transform 0.2s,box-shadow 0.2s}}
.thumb:hover{{transform:scale(1.02);box-shadow:0 2px 8px rgba(0,0,0,0.15)}}
.thumb-label{{font-size:11px;color:#6b7280;line-height:1.4;text-align:center}}
.episodes-container{{display:flex;flex-direction:column;gap:16px}}
@media (max-width: 1400px){{.thumbs-grid{{grid-template-columns:repeat(4,minmax(0,1fr))}}}}
@media (max-width: 1100px){{.thumbs-grid{{grid-template-columns:repeat(3,minmax(0,1fr))}}}}
@media (max-width: 780px){{.thumbs-grid{{grid-template-columns:repeat(2,minmax(0,1fr))}}}}
@media (max-width: 520px){{.thumbs-grid{{grid-template-columns:1fr}}}}
.error-item{{background:#fff;border:1px solid #fca5a5;border-radius:10px;padding:12px 16px;margin-bottom:8px;display:flex;align-items:center;gap:10px}}
.error-item .vname{{flex:1;font-weight:600}}
.lightbox-overlay{{display:none;position:fixed;top:0;left:0;width:100%;height:100%;background:#fff;z-index:9999;align-items:center;justify-content:center}}
.lightbox-overlay.active{{display:flex}}
.lightbox-content{{position:relative;max-width:90%;max-height:90%;overflow:auto}}
.lightbox-img{{max-width:100%;max-height:100vh;display:block}}
.lightbox-close{{position:absolute;top:12px;right:12px;width:40px;height:40px;background:#f3f4f6;border:2px solid #d1d5db;border-radius:50%;cursor:pointer;display:flex;align-items:center;justify-content:center;font-size:24px;color:#374151;transition:all 0.2s}}
.lightbox-close:hover{{background:#e5e7eb;border-color:#9ca3af}}
</style></head><body>
<h1>🔲 黑边检测报告</h1>
<div class="meta">
  <div>检测路径：{_h.escape(path)}</div>
  <div>检测时间：{now} &nbsp;|&nbsp; 参数：最小黑边 {params.get("min_px", 2)}px，亮度阈值 {params.get("threshold", 16)}</div>
</div>
<div class="sumbar">
  <span class="sitem">共 <strong>{total}</strong> 个视频</span>
  <span class="badge {sum_cls}">{sum_txt}</span>
</div>
<div class="episodes-container">
{cards}
</div>
<div class="lightbox-overlay" id="lightbox">
  <div class="lightbox-content">
    <div class="lightbox-close" onclick="closeLightbox()">✕</div>
    <img class="lightbox-img" id="lightbox-img" src="">
  </div>
</div>
<script>
function openLightbox(imgId) {{
  const img = document.getElementById(imgId);
  const lightbox = document.getElementById('lightbox');
  const lightboxImg = document.getElementById('lightbox-img');
  if (img) {{
    lightboxImg.src = img.src;
    lightbox.classList.add('active');
  }}
}}
function closeLightbox() {{
  const lightbox = document.getElementById('lightbox');
  lightbox.classList.remove('active');
}}
document.getElementById('lightbox').addEventListener('click', e => {{
  if (e.target.id === 'lightbox') closeLightbox();
}});
</script>
</body></html>'''
