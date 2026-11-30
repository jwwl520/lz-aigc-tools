"""
模型预下载脚本 — download_models.py
提前把所有模型下载到 D:/AI模型缓存/，避免首次使用时等待

运行:
    python download_models.py

下载内容:
    - faster-whisper large-v3 (int8)  约 1.6 GB
    - NLLB-200 distilled 1.3B         约 2.5 GB
    - Qwen2.5-3B-Instruct             约 7-8 GB（4bit 运行仍需原始权重）
"""

import os
import sys

# ─── 缓存目录（改这里就够了）────────────────────────────────────────────────
MODEL_CACHE_DIR = r"D:\AI模型缓存"

os.environ["HF_HOME"]               = MODEL_CACHE_DIR
os.environ["HF_HUB_CACHE"]          = MODEL_CACHE_DIR
os.environ["HUGGINGFACE_HUB_CACHE"] = MODEL_CACHE_DIR
os.environ["HF_HUB_DISABLE_SYMLINKS_WARNING"] = "1"

from pathlib import Path
Path(MODEL_CACHE_DIR).mkdir(parents=True, exist_ok=True)

# ─── 下载进度显示 ─────────────────────────────────────────────────────────────

def print_step(msg: str):
    print(f"\n{'='*55}\n  {msg}\n{'='*55}")

# ─── 1. faster-whisper large-v3 ──────────────────────────────────────────────

def download_whisper():
    print_step("1/2  下载 faster-whisper large-v3 (int8)  ~1.6 GB")
    try:
        from faster_whisper import WhisperModel
        print("  正在下载/检查模型文件...")
        model = WhisperModel(
            "large-v3",
            device="cpu",               # 下载时用 cpu，不占显存
            compute_type="int8",
            download_root=MODEL_CACHE_DIR,
        )
        del model
        print("  ✓ faster-whisper large-v3 下载完成")
    except Exception as e:
        print(f"  ✗ 下载失败: {e}")
        sys.exit(1)

# ─── 2. NLLB-200 distilled 1.3B ──────────────────────────────────────────────

def download_nllb():
    print_step("2/2  下载 NLLB-200 distilled 1.3B  ~2.5 GB")
    try:
        from transformers import AutoModelForSeq2SeqLM, AutoTokenizer
        MODEL_ID = "facebook/nllb-200-distilled-1.3B"
        print(f"  正在下载 tokenizer...")
        AutoTokenizer.from_pretrained(MODEL_ID, cache_dir=MODEL_CACHE_DIR)
        print(f"  正在下载模型权重（较大，请耐心等待）...")
        AutoModelForSeq2SeqLM.from_pretrained(MODEL_ID, cache_dir=MODEL_CACHE_DIR)
        print("  ✓ NLLB-200 1.3B 下载完成")
    except Exception as e:
        print(f"  ✗ 下载失败: {e}")
        sys.exit(1)


# ─── 3. Qwen2.5-3B-Instruct ─────────────────────────────────────────────────

def download_qwen():
    print_step("3/3  下载 Qwen2.5-3B-Instruct  ~7-8 GB")
    try:
        from transformers import AutoModelForCausalLM, AutoTokenizer
        MODEL_ID = "Qwen/Qwen2.5-3B-Instruct"
        print("  正在下载 tokenizer...")
        AutoTokenizer.from_pretrained(MODEL_ID, cache_dir=MODEL_CACHE_DIR)
        print("  正在下载模型权重（较大，请耐心等待）...")
        AutoModelForCausalLM.from_pretrained(
            MODEL_ID,
            cache_dir=MODEL_CACHE_DIR,
            torch_dtype="auto",
        )
        print("  ✓ Qwen2.5-3B-Instruct 下载完成")
    except Exception as e:
        print(f"  ✗ 下载失败: {e}")
        sys.exit(1)

# ─── 主流程 ───────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="预下载字幕生成所需模型")
    parser.add_argument("--skip-whisper", action="store_true", help="跳过 Whisper 下载")
    parser.add_argument("--skip-nllb",    action="store_true", help="跳过 NLLB 下载")
    parser.add_argument("--with-qwen",    action="store_true", help="额外下载 Qwen2.5-3B-Instruct")
    args = parser.parse_args()

    print(f"\n模型缓存目录: {MODEL_CACHE_DIR}")

    if not args.skip_whisper:
        download_whisper()
    else:
        print("  （已跳过 Whisper）")

    if not args.skip_nllb:
        download_nllb()
    else:
        print("  （已跳过 NLLB）")

    if args.with_qwen:
        download_qwen()
    else:
        print("  （默认不下载 Qwen，如需第二个模型请加 --with-qwen）")

    print(f"\n{'='*55}")
    print("  全部下载完成！现在可以运行:")
    print("    python subtitle_service.py")
    print(f"{'='*55}\n")
