"""
AI水印检测 CNN 核心模块
二分类：clean=0 / watermark=1
输入：3通道 RGB，224×224
"""
from __future__ import annotations

import os

import cv2
import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F
import torchvision.transforms as transforms
from PIL import Image

# ─── 模型文件路径（与 main.py 同目录）
_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
MODEL_PATH = os.path.join(_BASE_DIR, "watermark_model_cnn.pth")

# ─────────────────────────────────────────────────────────────────────────────
# 1. CNN 定义
# Input: (3, 224, 224) RGB
# conv1(3→16)+pool → (16,112,112)
# conv2(16→32)+pool → (32, 56, 56)
# conv3(32→64)+pool → (64, 28, 28)
# flatten: 64*28*28 = 50176 → fc1(256) → fc2(2)
# ─────────────────────────────────────────────────────────────────────────────
class WatermarkNet(nn.Module):
    def __init__(self):
        super().__init__()
        self.conv1 = nn.Conv2d(3, 16, kernel_size=3, padding=1)
        self.conv2 = nn.Conv2d(16, 32, kernel_size=3, padding=1)
        self.conv3 = nn.Conv2d(32, 64, kernel_size=3, padding=1)
        self.pool  = nn.MaxPool2d(2, 2)
        self.fc1   = nn.Linear(64 * 28 * 28, 256)
        self.fc2   = nn.Linear(256, 2)

    def forward(self, x):
        x = self.pool(F.relu(self.conv1(x)))   # 112×112
        x = self.pool(F.relu(self.conv2(x)))   # 56×56
        x = self.pool(F.relu(self.conv3(x)))   # 28×28
        x = x.view(x.size(0), -1)
        x = F.relu(self.fc1(x))
        return self.fc2(x)


# ─────────────────────────────────────────────────────────────────────────────
# 2. 预处理流水线
# ─────────────────────────────────────────────────────────────────────────────
# 推理时用（不含数据增强）
base_transforms = transforms.Compose([
    transforms.Resize((224, 224)),
    transforms.ToTensor(),
    transforms.Normalize(mean=[0.5, 0.5, 0.5], std=[0.5, 0.5, 0.5]),
])

# 训练时用（加入随机翻转/颜色抖动增强鲁棒性）
train_transforms = transforms.Compose([
    transforms.Resize((224, 224)),
    transforms.RandomHorizontalFlip(),
    transforms.ColorJitter(brightness=0.3, contrast=0.3, saturation=0.2),
    transforms.ToTensor(),
    transforms.Normalize(mean=[0.5, 0.5, 0.5], std=[0.5, 0.5, 0.5]),
])

data_transforms = train_transforms  # ImageFolder 用


# ─────────────────────────────────────────────────────────────────────────────
# 3. 模型加载
# ─────────────────────────────────────────────────────────────────────────────
def load_model(model_path: str = MODEL_PATH):
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    if not os.path.exists(model_path):
        print(f"[WatermarkAI] 模型文件不存在: {model_path}，将在训练后加载")
        return None
    try:
        model = WatermarkNet().to(device)
        model.load_state_dict(torch.load(model_path, map_location=device))
        model.eval()
        print(f"[WatermarkAI] 模型已加载 ({device})")
        return model
    except Exception as e:
        print(f"[WatermarkAI] 加载模型失败: {e}")
        return None


# ─────────────────────────────────────────────────────────────────────────────
# 4. 推理函数
# ─────────────────────────────────────────────────────────────────────────────
def _cv2_to_pil_rgb(cv2_img: np.ndarray) -> Image.Image:
    """BGR ndarray → PIL RGB"""
    return Image.fromarray(cv2.cvtColor(cv2_img, cv2.COLOR_BGR2RGB))


def predict_batch(model, cv2_images: list[np.ndarray], batch_size: int = 32) -> list[tuple[int, float]]:
    """
    批量推理。
    Returns list of (label, confidence): label 0=clean, 1=watermark
    """
    if model is None:
        return [(0, 0.0)] * len(cv2_images)

    device = next(model.parameters()).device
    results = []

    for start in range(0, len(cv2_images), batch_size):
        batch_imgs = cv2_images[start: start + batch_size]
        tensors = []
        for img in batch_imgs:
            pil = _cv2_to_pil_rgb(img)
            tensors.append(base_transforms(pil))
        batch_tensor = torch.stack(tensors).to(device)

        with torch.no_grad():
            logits = model(batch_tensor)
            probs  = F.softmax(logits, dim=1)
            labels = torch.argmax(probs, dim=1).cpu().tolist()
            confs  = probs[:, 1].cpu().tolist()  # P(watermark)

        for lbl, conf in zip(labels, confs):
            results.append((lbl, conf))

    return results


def predict_image(model, cv2_image: np.ndarray) -> tuple[int, float]:
    res = predict_batch(model, [cv2_image], batch_size=1)
    return res[0]
