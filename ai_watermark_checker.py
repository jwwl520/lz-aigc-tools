"""
AI水印检测器
- scan_video()   : 逐帧扫描视频，返回疑似帧列表
- add_sample()   : 把一张图保存到数据集（clean / watermark）
- run_training() : 用数据集训练 CNN，更新 watermark_model_cnn.pth
"""
from __future__ import annotations

import base64
import os
import queue
import threading
import time
from pathlib import Path

import cv2
import numpy as np

from ai_watermark_core import (
    MODEL_PATH,
    WatermarkNet,
    data_transforms,
    load_model,
    predict_batch,
)

# ─── 数据集目录结构
#   dataset_watermark/
#     clean/       ← 无水印帧
#     watermark/   ← 有AI水印帧
_BASE_DIR   = Path(__file__).parent
DATASET_DIR = _BASE_DIR / "dataset_watermark"
DATASET_DIR.mkdir(exist_ok=True)
(DATASET_DIR / "clean").mkdir(exist_ok=True)
(DATASET_DIR / "watermark").mkdir(exist_ok=True)

# ─── 全局模型（懒加载，训练完后可热重载）
_model      = None
_model_lock = threading.Lock()


def get_model():
    global _model
    with _model_lock:
        if _model is None:
            _model = load_model()
        return _model


def reload_model():
    global _model
    with _model_lock:
        _model = load_model()
    return _model is not None


# ─────────────────────────────────────────────────────────────────────────────
# 视频扫描
# ─────────────────────────────────────────────────────────────────────────────
def _encode_jpg_b64(frame: np.ndarray, max_w: int = 960) -> str:
    """将 BGR 帧缩放后编码为 base64 JPEG"""
    h, w = frame.shape[:2]
    if w > max_w:
        scale = max_w / w
        frame = cv2.resize(frame, (max_w, int(h * scale)))
    _, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 75])
    return base64.b64encode(buf).decode()


def scan_video(
    video_path: str,
    *,
    check_interval_sec: float = 2.0,
    roi_rect: tuple[float, float, float, float] | None = None,
    confidence_threshold: float = 0.6,
    stop_callback=None,
    progress_callback=None,
) -> list[dict]:
    """
    扫描视频，返回疑似有AI水印的帧列表。

    参数：
        check_interval_sec : 采样间隔（秒）
        roi_rect           : (x,y,w,h) 归一化坐标，None=全帧
        confidence_threshold: 置信度阈值（0~1），模型P(watermark)超过此值才报警
        stop_callback      : 返回 True 时提前终止
        progress_callback  : (done, total) 进度回调

    返回：
        [{"time": float, "confidence": float, "screenshot": base64_str}, ...]
    """
    model = get_model()
    cap   = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        return []

    fps          = cap.get(cv2.CAP_PROP_FPS) or 30
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    interval     = max(1, int(fps * check_interval_sec))

    results: list[dict] = []
    frame_idx   = 0
    done_count  = 0
    total_count = max(1, total_frames // interval)

    BATCH = 32
    pending: list[dict] = []  # {crop, thumb, time}

    def _flush(batch: list[dict]):
        frames   = [item["crop"] for item in batch]
        preds    = predict_batch(model, frames, batch_size=BATCH) if model else [(0, 0.0)] * len(frames)
        for item, (lbl, conf) in zip(batch, preds):
            if model:
                if lbl == 1 and conf >= confidence_threshold:
                    results.append({
                        "time":       item["time"],
                        "confidence": round(conf, 3),
                        "screenshot": _encode_jpg_b64(item["thumb"]),  # 完整帧缩略图
                    })
            # 无模型时不报结果（只供标注）

    while cap.isOpened():
        if stop_callback and stop_callback():
            break

        ret, frame = cap.read()
        if not ret:
            break

        if frame_idx % interval == 0:
            h, w    = frame.shape[:2]
            timestamp = frame_idx / fps

            if roi_rect:
                rx, ry, rw, rh = roi_rect
                x1 = max(0, int(rx * w))
                y1 = max(0, int(ry * h))
                x2 = min(w, x1 + int(rw * w))
                y2 = min(h, y1 + int(rh * h))
                crop = frame[y1:y2, x1:x2].copy()
            else:
                crop = frame.copy()

            # 用于展示的完整帧缩略图（小尺寸，节省内存）
            scale = min(1.0, 320 / w)
            thumb = cv2.resize(frame, (int(w * scale), int(h * scale)))

            pending.append({"crop": crop, "thumb": thumb, "time": timestamp})
            done_count += 1
            if progress_callback:
                progress_callback(done_count, total_count)

            if len(pending) >= BATCH:
                _flush(pending)
                pending = []

        frame_idx += 1

    _flush(pending)
    cap.release()
    return results


# ─────────────────────────────────────────────────────────────────────────────
# 数据集管理
# ─────────────────────────────────────────────────────────────────────────────
def add_sample(image_bytes: bytes, label: str) -> str:
    """
    保存一张标注图到数据集。
    label: "clean" 或 "watermark"
    返回保存路径。
    """
    if label not in ("clean", "watermark"):
        raise ValueError(f"label 必须是 clean 或 watermark，收到: {label}")

    target_dir = DATASET_DIR / label
    fname      = f"{int(time.time() * 1000)}.jpg"
    save_path  = target_dir / fname

    with open(save_path, "wb") as f:
        f.write(image_bytes)
    return str(save_path)


def dataset_stats() -> dict:
    """返回数据集各类别图片数量（支持 jpg/jpeg/png/webp/bmp）"""
    IMG_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
    def _count(folder):
        p = DATASET_DIR / folder
        if not p.exists():
            return 0
        return sum(1 for f in p.iterdir() if f.suffix.lower() in IMG_EXTS)
    return {
        "clean":     _count("clean"),
        "watermark": _count("watermark"),
    }


# ─────────────────────────────────────────────────────────────────────────────
# 训练
# ─────────────────────────────────────────────────────────────────────────────
_train_status: dict = {"running": False, "log": [], "epoch": 0, "epochs": 0, "val_acc": None}


def get_train_status() -> dict:
    return dict(_train_status)


def run_training(epochs: int = 20) -> None:
    """在后台线程中训练模型，结果写入 watermark_model_cnn.pth"""
    if _train_status["running"]:
        return

    def _train():
        _train_status.update({"running": True, "log": [], "epoch": 0, "epochs": epochs, "val_acc": None})

        def log(msg: str):
            print(msg)
            _train_status["log"].append(msg)

        try:
            import torch
            import torch.nn as nn
            import torch.optim as optim
            from torchvision import datasets
            from torch.utils.data import DataLoader, random_split

            full_ds = datasets.ImageFolder(root=str(DATASET_DIR), transform=data_transforms)
            total   = len(full_ds)
            if total < 10:
                log(f"❌ 样本太少（{total} 张），请至少准备 10+ 正负样本")
                _train_status["running"] = False
                return

            log(f"✅ 数据集加载成功：{total} 张，类别 {full_ds.class_to_idx}")

            train_size = int(0.8 * total)
            val_size   = total - train_size
            train_ds, val_ds = random_split(full_ds, [train_size, val_size])

            train_loader = DataLoader(train_ds, batch_size=8, shuffle=True,  num_workers=0)
            val_loader   = DataLoader(val_ds,   batch_size=4, shuffle=False, num_workers=0)

            device    = torch.device("cuda" if torch.cuda.is_available() else "cpu")
            log(f"🚀 训练设备: {device}")
            model     = WatermarkNet().to(device)
            criterion = nn.CrossEntropyLoss()
            optimizer = optim.Adam(model.parameters(), lr=0.001)
            scheduler = optim.lr_scheduler.StepLR(optimizer, step_size=8, gamma=0.5)

            best_acc = 0.0
            for epoch in range(1, epochs + 1):
                _train_status["epoch"] = epoch
                model.train()
                running_loss = 0.0
                correct = total_cnt = 0
                for inputs, labels in train_loader:
                    inputs, labels = inputs.to(device), labels.to(device)
                    optimizer.zero_grad()
                    loss = criterion(model(inputs), labels)
                    loss.backward()
                    optimizer.step()
                    running_loss += loss.item()
                    preds    = torch.argmax(model(inputs), dim=1)
                    correct += (preds == labels).sum().item()
                    total_cnt += labels.size(0)
                scheduler.step()

                # validation
                model.eval()
                val_correct = val_total = 0
                with torch.no_grad():
                    for inputs, labels in val_loader:
                        inputs, labels = inputs.to(device), labels.to(device)
                        preds        = torch.argmax(model(inputs), dim=1)
                        val_correct += (preds == labels).sum().item()
                        val_total   += labels.size(0)
                val_acc = val_correct / val_total if val_total else 0.0
                _train_status["val_acc"] = round(val_acc, 4)
                log(f"  Epoch {epoch}/{epochs} — loss {running_loss:.3f} — val_acc {val_acc:.1%}")

                if val_acc >= best_acc:
                    best_acc = val_acc
                    torch.save(model.state_dict(), MODEL_PATH)

            log(f"✅ 训练完成，最佳验证准确率 {best_acc:.1%}，模型已保存")
            reload_model()

        except Exception as e:
            _train_status["log"].append(f"❌ 训练出错: {e}")
            import traceback
            _train_status["log"].append(traceback.format_exc())
        finally:
            _train_status["running"] = False

    threading.Thread(target=_train, daemon=True).start()
