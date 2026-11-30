"""
视频字幕位置检测模块 — subtitle_position_checker.py
纯图像分析：逐集定时抽帧 → OCR 判定「一行字幕」帧 → 识别字幕条带的具体垂直位置。

输出每集结果：
    {
        "name":      文件名（EP1.mp4）
        "ok":        bool
        "y_pct":     字幕条带中心 Y 占画面高度百分比（0~100，数值越大越靠下）
        "y_top":     字幕条带上边缘 Y 百分比（0~100）
        "screenshot": 代表帧 JPEG base64（该集首个合格单行字幕帧）
        "samples":   收集到的合格样本数
        "time_sec":  代表帧所在时间秒
        "error":     错误信息 / None
    }

报告（make_report_html）：
    按实测 y 高度自动分组（不做人为档位），每组一个区块，截图下标注集数。
"""
from __future__ import annotations

import base64
import gc
import os
import time
import cv2
import numpy as np
from pathlib import Path

VIDEO_EXTS = {'.mp4', '.mov', '.avi', '.mkv', '.flv', '.wmv', '.m4v'}

# ─── 配置 ──────────────────────────────────────────────────────────────────
SAMPLE_INTERVAL_SEC  = 1.0        # 抽帧间隔（秒）
MIN_VALID_SAMPLES    = 3          # 每集收满 N 个合格样本即早停
MAX_OCR_FRAMES       = 240        # 每集最多 OCR 帧数上限（防死循环/长片超时）
MIN_TEXT_WIDTH_RATIO = 0.18       # 字幕行最小宽度占比（过滤角落小字）
GROUP_TOLERANCE      = 1.0        # 报告分组容差（y_pct 差异 ≤ 此值归为同组）
JPEG_QUALITY         = 75

# 提速策略
CROP_FROM_Y_RATIO    = 0.45       # 只把画面 y≥45% 的下半区喂给 OCR（字幕几乎都在下半）
CHEAP_MIN_STD        = 8.0        # 检测带灰度标准差低于此值视为纯色/黑场，跳过 OCR
CHEAP_MIN_MEAN       = 8.0        # 检测带平均亮度低于此值视为黑场，跳过 OCR

_OCR = None          # 惰性全局 OCR 单例
_OCR_LOCKED = False


def _maybe_subtitle_frame(gray: np.ndarray) -> bool:
    """
    廉价粗筛：只拦「明显无内容」的帧。
    检测与 OCR 相同的下半带（y ≥ 45%）；若该带接近纯色/全黑（黑场、纯背景、转场），
    则几乎不可能有字幕，跳过 OCR。成本极低。
    """
    h = gray.shape[0]
    band = gray[int(h * CROP_FROM_Y_RATIO):, :]
    small = cv2.resize(band, (0, 0), fx=0.15, fy=0.15,
                       interpolation=cv2.INTER_AREA)
    return small.std() > CHEAP_MIN_STD and float(small.mean()) > CHEAP_MIN_MEAN


def _get_ocr():
    """惰性创建 RapidOCR 单例（det-only，进程内复用）。"""
    global _OCR, _OCR_LOCKED
    if _OCR is not None:
        return _OCR
    if _OCR_LOCKED:
        return None
    _OCR_LOCKED = True
    try:
        from rapidocr import RapidOCR
        # det-only：只检测文本区域，不做识别/方向分类（位置/行数判定用 bbox 即可，速度最快）
        params = {
            "Global.use_rec": False,
            "Global.use_cls": False,
            "Global.log_level": "ERROR",
        }
        _OCR = RapidOCR(params=params)
        # 预热一次
        blank = np.zeros((64, 256, 3), dtype=np.uint8)
        try:
            _OCR(blank)
        except Exception:
            pass
        print("[字幕位置] RapidOCR 就绪（det-only）")
    except Exception as e:
        print(f"[字幕位置] OCR 加载失败: {e}")
        _OCR = None
    finally:
        _OCR_LOCKED = False
    return _OCR


def _ocr_frame(ocr, frame_bgr: np.ndarray):
    """对单帧跑 det-only OCR，返回 [(x1,y1,x2,y2,score), ...] 外接框列表。"""
    try:
        out = ocr(frame_bgr)
    except Exception as e:
        print(f"[字幕位置] OCR 调用异常: {e}")
        return []
    boxes  = getattr(out, "boxes", None)
    scores = getattr(out, "scores", None)
    if boxes is None:
        return []
    try:
        boxes = np.asarray(boxes, dtype=np.float32)
    except Exception:
        return []
    rows = []
    for i in range(len(boxes)):
        poly = boxes[i]
        if poly.ndim != 2 or poly.shape != (4, 2):
            continue
        xs = poly[:, 0]; ys = poly[:, 1]
        sc = float(scores[i]) if (scores is not None and i < len(scores)) else 1.0
        rows.append((float(xs.min()), float(ys.min()), float(xs.max()), float(ys.max()), sc))
    return rows


def _find_subtitle_line(ocr, frame_bgr: np.ndarray):
    """
    在单帧中寻找「单行字幕」：
      - 只裁画面下半区喂 det（提速），坐标换算回全帧
      - det 出全部文字行 bbox
      - 过滤过短行（水印/logo 宽度小）
      - 若只剩一层文本 → 判为一行字幕
    返回 (y_center_pct, y_top_pct) 或 None
    """
    h, w = frame_bgr.shape[:2]
    # 裁剪：只保留 y >= crop_top 的下半区（字幕几乎都在下半，顶部 logo/标题被排除）
    crop_top = int(h * CROP_FROM_Y_RATIO)
    crop = frame_bgr[crop_top:, :]
    raw_rows = _ocr_frame(ocr, crop)
    if not raw_rows:
        return None
    # 把裁剪区坐标换算回全帧坐标
    rows = [(x1, y1 + crop_top, x2, y2 + crop_top, sc) for (x1, y1, x2, y2, sc) in raw_rows]

    # 过滤：收集候选字幕行
    lines = []  # dict(x1,x2,y1,y2,yc)
    for (x1, y1, x2, y2, _sc) in rows:
        bw = x2 - x1
        bh = y2 - y1
        # 宽度占比太小 = 角标/水印/短字
        if bw < w * MIN_TEXT_WIDTH_RATIO:
            continue
        # 字幕单行厚度应在画面 1.2%~10% 之间
        if bh > h * 0.10:
            continue
        if bh < h * 0.012:
            continue
        lines.append({"x1": x1, "x2": x2, "y1": y1, "y2": y2, "yc": (y1 + y2) / 2})

    if not lines:
        return None

    # 分层：把 y 中心接近的文本行并入同一层
    lines.sort(key=lambda t: t["yc"])
    layers = []
    for ln in lines:
        for lay in layers:
            if abs(ln["yc"] - lay["yc"]) < max(lay["h"] * 0.9, h * 0.015):
                lay["items"].append(ln)
                lay["y1"] = min(i["y1"] for i in lay["items"])
                lay["y2"] = max(i["y2"] for i in lay["items"])
                lay["yc"] = (lay["y1"] + lay["y2"]) / 2
                lay["h"]  = lay["y2"] - lay["y1"]
                break
        else:
            layers.append({
                "items": [ln],
                "y1": ln["y1"], "y2": ln["y2"],
                "yc": ln["yc"], "h": ln["y2"] - ln["y1"],
            })

    # 只有一层文本 = 一行字幕；多层（两行字幕/上下都有字）跳过
    if len(layers) != 1:
        return None

    lay = layers[0]
    # 一行字幕的总宽应够宽（覆盖多数画面宽度），避免只框到半个词
    total_w = max(i["x2"] for i in lay["items"]) - min(i["x1"] for i in lay["items"])
    if total_w < w * 0.3:
        return None
    y_c_pct = lay["yc"] / h * 100
    y_t_pct = lay["y1"] / h * 100
    return y_c_pct, y_t_pct


def check_video(video_path: str, interval_sec: float = SAMPLE_INTERVAL_SEC,
                max_frames: int = MAX_OCR_FRAMES,
                progress_cb=None, stop_flag=None) -> dict:
    """检测单个视频的字幕位置，返回结果 dict。"""
    name = Path(video_path).name
    result = {"name": name, "ok": False, "y_pct": None, "y_top": None,
              "screenshot": None, "samples": 0, "time_sec": None, "error": None}

    ocr = _get_ocr()
    if ocr is None:
        result["error"] = "OCR 初始化失败"
        return result

    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        result["error"] = "无法打开视频"
        return result

    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    duration = total / fps if fps else 0
    step = max(1, int(fps * interval_sec))

    frame_idx = 0
    ocr_count = 0
    valid_ys = []
    best = None          # 最早合格样本 (y_c, y_t, b64)
    shot_ok = False

    try:
        while cap.isOpened():
            if stop_flag and stop_flag():
                break
            ret, frame = cap.read()
            if not ret:
                break

            if frame_idx % step == 0:
                if ocr_count >= max_frames:
                    break
                # 廉价粗筛：底部无高对比文字（黑场/纯色/无字幕段）直接跳过，不跑 OCR
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                if _maybe_subtitle_frame(gray):
                    ocr_count += 1
                    found = _find_subtitle_line(ocr, frame)
                    if found:
                        y_c, y_t = found[0], found[1]
                        valid_ys.append((y_c, y_t, frame_idx / fps))
                        if best is None:
                            _, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY])
                            best = (y_c, y_t, base64.b64encode(buf).decode(), frame_idx / fps)
                        shot_ok = True
                        if len(valid_ys) >= MIN_VALID_SAMPLES:
                            break
            frame_idx += 1
    finally:
        cap.release()

    if not shot_ok:
        result["error"] = "未找到单行字幕帧（可能整片无字幕或均为多行字幕）"
        return result

    # 取中位数位置，避免个别 OCR 噪声
    ys = sorted(v[0] for v in valid_ys)
    y_c_med = ys[len(ys) // 2]
    result.update({
        "ok": True,
        "y_pct": round(y_c_med, 2),
        "y_top": round(best[1], 2) if best else None,
        "screenshot": best[2] if best else None,
        "samples": len(valid_ys),
        "time_sec": round(best[3], 1) if best else None,
    })
    return result


def check_folder(folder: str, interval_sec: float = SAMPLE_INTERVAL_SEC,
                 progress_cb=None, stop_flag=None) -> list[dict]:
    """扫描文件夹内所有视频，返回每集字幕位置结果列表。"""
    folder_path = Path(folder)
    files = sorted(
        [p for p in folder_path.iterdir()
         if p.is_file() and p.suffix.lower() in VIDEO_EXTS],
        key=lambda p: p.name.lower(),
    )
    results = []
    total = len(files)
    for i, vf in enumerate(files):
        if stop_flag and stop_flag():
            break
        if progress_cb:
            progress_cb(i, total, vf.name)
        r = check_video(str(vf), interval_sec=interval_sec,
                        progress_cb=progress_cb, stop_flag=stop_flag)
        results.append(r)
        if progress_cb:
            progress_cb(i + 1, total, vf.name)
    return results


# ─────────────────────────────────────────────────────────────────────────────
# 报告生成
# ─────────────────────────────────────────────────────────────────────────────

def _fmt_ep(name: str) -> str:
    """从文件名提取 EP 编号做展示（EP3.mp4 → EP3）。"""
    p = Path(name).stem
    return p if p.upper().startswith("EP") else name


def make_report_html(folder: str, results: list[dict], folder_name: str = "") -> str:
    """按实测字幕高度自动分组生成自包含 HTML 报告。"""
    import html as _h
    from datetime import datetime

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    folder_name = folder_name or Path(folder).name
    ok_list = [r for r in results if r.get("ok")]
    err_list = [r for r in results if not r.get("ok")]

    # 按 y_pct 聚类分组（容差 GROUP_TOLERANCE）
    groups: list[dict] = []
    for r in sorted(ok_list, key=lambda x: x["y_pct"]):
        placed = False
        for g in groups:
            if abs(g["y"] - r["y_pct"]) <= GROUP_TOLERANCE:
                g["items"].append(r)
                g["y"] = round(sum(i["y_pct"] for i in g["items"]) / len(g["items"]), 2)
                placed = True
                break
        if not placed:
            groups.append({"y": r["y_pct"], "items": [r]})

    # 主组：样本最多的
    main_y = max(groups, key=lambda g: len(g["items"]))["y"] if groups else None
    groups.sort(key=lambda g: -len(g["items"]))

    cards = ""
    for g in groups:
        is_main = main_y is not None and abs(g["y"] - main_y) <= GROUP_TOLERANCE
        cls = "ok" if is_main else "warn"
        badge = "正常位置" if is_main else "位置偏移"
        items_html = ""
        for r in sorted(g["items"], key=lambda x: _fmt_ep(x["name"])):
            img = r.get("screenshot") or ""
            ep = _fmt_ep(r["name"])
            items_html += (
                f'<div class="thumb-item">'
                f'<img class="thumb" src="data:image/jpeg;base64,{img}" '
                f'title="字幕Y {r["y_pct"]}%">'
                f'<div class="thumb-label">{_h.escape(ep)}<br>Y {r["y_pct"]:.1f}%</div>'
                f'</div>'
            )
        cards += (
            f'<div class="episode-card">'
            f'<div class="ep-name">字幕高度 {g["y"]:.1f}%'
            f'<span class="badge {cls}">{badge}</span>'
            f'<span class="ep-count">{len(g["items"])} 集</span></div>'
            f'<div class="thumbs-grid">{items_html}</div></div>'
        )

    err_html = ""
    for r in err_list:
        err_html += (
            f'<div class="error-item"><span class="vname">{_h.escape(r["name"])}</span>'
            f'<span class="badge err">✗ {_h.escape(str(r["error"]))}</span></div>'
        )

    summary = f"共检测 {len(results)} 个视频"
    if main_y is not None:
        summary += f" ｜ 主流字幕高度 {main_y:.1f}% ｜ 偏移 {sum(1 for g in groups if abs(g['y']-main_y)>GROUP_TOLERANCE)} 组"
    ok_cnt = len(ok_list)
    sum_cls = "ok" if not err_list and len(groups) <= 1 else "warn"
    sum_txt = f"✓ 全部 {ok_cnt} 集字幕位置一致" if (ok_cnt and len(groups) <= 1 and not err_list) else f"⚠ 检测完成：{ok_cnt} 集正常" + (f"，{len(err_list)} 集失败" if err_list else "") + (f"，位置分 {len(groups)} 组" if len(groups) > 1 else "")

    return f'''<!DOCTYPE html><html lang="zh-CN"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>字幕位置检测报告 — {_h.escape(folder_name)}</title>
<style>
*,*::before,*::after{{box-sizing:border-box;margin:0;padding:0}}
body{{font-family:"Microsoft YaHei","PingFang SC",system-ui,sans-serif;font-size:14px;color:#1f2328;background:#f9f7f3;padding:24px}}
h1{{font-size:20px;font-weight:700;color:#0f766e;margin-bottom:8px}}
.meta{{font-size:12px;color:#6b7280;margin-bottom:20px;line-height:1.8}}
.sumbar{{display:flex;gap:10px;flex-wrap:wrap;margin-bottom:24px;padding:12px 16px;background:#fff;border:1px solid #e2ddd4;border-radius:10px;align-items:center}}
.sitem{{font-size:13px;font-weight:600}}
.badge{{display:inline-flex;align-items:center;padding:2px 10px;border-radius:99px;font-size:12px;font-weight:600;margin-left:8px}}
.badge.ok{{background:#dcfce7;color:#166534}}.badge.warn{{background:#fff7ed;color:#c2410c}}.badge.err{{background:#fee2e2;color:#b91c1c}}
.ep-count{{font-size:12px;color:#9ca3af;font-weight:400;margin-left:10px}}
.episode-card{{background:#fff;border:1px solid #e2ddd4;border-radius:10px;padding:16px;margin-bottom:16px}}
.ep-name{{font-size:14px;font-weight:700;color:#1f2328;margin-bottom:12px;padding-bottom:8px;border-bottom:2px solid #f0f0f0}}
.thumbs-grid{{display:grid;grid-template-columns:repeat(6,minmax(0,1fr));gap:12px}}
.thumb-item{{display:flex;flex-direction:column;align-items:stretch;gap:6px}}
.thumb{{width:100%;height:auto;display:block;border:1px solid #e2ddd4;border-radius:6px}}
.thumb-label{{font-size:11px;color:#6b7280;line-height:1.4;text-align:center}}
.error-item{{background:#fff;border:1px solid #fca5a5;border-radius:10px;padding:12px 16px;margin-bottom:8px;display:flex;align-items:center;gap:10px}}
.error-item .vname{{flex:1;font-weight:600}}
@media (max-width: 1400px){{.thumbs-grid{{grid-template-columns:repeat(4,minmax(0,1fr))}}}}
@media (max-width: 900px){{.thumbs-grid{{grid-template-columns:repeat(3,minmax(0,1fr))}}}}
@media (max-width: 600px){{.thumbs-grid{{grid-template-columns:repeat(2,minmax(0,1fr))}}}}
</style></head><body>
<h1>💬 字幕位置检测报告</h1>
<div class="meta"><div>检测路径：{_h.escape(folder)}</div><div>检测时间：{now} &nbsp;|&nbsp; 抽帧间隔 1 秒 · 每集取单行字幕帧</div></div>
<div class="sumbar"><span class="sitem">{summary}</span><span class="badge {sum_cls}">{sum_txt}</span></div>
{cards}
{err_html}
</body></html>'''


def _cleanup_ocr():
    """释放 OCR 占用（进程内复用单例，一般无需手动调用）。"""
    global _OCR
    _OCR = None
    gc.collect()
