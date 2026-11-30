"""
字幕预生成工作器 — subtitle_worker.py
直接作为模块在 main.py 进程内运行，无需独立端口，用完自动释放显存。

使用方式（在 main.py 的 lifespan 中）:
    import subtitle_worker
    asyncio.create_task(subtitle_worker.worker())
"""
from __future__ import annotations

import asyncio
import gc
import os
import subprocess
import threading
import time
import uuid
from pathlib import Path

# ─── 模型缓存目录（改到 D 盘，避免占用 C 盘）
MODEL_CACHE_DIR = r"D:\AI模型缓存"
os.environ["HF_HOME"]               = MODEL_CACHE_DIR
os.environ["HF_HUB_CACHE"]          = MODEL_CACHE_DIR
os.environ["HUGGINGFACE_HUB_CACHE"] = MODEL_CACHE_DIR
os.environ["HF_HUB_DISABLE_SYMLINKS_WARNING"] = "1"
WHISPER_CACHE_DIR = MODEL_CACHE_DIR

try:
    import torch
    WHISPER_DEVICE = "cuda" if torch.cuda.is_available() else "cpu"
except ImportError:
    torch = None  # type: ignore
    WHISPER_DEVICE = "cpu"

# ─── 启动时网络检查：能联网则允许检查模型更新，否则设全局离线标志
def _check_hf_network(timeout: int = 5) -> bool:
    import socket
    try:
        socket.setdefaulttimeout(timeout)
        socket.socket(socket.AF_INET, socket.SOCK_STREAM).connect(("huggingface.co", 443))
        return True
    except Exception:
        return False
    finally:
        socket.setdefaulttimeout(None)

if _check_hf_network():
    print("[模型] HuggingFace 可达，本次启动将检查模型更新")
else:
    os.environ["HF_HUB_OFFLINE"] = "1"
    print("[模型] HuggingFace 不可达，本次使用本地缓存（HF_HUB_OFFLINE=1）")

WHISPER_MODEL   = "large-v3"
WHISPER_COMPUTE = "int8"

# .srt 存到视频同目录，.vtt 统一放在这里（供网页播放）
SUBTITLE_DIR = Path(__file__).parent / "subtitles"
SUBTITLE_DIR.mkdir(exist_ok=True)

# ─── 模型缓存（常驻显存，避免每次任务重新加载）
_MODEL_LOCK = threading.Lock()
_CACHE: dict = {}

# ─── 作业存储 & 队列（main.py 直接读取 sub_jobs）
sub_jobs: dict[str, dict] = {}
_sub_queue: asyncio.Queue | None = None


# ─────────────────────────────────────────────────────────────────────────────
# 公开接口
# ─────────────────────────────────────────────────────────────────────────────

def get_queue() -> asyncio.Queue:
    """懒初始化并返回作业队列（首次调用须在事件循环内）。"""
    global _sub_queue
    if _sub_queue is None:
        _sub_queue = asyncio.Queue()
    return _sub_queue


def submit_jobs(
    file_paths: list[str],
    translate_model: str = "qwen",
    source_lang: str = "en",
    enhance_audio: bool = True,
) -> list[str]:
    """
    批量提交字幕任务，返回 job_id 列表。
    可在协程外调用（使用 put_nowait）。
    """
    job_ids = []
    q = get_queue()
    for fp in file_paths:
        job_id = uuid.uuid4().hex[:8]
        sub_jobs[job_id] = {
            "job_id":          job_id,
            "file_path":       fp,
            "translate_model": translate_model,
            "source_lang":     source_lang,
            "enhance_audio":   enhance_audio,
            "status":          "pending",
            "progress":        0,
            "step":            "等待中...",
            "error":           None,
            "srt_path":        None,
            "vtt_path":        None,
            "segment_count":   None,
            "created_at":      time.time(),
            "finished_at":     None,
        }
        q.put_nowait(job_id)
        job_ids.append(job_id)
    return job_ids


# ─────────────────────────────────────────────────────────────────────────────
# 时间格式化
# ─────────────────────────────────────────────────────────────────────────────

def _fmt_srt(sec: float) -> str:
    ms = int((sec % 1) * 1000)
    s  = int(sec) % 60
    m  = int(sec // 60) % 60
    h  = int(sec // 3600)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

def _fmt_vtt(sec: float) -> str:
    return _fmt_srt(sec).replace(",", ".")

def to_srt(segments: list[dict]) -> str:
    parts = []
    for i, s in enumerate(segments, 1):
        parts.append(f"{i}\n{_fmt_srt(s['start'])} --> {_fmt_srt(s['end'])}\n{s['text_zh']}\n")
    return "\n".join(parts)

def to_vtt(segments: list[dict]) -> str:
    parts = ["WEBVTT", ""]
    for s in segments:
        parts.append(f"{_fmt_vtt(s['start'])} --> {_fmt_vtt(s['end'])}\n{s['text_zh']}\n")
    return "\n".join(parts)


# ─────────────────────────────────────────────────────────────────────────────
# 步骤 0（可选）：音频增强
# ─────────────────────────────────────────────────────────────────────────────

def _enhance_audio(video_path: str, job_id: str) -> str | None:
    """
    用 ffmpeg 内置滤钉对音频做增强处理，提升小声人声 / 压制 BGM。
    滤钉链：
      highpass=f=80        去除低频 BGM 隆鸣/谷底
      afftdn=nf=-20        FFT 频域降噪，压制背景噪声和 BGM 泄漏
      loudnorm=I=-14       EBU R128 响度归一化，让小声人声达到标准音量
    返回临时 WAV 路径；失败则返回 None（降级为直接用原始音频）。
    """
    import shutil, tempfile
    ffmpeg_cmd = shutil.which("ffmpeg")
    if not ffmpeg_cmd:
        print("[Enhance] 未找到 ffmpeg，跳过音频增强")
        return None

    tmp = tempfile.NamedTemporaryFile(
        suffix=".wav", delete=False, prefix=f"enh_{job_id}_"
    )
    tmp.close()
    tmp_path = tmp.name

    cmd = [
        ffmpeg_cmd, "-y",
        "-i", video_path,
        "-vn",                                             # 不要视频流
        "-af", "highpass=f=80,afftdn=nf=-20,loudnorm=I=-14:TP=-1.5:LRA=11",
        "-ar", "16000",                                   # Whisper 最佳采样率
        "-ac", "1",                                       # 单声道
        tmp_path,
    ]
    try:
        result = subprocess.run(
            cmd, capture_output=True, timeout=600, text=True, encoding="utf-8", errors="replace"
        )
        if result.returncode != 0:
            print(f"[Enhance] ffmpeg 失败: {result.stderr[-300:]}")
            Path(tmp_path).unlink(missing_ok=True)
            return None
        size_mb = Path(tmp_path).stat().st_size / 1024 / 1024
        print(f"[Enhance] 音频增强完成 ({size_mb:.1f} MB) → {tmp_path}")
        return tmp_path
    except Exception as exc:
        print(f"[Enhance] 异常: {exc}")
        Path(tmp_path).unlink(missing_ok=True)
        return None


# ─────────────────────────────────────────────────────────────────────────────
# 步骤 1：Whisper 转录
# ─────────────────────────────────────────────────────────────────────────────

def _get_whisper():
    if "whisper" not in _CACHE:
        from faster_whisper import WhisperModel
        print(f"[Whisper] 首次加载 {WHISPER_MODEL}（{WHISPER_DEVICE}/{WHISPER_COMPUTE}）")
        _CACHE["whisper"] = WhisperModel(
            WHISPER_MODEL,
            device=WHISPER_DEVICE,
            compute_type=WHISPER_COMPUTE,
            download_root=WHISPER_CACHE_DIR,
        )
        print("[Whisper] 模型已缓存")
    else:
        print("[Whisper] 使用缓存模型")
    return _CACHE["whisper"]


def run_transcribe(file_path: str, source_lang: str, job_id: str | None = None) -> list[dict]:
    with _MODEL_LOCK:
        model = _get_whisper()

    segments_iter, info = model.transcribe(
        file_path,
        language=source_lang,
        vad_filter=True,
        vad_parameters=dict(min_silence_duration_ms=500),
    )

    segments = []
    for seg in segments_iter:
        text = seg.text.strip()
        if text:
            segments.append({"start": seg.start, "end": seg.end, "text_en": text})
        if job_id and job_id in sub_jobs:
            elapsed_ratio = min(seg.end / max(info.duration, 1), 1.0)
            sub_jobs[job_id]["progress"] = 5 + int(elapsed_ratio * 45)
            sub_jobs[job_id]["step"] = f"Whisper 转录中... {int(elapsed_ratio*100)}%（{len(segments)} 句）"

    print(f"[Whisper] 完成，{len(segments)} 句，语言: {info.language}")
    return segments


# ─────────────────────────────────────────────────────────────────────────────
# 步骤 2A：NLLB-200 翻译
# ─────────────────────────────────────────────────────────────────────────────

def _get_nllb():
    if "nllb_model" not in _CACHE:
        import transformers
        from transformers import AutoModelForSeq2SeqLM, AutoTokenizer
        MODEL_ID = "facebook/nllb-200-distilled-1.3B"
        device = torch.device("cuda" if WHISPER_DEVICE == "cuda" else "cpu")
        print(f"[NLLB] 首次加载 {MODEL_ID}")
        tokenizer = AutoTokenizer.from_pretrained(MODEL_ID, cache_dir=MODEL_CACHE_DIR)
        model = AutoModelForSeq2SeqLM.from_pretrained(
            MODEL_ID,
            cache_dir=MODEL_CACHE_DIR,
            torch_dtype=torch.float16 if WHISPER_DEVICE == "cuda" else torch.float32,
        ).to(device)
        model.eval()
        tokenizer.src_lang = "eng_Latn"
        tgt_lang_id = None
        for candidate in ("zho_Hans", "zho_Hant", "zh_Hans", "zh"):
            tid = tokenizer.convert_tokens_to_ids(candidate)
            if tid != tokenizer.unk_token_id:
                tgt_lang_id = tid
                break
        if tgt_lang_id is None:
            zh_tokens = [(t, tokenizer.convert_tokens_to_ids(t))
                         for t in tokenizer.additional_special_tokens
                         if "zh" in t.lower() or "zho" in t.lower() or "hans" in t.lower()]
            if zh_tokens:
                tgt_lang_id = zh_tokens[0][1]
            else:
                raise ValueError("[NLLB] 无法找到中文目标语言 token")
        _CACHE["nllb_model"]  = model
        _CACHE["nllb_tok"]    = tokenizer
        _CACHE["nllb_tgt_id"] = tgt_lang_id
        _CACHE["nllb_device"] = device
        print("[NLLB] 模型已缓存")
    else:
        print("[NLLB] 使用缓存模型")
    return _CACHE["nllb_model"], _CACHE["nllb_tok"], _CACHE["nllb_tgt_id"], _CACHE["nllb_device"]


def run_translate_nllb(texts: list[str]) -> list[str]:
    with _MODEL_LOCK:
        model, tokenizer, tgt_lang_id, device = _get_nllb()

    BATCH = 32
    results = []
    for i in range(0, len(texts), BATCH):
        batch = texts[i: i + BATCH]
        inputs = tokenizer(
            batch, return_tensors="pt", padding=True,
            truncation=True, max_length=256
        ).to(device)
        with torch.no_grad():
            output = model.generate(
                **inputs,
                forced_bos_token_id=tgt_lang_id,
                max_new_tokens=128,
                num_beams=1,
                do_sample=False,
            )
        results.extend(tokenizer.batch_decode(output, skip_special_tokens=True))
        print(f"[NLLB] 翻译进度 {min(i+BATCH, len(texts))}/{len(texts)}")
    return results


# ─────────────────────────────────────────────────────────────────────────────
# 步骤 2B：Qwen2.5 翻译
# ─────────────────────────────────────────────────────────────────────────────

def _get_qwen():
    if WHISPER_DEVICE != "cuda":
        raise RuntimeError("Qwen2.5 仅支持 CUDA，请改用 NLLB-200")
    if "qwen_model" not in _CACHE:
        from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig
        MODEL_ID = "Qwen/Qwen2.5-3B-Instruct"
        print(f"[Qwen] 首次加载 {MODEL_ID}（4bit 量化）")
        bnb_config = BitsAndBytesConfig(
            load_in_4bit=True,
            bnb_4bit_compute_dtype=torch.float16,
            bnb_4bit_use_double_quant=True,
            bnb_4bit_quant_type="nf4",
        )
        tokenizer = AutoTokenizer.from_pretrained(MODEL_ID, cache_dir=MODEL_CACHE_DIR)
        if tokenizer.pad_token_id is None:
            tokenizer.pad_token = tokenizer.eos_token
        model = AutoModelForCausalLM.from_pretrained(
            MODEL_ID,
            cache_dir=MODEL_CACHE_DIR,
            quantization_config=bnb_config,
            device_map="auto",
            torch_dtype=torch.float16,
        )
        model.eval()
        _CACHE["qwen_model"] = model
        _CACHE["qwen_tok"]   = tokenizer
        print("[Qwen] 模型已缓存")
    else:
        print("[Qwen] 使用缓存模型")
    return _CACHE["qwen_model"], _CACHE["qwen_tok"]


def run_translate_qwen(texts: list[str]) -> list[str]:
    with _MODEL_LOCK:
        model, tokenizer = _get_qwen()

    SYSTEM = (
        "你是专业的短剧字幕翻译。将英文台词翻译成自然流畅的中文，"
        "保留语气和情感，只输出翻译结果，不要解释。"
    )
    results = []
    for idx, text in enumerate(texts):
        messages = [
            {"role": "system", "content": SYSTEM},
            {"role": "user",   "content": text},
        ]
        prompt = tokenizer.apply_chat_template(
            messages, tokenize=False, add_generation_prompt=True
        )
        inputs = tokenizer([prompt], return_tensors="pt").to(model.device)
        with torch.no_grad():
            out = model.generate(
                **inputs,
                max_new_tokens=128,
                do_sample=False,
                temperature=None,
                top_p=None,
                pad_token_id=tokenizer.pad_token_id,
                eos_token_id=tokenizer.eos_token_id,
            )
        response = tokenizer.decode(
            out[0][inputs.input_ids.shape[1]:], skip_special_tokens=True
        ).strip() or text
        results.append(response)
        if (idx + 1) % 20 == 0:
            print(f"[Qwen] 翻译进度 {idx + 1}/{len(texts)}")
    return results


# ─────────────────────────────────────────────────────────────────────────────
# 核心任务处理
# ─────────────────────────────────────────────────────────────────────────────

def _set(job_id: str, **kwargs):
    sub_jobs[job_id].update(kwargs)


async def process_job(job_id: str):
    job = sub_jobs[job_id]
    file_path   = job["file_path"]
    trans_model = job["translate_model"]
    source_lang = job["source_lang"]

    # 超时：转录最长 3 小时，翻译最长 2 小时
    TRANSCRIBE_TIMEOUT = 3 * 3600
    TRANSLATE_TIMEOUT  = 2 * 3600

    try:
        _set(job_id, status="running", progress=3, step="等待处理...")
        loop = asyncio.get_event_loop()

        # 步骤 0（可选）：音频增强
        enhanced_path: str | None = None
        if job.get("enhance_audio", True):
            _set(job_id, progress=3, step="🎵 音频增强中（降噪 / 响度归一化）...")
            enhanced_path = await loop.run_in_executor(
                None, _enhance_audio, file_path, job_id
            )
            if enhanced_path:
                _set(job_id, step="音频增强完成，开始转录...")
            else:
                _set(job_id, step="音频增强失败，使用原始音频转录...")

        transcribe_path = enhanced_path or file_path

        _set(job_id, progress=5, step="Whisper 转录中... 0%")

        # 步骤 1：转录
        segments = await asyncio.wait_for(
            loop.run_in_executor(None, run_transcribe, transcribe_path, source_lang, job_id),
            timeout=TRANSCRIBE_TIMEOUT,
        )
        _set(job_id, progress=55, step=f"翻译中（{trans_model}）...")

        # 步骤 2：翻译
        texts_en = [s["text_en"] for s in segments]
        if trans_model == "qwen":
            texts_zh = await asyncio.wait_for(
                loop.run_in_executor(None, run_translate_qwen, texts_en),
                timeout=TRANSLATE_TIMEOUT,
            )
        else:
            texts_zh = await asyncio.wait_for(
                loop.run_in_executor(None, run_translate_nllb, texts_en),
                timeout=TRANSLATE_TIMEOUT,
            )

        for i, zh in enumerate(texts_zh):
            segments[i]["text_zh"] = zh

        _set(job_id, progress=92, step="写入字幕文件...")

        # 步骤 3：写文件
        video_path = Path(file_path)
        srt_path = video_path.with_suffix(".srt")

        srt_path.write_text(to_srt(segments), encoding="utf-8")

        _set(
            job_id,
            status="done",
            progress=100,
            step="完成",
            srt_path=str(srt_path),
            vtt_path=None,
            segment_count=len(segments),
            finished_at=time.time(),
        )
        elapsed = time.time() - job["created_at"]
        print(f"[字幕] OK {job_id} 完成（{elapsed:.0f}s）: {srt_path}")
        # 清理增强临时文件
        if enhanced_path:
            Path(enhanced_path).unlink(missing_ok=True)

    except asyncio.TimeoutError:
        if enhanced_path:
            Path(enhanced_path).unlink(missing_ok=True)
        msg = f"超时（文件: {Path(file_path).name}）"
        _set(job_id, status="failed", step="失败", error=msg)
        print(f"[字幕] TIMEOUT {job_id} 超时: {Path(file_path).name}")
        if torch and WHISPER_DEVICE == "cuda":
            torch.cuda.empty_cache()
        gc.collect()
    except Exception as e:
        if enhanced_path:
            Path(enhanced_path).unlink(missing_ok=True)
        _set(job_id, status="failed", step="失败", error=str(e))
        print(f"[字幕] FAIL {job_id} 失败: {e}")
        if torch and WHISPER_DEVICE == "cuda":
            torch.cuda.empty_cache()
        gc.collect()


# ─────────────────────────────────────────────────────────────────────────────
# 后台 Worker（同时只处理一个任务，顺序队列）
# ─────────────────────────────────────────────────────────────────────────────

async def worker():
    """后台协程，由 main.py lifespan 用 asyncio.create_task() 启动。"""
    print(f"[字幕Worker] 启动，设备: {WHISPER_DEVICE}，字幕输出: {SUBTITLE_DIR}")
    q = get_queue()
    while True:
        job_id = await q.get()
        print(f"[字幕Worker] 开始: {job_id} → {sub_jobs[job_id]['file_path']}")
        await process_job(job_id)
        q.task_done()
