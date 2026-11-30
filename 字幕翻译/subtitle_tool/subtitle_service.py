"""
字幕预生成微服务 — subtitle_service.py
端口: 8766
功能: 视频自动转录 + 翻译 → 生成 .srt（PotPlayer 自动加载）+ .vtt（网页播放器）

依赖安装:
    pip install fastapi uvicorn faster-whisper transformers sentencepiece
    pip install torch torchvision torchaudio --index-url https://download.pytorch.org/whl/cu121
    pip install bitsandbytes  # Qwen 4bit 量化用，可选

运行:
    python subtitle_service.py

API:
    POST /transcribe          提交单个视频
    POST /batch               批量提交
    GET  /status/{job_id}     查询进度
    GET  /result/{job_id}     获取结果路径
    GET  /queue               查看队列状态
"""

import asyncio
import gc
import logging
import os
import time
import uuid
from pathlib import Path
from typing import Optional

# ─── 模型缓存目录（改到 D 盘，避免占用 C 盘）────────────────────────────────
MODEL_CACHE_DIR = r"D:\AI模型缓存"
os.environ["HF_HOME"]               = MODEL_CACHE_DIR
os.environ["HF_HUB_CACHE"]          = MODEL_CACHE_DIR
os.environ["HUGGINGFACE_HUB_CACHE"] = MODEL_CACHE_DIR
os.environ["HF_HUB_DISABLE_SYMLINKS_WARNING"] = "1"   # 屏蔽 symlinks 警告
WHISPER_CACHE_DIR = MODEL_CACHE_DIR

# 屏蔽 uvicorn /status 轮询日志噪音
class _FilterStatusLogs(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return "GET /status/" not in record.getMessage()

logging.getLogger("uvicorn.access").addFilter(_FilterStatusLogs())

import torch
import uvicorn
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

# ─── 配置 ────────────────────────────────────────────────────────────────────

WHISPER_MODEL   = "large-v3"   # tiny / base / small / medium / large-v3
WHISPER_COMPUTE = "int8"       # int8（显存省）/ float16（精度略高）
WHISPER_DEVICE  = "cuda" if torch.cuda.is_available() else "cpu"

# 字幕 .vtt 存放目录（.srt 自动存到视频同目录），存到上级项目目录
SUBTITLE_DIR = Path(__file__).parent.parent / "subtitles"
SUBTITLE_DIR.mkdir(exist_ok=True)

# ─── 模型缓存（常驻显存，避免每次任务重新加载）──────────────────────────────────
import threading
_MODEL_LOCK = threading.Lock()
_CACHE: dict = {}   # keys: "whisper", "nllb_*", "qwen_*"

# ─── FastAPI ──────────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    asyncio.create_task(worker())
    yield

app = FastAPI(title="字幕生成服务", version="1.0.0", lifespan=lifespan)

# ─── 任务状态 ─────────────────────────────────────────────────────────────────

jobs: dict[str, dict] = {}  # job_id → job info
job_queue: asyncio.Queue = asyncio.Queue()


# ─── 请求模型 ─────────────────────────────────────────────────────────────────

class TranscribeRequest(BaseModel):
    file_path: str
    translate_model: str = "nllb"   # "nllb" | "qwen"
    source_lang: str = "en"         # Whisper 语言提示，"en" 更快更准

class BatchRequest(BaseModel):
    file_paths: list[str]
    translate_model: str = "nllb"
    source_lang: str = "en"


# ─── 时间格式化 ───────────────────────────────────────────────────────────────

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


# ─── 步骤 1：Whisper 转录 ─────────────────────────────────────────────────────

def _get_whisper():
    """获取（或加载）缓存的 Whisper 模型"""
    if "whisper" not in _CACHE:
        from faster_whisper import WhisperModel
        print(f"[Whisper] 首次加载 {WHISPER_MODEL}（{WHISPER_DEVICE}/{WHISPER_COMPUTE}）")
        _CACHE["whisper"] = WhisperModel(
            WHISPER_MODEL,
            device=WHISPER_DEVICE,
            compute_type=WHISPER_COMPUTE,
            download_root=WHISPER_CACHE_DIR,
        )
        print("[Whisper] 模型已缓存，后续任务无需重新加载")
    else:
        print("[Whisper] 使用缓存模型")
    return _CACHE["whisper"]


def run_transcribe(file_path: str, source_lang: str, job_id: str | None = None) -> list[dict]:
    """转录（模型常驻显存）"""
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
        if job_id and job_id in jobs:
            elapsed_ratio = min(seg.end / max(info.duration, 1), 1.0)
            jobs[job_id]["progress"] = 5 + int(elapsed_ratio * 45)
            jobs[job_id]["step"] = f"Whisper 转录中... {int(elapsed_ratio*100)}%（{len(segments)} 句）"

    print(f"[Whisper] 完成，{len(segments)} 句，检测语言: {info.language}")
    return segments


# ─── 步骤 2A：NLLB-200 翻译 ───────────────────────────────────────────────────

def _get_nllb():
    """获取（或加载）缓存的 NLLB 模型 + tokenizer + tgt_id"""
    if "nllb_model" not in _CACHE:
        import transformers
        from transformers import AutoModelForSeq2SeqLM, AutoTokenizer
        MODEL_ID = "facebook/nllb-200-distilled-1.3B"
        device = torch.device("cuda" if WHISPER_DEVICE == "cuda" else "cpu")
        print(f"[NLLB] 首次加载 {MODEL_ID}，transformers {transformers.__version__}")
        tokenizer = AutoTokenizer.from_pretrained(MODEL_ID, cache_dir=MODEL_CACHE_DIR)
        model = AutoModelForSeq2SeqLM.from_pretrained(
            MODEL_ID,
            torch_dtype=torch.float16 if WHISPER_DEVICE == "cuda" else torch.float32,
        ).to(device)
        model.eval()
        tokenizer.src_lang = "eng_Latn"
        # 查找中文 token id
        tgt_lang_id = None
        for candidate in ("zho_Hans", "zho_Hant", "zh_Hans", "zh"):
            tid = tokenizer.convert_tokens_to_ids(candidate)
            if tid != tokenizer.unk_token_id:
                print(f"[NLLB] 目标语言 token: {candidate!r} id={tid}")
                tgt_lang_id = tid
                break
        if tgt_lang_id is None:
            zh_tokens = [(t, tokenizer.convert_tokens_to_ids(t))
                         for t in tokenizer.additional_special_tokens
                         if "zh" in t.lower() or "zho" in t.lower() or "hans" in t.lower()]
            if zh_tokens:
                tgt_lang_id = zh_tokens[0][1]
                print(f"[NLLB] 回退目标语言 token: {zh_tokens[0]}")
            else:
                raise ValueError("[NLLB] 无法找到中文目标语言 token")
        _CACHE["nllb_model"]  = model
        _CACHE["nllb_tok"]    = tokenizer
        _CACHE["nllb_tgt_id"] = tgt_lang_id
        _CACHE["nllb_device"] = device
        print("[NLLB] 模型已缓存，后续任务无需重新加载")
    else:
        print("[NLLB] 使用缓存模型")
    return _CACHE["nllb_model"], _CACHE["nllb_tok"], _CACHE["nllb_tgt_id"], _CACHE["nllb_device"]


def run_translate_nllb(texts: list[str]) -> list[str]:
    """NLLB-200-1.3B 批量翻译英→中（模型常驻显存，greedy 解码，batch=32）"""
    with _MODEL_LOCK:
        model, tokenizer, tgt_lang_id, device = _get_nllb()

    BATCH = 32
    results = []
    print(f"[NLLB] 开始翻译 {len(texts)} 条文本，batch={BATCH}，greedy decoding")
    for i in range(0, len(texts), BATCH):
        batch = texts[i : i + BATCH]
        try:
            inputs = tokenizer(
                batch, return_tensors="pt", padding=True,
                truncation=True, max_length=256
            ).to(device)
            with torch.no_grad():
                output = model.generate(
                    **inputs,
                    forced_bos_token_id=tgt_lang_id,
                    max_new_tokens=128,
                    num_beams=1,        # greedy，比默认 beam=4 快 3-4 倍
                    do_sample=False,
                )
            translated = tokenizer.batch_decode(output, skip_special_tokens=True)
            results.extend(translated)
            print(f"[NLLB] 翻译进度 {min(i+BATCH, len(texts))}/{len(texts)}")
        except Exception as e:
            import traceback
            print(f"[NLLB] batch {i//BATCH+1} 出错: {e}")
            traceback.print_exc()
            raise
    return results


# ─── 步骤 2B：Qwen2.5 翻译 ───────────────────────────────────────────────────

def _get_qwen():
    """获取（或加载）缓存的 Qwen 模型 + tokenizer。"""
    if WHISPER_DEVICE != "cuda":
        raise RuntimeError("Qwen2.5 目前仅支持 CUDA 环境，请改用 NLLB-200")

    if "qwen_model" not in _CACHE:
        try:
            from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig
        except Exception as exc:
            raise RuntimeError(
                "Qwen2.5 依赖未安装完整，请先安装 transformers 和 bitsandbytes"
            ) from exc

        MODEL_ID = "Qwen/Qwen2.5-3B-Instruct"
        print(f"[Qwen] 首次加载 {MODEL_ID}（4bit 量化）")

        bnb_config = BitsAndBytesConfig(
            load_in_4bit=True,
            bnb_4bit_compute_dtype=torch.float16,
            bnb_4bit_use_double_quant=True,
            bnb_4bit_quant_type="nf4",
        )
        tokenizer = AutoTokenizer.from_pretrained(MODEL_ID)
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
        _CACHE["qwen_tok"] = tokenizer
        print("[Qwen] 模型已缓存，后续任务无需重新加载")
    else:
        print("[Qwen] 使用缓存模型")

    return _CACHE["qwen_model"], _CACHE["qwen_tok"]

def run_translate_qwen(texts: list[str]) -> list[str]:
    """Qwen2.5 逐句翻译英→中（模型常驻显存）。"""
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
            {"role": "user", "content": text},
        ]
        prompt = tokenizer.apply_chat_template(
            messages, tokenize=False, add_generation_prompt=True
        )
        try:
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
        except Exception as exc:
            raise RuntimeError(f"Qwen 第 {idx + 1} 句翻译失败: {exc}") from exc
        response = tokenizer.decode(
            out[0][inputs.input_ids.shape[1]:], skip_special_tokens=True
        ).strip()
        if not response:
            response = text
        results.append(response)
        if (idx + 1) % 20 == 0:
            print(f"[Qwen] 翻译进度 {idx + 1}/{len(texts)}")

    return results


# ─── 核心处理逻辑 ─────────────────────────────────────────────────────────────

def _set(job_id: str, **kwargs):
    jobs[job_id].update(kwargs)

async def process_job(job_id: str):
    job = jobs[job_id]
    file_path    = job["file_path"]
    trans_model  = job["translate_model"]
    source_lang  = job["source_lang"]

    try:
        _set(job_id, progress=5, step="Whisper 转录中... 0%")
        loop = asyncio.get_event_loop()

        # 步骤 1：转录（在线程池中运行，不阻塞事件循环）
        segments = await loop.run_in_executor(
            None, run_transcribe, file_path, source_lang, job_id
        )
        _set(job_id, progress=55, step=f"翻译中（{trans_model}）...")

        # 步骤 2：翻译
        texts_en = [s["text_en"] for s in segments]
        if trans_model == "qwen":
            texts_zh = await loop.run_in_executor(None, run_translate_qwen, texts_en)
        else:
            texts_zh = await loop.run_in_executor(None, run_translate_nllb, texts_en)

        for i, zh in enumerate(texts_zh):
            segments[i]["text_zh"] = zh

        _set(job_id, progress=92, step="写入字幕文件...")

        # 步骤 3：写文件
        video_path = Path(file_path)
        srt_path = video_path.with_suffix(".srt")
        vtt_path = SUBTITLE_DIR / (video_path.stem + ".vtt")

        srt_path.write_text(to_srt(segments), encoding="utf-8")
        vtt_path.write_text(to_vtt(segments), encoding="utf-8")

        _set(
            job_id,
            status="done",
            progress=100,
            step="完成",
            srt_path=str(srt_path),
            vtt_path=str(vtt_path),
            segment_count=len(segments),
            finished_at=time.time(),
        )
        elapsed = time.time() - job["created_at"]
        print(f"[{job_id}] ✓ 完成（{elapsed:.0f}s）: {srt_path}")

    except Exception as e:
        _set(job_id, status="failed", step="失败", error=str(e))
        print(f"[{job_id}] ✗ 失败: {e}")
        # 确保显存释放
        if WHISPER_DEVICE == "cuda":            torch.cuda.empty_cache()
        gc.collect()


# ─── 后台 Worker（同时只跑一个任务）────────────────────────────────────────────

async def worker():
    print(f"[Worker] 启动，设备: {WHISPER_DEVICE}")
    while True:
        job_id = await job_queue.get()
        print(f"[Worker] 开始处理: {job_id} → {jobs[job_id]['file_path']}")
        await process_job(job_id)
        job_queue.task_done()




# ─── API 端点 ─────────────────────────────────────────────────────────────────

@app.get("/")
async def root():
    return {
        "service": "字幕生成服务",
        "version": "1.0.0",
        "port": 8766,
        "device": WHISPER_DEVICE,
        "whisper_model": WHISPER_MODEL,
    }


@app.post("/transcribe")
async def transcribe(req: TranscribeRequest):
    if not os.path.exists(req.file_path):
        raise HTTPException(status_code=404, detail=f"文件不存在: {req.file_path}")

    job_id = uuid.uuid4().hex[:8]
    jobs[job_id] = {
        "job_id":          job_id,
        "file_path":       req.file_path,
        "translate_model": req.translate_model,
        "source_lang":     req.source_lang,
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
    await job_queue.put(job_id)
    return {"job_id": job_id, "queue_position": job_queue.qsize()}


@app.post("/batch")
async def batch(req: BatchRequest):
    submitted = []
    skipped   = []
    for fp in req.file_paths:
        if not os.path.exists(fp):
            skipped.append({"file_path": fp, "reason": "文件不存在"})
            continue
        job_id = uuid.uuid4().hex[:8]
        jobs[job_id] = {
            "job_id":          job_id,
            "file_path":       fp,
            "translate_model": req.translate_model,
            "source_lang":     req.source_lang,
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
        await job_queue.put(job_id)
        submitted.append({"file_path": fp, "job_id": job_id})

    return {
        "submitted": len(submitted),
        "skipped":   len(skipped),
        "jobs":      submitted,
        "errors":    skipped,
    }


@app.get("/status/{job_id}")
async def status(job_id: str):
    if job_id not in jobs:
        raise HTTPException(status_code=404, detail="任务不存在")
    j = jobs[job_id]
    return {
        "job_id":        job_id,
        "status":        j["status"],
        "progress":      j["progress"],
        "step":          j["step"],
        "error":         j["error"],
        "srt_path":      j["srt_path"],
        "vtt_path":      j["vtt_path"],
        "segment_count": j["segment_count"],
        "elapsed":       round(time.time() - j["created_at"], 1),
    }


@app.get("/result/{job_id}")
async def result(job_id: str):
    if job_id not in jobs:
        raise HTTPException(status_code=404, detail="任务不存在")
    j = jobs[job_id]
    if j["status"] != "done":
        raise HTTPException(status_code=400, detail=f"任务未完成，当前状态: {j['status']}")
    srt_content = None
    if j["srt_path"] and Path(j["srt_path"]).exists():
        srt_content = Path(j["srt_path"]).read_text(encoding="utf-8")
    return {
        "srt_path":      j["srt_path"],
        "vtt_path":      j["vtt_path"],
        "segment_count": j["segment_count"],
        "elapsed":       round(j["finished_at"] - j["created_at"], 1),
        "srt_content":   srt_content,
    }


@app.delete("/job/{job_id}")
async def delete_job(job_id: str):
    """从记录中删除已完成/失败的任务"""
    if job_id not in jobs:
        raise HTTPException(status_code=404, detail="任务不存在")
    if jobs[job_id]["status"] in ("pending", "running"):
        raise HTTPException(status_code=400, detail="任务进行中，无法删除")
    del jobs[job_id]
    return {"deleted": job_id}


@app.get("/queue")
async def queue_status():
    counts = {"pending": 0, "running": 0, "done": 0, "failed": 0}
    for j in jobs.values():
        counts[j["status"]] = counts.get(j["status"], 0) + 1
    return {
        "queue_size": job_queue.qsize(),
        **counts,
        "jobs": list(jobs.values()),
    }


# ─── 启动 ─────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    print("=" * 50)
    print(f"  字幕生成服务  http://0.0.0.0:8766")
    print(f"  设备: {WHISPER_DEVICE}  模型: {WHISPER_MODEL}/{WHISPER_COMPUTE}")
    print(f"  字幕输出目录: {SUBTITLE_DIR}")
    print("=" * 50)
    uvicorn.run(app, host="0.0.0.0", port=8766)
