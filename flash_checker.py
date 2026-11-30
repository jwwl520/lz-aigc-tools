"""闪帧检测模块

检测视频剪辑时时间线上遗漏的极短镜头（1~N 帧），
即两个切换点之间间距过短的情况。
"""
from __future__ import annotations

import base64
import subprocess
import time
from pathlib import Path

try:
    import numpy as np
    _NP_OK = True
except ImportError:
    _NP_OK = False

VIDEO_EXTS = {".mp4", ".mov", ".avi", ".mkv", ".flv", ".wmv"}

# 缩略帧尺寸（逐帧差值计算用，越小越快）
_FW = 64
_FH = 36
_FRAME_SIZE = _FW * _FH


def _get_fps(video_path: str) -> float:
    """用 ffprobe 获取视频帧率，失败返回 30.0"""
    cmd = [
        "ffprobe", "-v", "quiet",
        "-select_streams", "v:0",
        "-show_entries", "stream=r_frame_rate",
        "-of", "csv=p=0",
        video_path,
    ]
    try:
        out = subprocess.check_output(
            cmd, stderr=subprocess.DEVNULL, timeout=10,
            encoding="utf-8", errors="replace"
        ).strip()
        if "/" in out:
            a, b = out.split("/")
            return float(a) / float(b)
        return float(out)
    except Exception:
        return 30.0


def _extract_frame_jpg(video_path: str, time_sec: float, thumb_w: int = 320) -> str | None:
    """提取指定时间点的帧，返回 base64 JPEG 字符串，失败返回 None"""
    cmd = [
        "ffmpeg", "-y",
        "-ss", f"{time_sec:.4f}",
        "-i", video_path,
        "-vframes", "1",
        "-vf", f"scale={thumb_w}:-1",
        "-f", "image2pipe",
        "-vcodec", "mjpeg",
        "pipe:1",
    ]
    try:
        data = subprocess.check_output(cmd, stderr=subprocess.DEVNULL, timeout=15)
        return base64.b64encode(data).decode("ascii")
    except Exception:
        return None


def detect_flash_frames(
    video_path: str,
    max_flash_frames: int = 5,
    diff_threshold: float = 30.0,
    thumb_w: int = 320,
    progress_cb=None,
    log=print,
) -> dict:
    """
    检测单个视频的闪帧。

    原理：
      1. 用 ffmpeg 将每帧缩小到 64×36 灰度图，逐帧计算平均像素差
      2. 差值 >= diff_threshold → 切换点
      3. 相邻两个切换点间距 <= max_flash_frames → 闪帧事件

    返回：
    {
        "ok": bool,
        "file": str,
        "fps": float,
        "total_frames": int,
        "flash_events": [
            {
                "start_frame": int,
                "end_frame": int,
                "frame_count": int,   # 闪帧持续帧数
                "start_time": float,  # 秒
                "tc": str,            # 时间码 HH:MM:SS:FF
                "screenshot": str | None,  # base64 JPEG
            }
        ],
        "error": str | None,
    }
    """
    name = Path(video_path).name

    if not _NP_OK:
        return {
            "ok": False, "file": name, "fps": 0, "total_frames": 0,
            "flash_events": [],
            "error": "未安装 numpy，请运行：pip install numpy",
        }

    fps = _get_fps(video_path)
    if fps <= 0:
        fps = 30.0

    log(f"开始闪帧检测：{name}（fps={fps:.2f}）")

    # ── 启动 ffmpeg 原始帧管道 ──
    cmd = [
        "ffmpeg", "-i", video_path,
        "-vf", f"scale={_FW}:{_FH}",
        "-f", "rawvideo",
        "-pix_fmt", "gray",
        "pipe:1",
    ]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except FileNotFoundError:
        return {
            "ok": False, "file": name, "fps": fps, "total_frames": 0,
            "flash_events": [], "error": "找不到 ffmpeg，请确认已安装并在 PATH 中",
        }

    # ── 逐帧读取并计算差值 ──
    cut_frames: list[int] = []
    prev_frame: np.ndarray | None = None
    frame_idx = 0

    try:
        while True:
            raw = proc.stdout.read(_FRAME_SIZE)
            if len(raw) < _FRAME_SIZE:
                break

            frame = np.frombuffer(raw, dtype=np.uint8).astype(np.float32)

            if prev_frame is not None:
                diff = np.mean(np.abs(frame - prev_frame))
                if diff >= diff_threshold:
                    cut_frames.append(frame_idx)

            prev_frame = frame
            frame_idx += 1

            if progress_cb and frame_idx % 300 == 0:
                progress_cb(frame_idx)
    finally:
        try:
            proc.stdout.close()
        except Exception:
            pass
        proc.wait()

    if progress_cb:
        progress_cb(frame_idx)

    log(f"{name}：{frame_idx} 帧，检测到 {len(cut_frames)} 个切换点")

    # ── 查找闪帧事件 ──
    def _tc(frame: int) -> str:
        total_sec = frame / fps
        h = int(total_sec // 3600)
        m = int((total_sec % 3600) // 60)
        s = int(total_sec % 60)
        f = int((total_sec - int(total_sec)) * fps)
        return f"{h:02d}:{m:02d}:{s:02d}:{f:02d}"

    flash_events: list[dict] = []
    i = 0
    while i < len(cut_frames) - 1:
        gap = cut_frames[i + 1] - cut_frames[i]
        if 0 < gap <= max_flash_frames:
            start_frame = cut_frames[i]
            end_frame   = cut_frames[i + 1] - 1
            start_time  = start_frame / fps
            screenshot  = _extract_frame_jpg(video_path, start_time, thumb_w)
            flash_events.append({
                "start_frame": start_frame,
                "end_frame":   end_frame,
                "frame_count": gap,
                "start_time":  round(start_time, 3),
                "tc":          _tc(start_frame),
                "screenshot":  screenshot,
            })
            log(f"  [FLASH] @ {_tc(start_frame)}  共{gap}帧")
            i += 2   # 跳过已配对的切换点，避免重复报告
        else:
            i += 1

    return {
        "ok":           True,
        "file":         name,
        "fps":          round(fps, 2),
        "total_frames": frame_idx,
        "flash_events": flash_events,
        "error":        None,
    }


def check_folder_flash(
    folder_path: str,
    max_flash_frames: int = 5,
    diff_threshold: float = 30.0,
    thumb_w: int = 320,
    store: dict | None = None,
    log=print,
) -> list[dict]:
    """
    检测文件夹内所有视频的闪帧，通过 store 实时更新进度。

    store 结构（由调用方传入并持有引用）：
    {
        "running": bool,
        "total": int,
        "done": int,
        "current_file": str,
        "current_frame": int,
        "results": list[dict],
    }
    """
    folder = Path(folder_path)
    files = sorted(
        [p for p in folder.iterdir()
         if p.is_file() and p.suffix.lower() in VIDEO_EXTS],
        key=lambda p: p.name.lower(),
    )

    results: list[dict] = []

    for idx, f in enumerate(files):
        if store is not None:
            store["done"]         = idx
            store["current_file"] = f.name
            store["current_frame"] = 0

        def _progress(done_frames, _f=f):
            if store is not None:
                store["current_frame"] = done_frames

        result = detect_flash_frames(
            str(f),
            max_flash_frames=max_flash_frames,
            diff_threshold=diff_threshold,
            thumb_w=thumb_w,
            progress_cb=_progress,
            log=log,
        )
        results.append(result)

        if store is not None:
            store["results"] = list(results)

    if store is not None:
        store["done"]         = len(files)
        store["current_file"] = ""
        store["running"]      = False

    return results


# ─────────────────────────────────────────────────────────────────────────────
# 报告生成：闪帧检测 HTML 报告（与黑边报告同款卡片排版，截图点击放大查看）
# ─────────────────────────────────────────────────────────────────────────────
def make_report_html(folder: str, results: list) -> str:
    """生成闪帧检测 HTML 报告（与黑边报告同款卡片排版，截图点击放大查看）。"""
    import html as _h
    from datetime import datetime

    total_flash = sum(len(r.get("flash_events", [])) for r in results)
    folder_name = Path(folder).name if folder else "未知"
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    cards = ""
    for r in results:
        if r.get("error"):
            cards += (f'<div class="error-item"><span class="vname">{_h.escape(r["file"])}</span>'
                      f'<span class="badge err">✗ 错误：{_h.escape(str(r["error"]))}</span></div>\n')
            continue
        events = r.get("flash_events") or []
        if not events:
            cards += (f'<div class="episode-card"><div class="ep-name ep-ok">✓ {_h.escape(r["file"])}'
                      f'<span class="badge ok">无闪帧</span></div></div>\n')
            continue
        thumbs_grid = ""
        for ev in events:
            ss = ev.get("screenshot", "")
            if not ss:
                continue
            img_id = f"img_{id(ev)}"
            tc = _h.escape(ev.get("tc", ""))
            fc = ev.get("frame_count", 0)
            thumbs_grid += (f'<div class="thumb-item">'
                            f'<img class="thumb" src="data:image/jpeg;base64,{ss}" id="{img_id}" '
                            f'onclick="openLightbox(\'{img_id}\')" title="{tc} 共 {fc} 帧">'
                            f'<div class="thumb-label">⏱ {tc}<br>{fc} 帧</div>'
                            f'</div>')
        cards += (f'<div class="episode-card"><div class="ep-name">⚡ {_h.escape(r["file"])}'
                  f'<span class="badge err">共 {len(events)} 处闪帧</span></div>'
                  f'<div class="thumbs-grid">{thumbs_grid}</div></div>\n')

    sum_cls = "ok" if total_flash == 0 else "warn"
    sum_txt = "✓ 未发现闪帧" if total_flash == 0 else f"⚠ 发现 {total_flash} 处闪帧"
    return f'''<!DOCTYPE html><html lang="zh-CN"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>闪帧检测报告 — {_h.escape(folder_name)}</title>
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
.ep-name{{font-size:14px;font-weight:700;color:#1f2328;margin-bottom:12px;padding-bottom:8px;border-bottom:2px solid #f0f0f0;display:flex;align-items:center;gap:8px;flex-wrap:wrap}}
.ep-name.ep-ok{{margin-bottom:0;padding-bottom:0;border-bottom:none;font-weight:600;color:#374151}}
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
<h1>⚡ 闪帧检测报告</h1>
<div class="meta">
  <div>检测路径：{_h.escape(folder)}</div>
  <div>检测时间：{now}</div>
</div>
<div class="sumbar">
  <span class="sitem">共 <strong>{len(results)}</strong> 个视频</span>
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
