"""封面图片检查模块"""
from __future__ import annotations

import os
from pathlib import Path

try:
    from PIL import Image
    _PIL_OK = True
except ImportError:
    _PIL_OK = False

# ──────────────────────────────────────────────
# 规格定义
# ──────────────────────────────────────────────
# 每条规格：
#   keywords     — 文件名必须同时包含的关键词列表（不区分大小写，AND 逻辑）
#   label        — 展示名称
#   expected_w   — 期望宽度（None = 不固定）
#   expected_h   — 期望高度（None = 不固定）
#   min_h        — 最小高度（用于4K规格）
#   check_ratio  — 是否检查 9:16 比例
#   max_kb       — 文件大小上限（KB），None = 不限
# ──────────────────────────────────────────────
SPECS: list[dict] = [
    {
        "keywords": ["592", "840", "无标题"],
        "label": "01-592x840 无标题",
        "expected_w": 592, "expected_h": 840,
        "min_h": None, "check_ratio": False,
        "max_kb": 200,
    },
    {
        "keywords": ["592", "840", "有标题"],
        "label": "01-592x840 有标题",
        "expected_w": 592, "expected_h": 840,
        "min_h": None, "check_ratio": False,
        "max_kb": None,
    },
    {
        "keywords": ["258", "380", "无标题"],
        "label": "02-258x380 无标题",
        "expected_w": 258, "expected_h": 380,
        "min_h": None, "check_ratio": False,
        "max_kb": 200,
    },
    {
        "keywords": ["258", "380", "有标题"],
        "label": "02-258x380 有标题",
        "expected_w": 258, "expected_h": 380,
        "min_h": None, "check_ratio": False,
        "max_kb": None,
    },
    {
        "keywords": ["4k", "无标题"],
        "label": "原图-4K 无标题版本",
        "expected_w": None, "expected_h": None,
        "min_h": 2048, "check_ratio": True,
        "max_kb": 200,
    },
    {
        "keywords": ["4k", "有标题"],
        "label": "原图-4K 有标题版本",
        "expected_w": None, "expected_h": None,
        "min_h": 2048, "check_ratio": True,
        "max_kb": None,
    },
]

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tiff"}
RATIO_TOLERANCE = 0.03   # 9:16 比例允许 ±3%


def _find_file(folder: Path, keywords: list[str]) -> Path | None:
    """在 folder 中模糊匹配文件名：文件名（不含扩展名）必须同时包含所有关键词，不区分大小写"""
    kws = [k.lower() for k in keywords]
    for f in folder.iterdir():
        if f.is_file() and f.suffix.lower() in IMAGE_EXTS:
            name_lower = f.stem.lower()
            if all(kw in name_lower for kw in kws):
                return f
    return None


def _check_ratio_9_16(w: int, h: int) -> bool:
    """检查是否接近 9:16（竖版）"""
    expected = 9 / 16
    actual = w / h
    return abs(actual - expected) / expected <= RATIO_TOLERANCE


def check_cover_folder(folder_path: str, log=print) -> dict:
    """
    检查封面文件夹，返回：
    {
        "ok": bool,
        "total": int,          # 规格总数（=6）
        "missing": int,
        "problems": [str],     # 所有问题的文字列表
        "items": [             # 每个规格的检查结果
            {
                "label": str,
                "status": "✓ 通过" | "✗ 缺失" | "⚠ 问题",
                "problems": [str],
                "file_name": str | None,
                "size_kb": float | None,
                "width": int | None,
                "height": int | None,
            }
        ]
    }
    """
    folder = Path(folder_path)
    items = []
    all_problems: list[str] = []

    if not folder.is_dir():
        msg = f"封面文件夹不存在：{folder_path}"
        log(msg)
        return {"ok": False, "total": len(SPECS), "missing": len(SPECS),
                "problems": [msg], "items": []}

    if not _PIL_OK:
        log("⚠ 未安装 Pillow，无法检查图片尺寸（pip install pillow）")

    for spec in SPECS:
        item: dict = {
            "label": spec["label"],
            "status": "",
            "problems": [],
            "file_name": None,
            "size_kb": None,
            "width": None,
            "height": None,
        }

        matched = _find_file(folder, spec["keywords"])
        if matched is None:
            item["status"] = "✗ 缺失"
            msg = f"{spec['label']}：文件缺失"
            item["problems"].append("文件缺失")
            all_problems.append(msg)
            log(msg)
            items.append(item)
            continue

        item["file_name"] = matched.name
        size_kb = matched.stat().st_size / 1024
        item["size_kb"] = round(size_kb, 1)

        # ── 文件大小检查 ──
        if spec["max_kb"] is not None and size_kb > spec["max_kb"]:
            prob = f"文件过大 {size_kb:.0f}KB > {spec['max_kb']}KB"
            item["problems"].append(prob)
            all_problems.append(f"{spec['label']}：{prob}")
            log(f"⚠ {spec['label']} — {prob}")

        # ── 尺寸检查 ──
        if _PIL_OK:
            try:
                with Image.open(matched) as img:
                    w, h = img.size
                item["width"]  = w
                item["height"] = h

                # 固定尺寸规格
                if spec["expected_w"] and spec["expected_h"]:
                    if w != spec["expected_w"] or h != spec["expected_h"]:
                        prob = f"尺寸错误 {w}×{h}，应为 {spec['expected_w']}×{spec['expected_h']}"
                        item["problems"].append(prob)
                        all_problems.append(f"{spec['label']}：{prob}")
                        log(f"⚠ {spec['label']} — {prob}")

                # 4K 规格：最小高度 + 比例
                if spec["min_h"] and h < spec["min_h"]:
                    prob = f"分辨率不足 高度 {h}px < {spec['min_h']}px（2K 要求）"
                    item["problems"].append(prob)
                    all_problems.append(f"{spec['label']}：{prob}")
                    log(f"⚠ {spec['label']} — {prob}")

                if spec["check_ratio"] and not _check_ratio_9_16(w, h):
                    actual_ratio = f"{w/h*9:.2f}:16" if h else "?"
                    prob = f"比例非 9:16（实际 {w}×{h}，约 {actual_ratio}）"
                    item["problems"].append(prob)
                    all_problems.append(f"{spec['label']}：{prob}")
                    log(f"⚠ {spec['label']} — {prob}")

            except Exception as e:
                prob = f"无法读取图片：{e}"
                item["problems"].append(prob)
                all_problems.append(f"{spec['label']}：{prob}")
                log(f"✗ {spec['label']} — {prob}")

        item["status"] = "✓ 通过" if not item["problems"] else "⚠ 有问题"
        items.append(item)

    missing_count = sum(1 for it in items if "缺失" in it["status"])
    ok = len(all_problems) == 0
    log(f"封面检查完成：{'全部通过' if ok else f'{len(all_problems)} 个问题'}")
    return {
        "ok": ok,
        "total": len(SPECS),
        "missing": missing_count,
        "problems": all_problems,
        "items": items,
    }
