"""
快速测试脚本 — test_subtitle.py
运行前确保 subtitle_service.py 已启动：python subtitle_service.py

用法：
    python test_subtitle.py <视频路径> [nllb|qwen]

示例：
    python test_subtitle.py "E:\\1.审片\\AI视频\\test.mp4"
    python test_subtitle.py "E:\\1.审片\\AI视频\\test.mp4" qwen
"""

import sys
import time
import requests

BASE = "http://127.0.0.1:8766"

def main():
    if len(sys.argv) < 2:
        print("用法: python test_subtitle.py <视频路径> [nllb|qwen]")
        sys.exit(1)

    file_path     = sys.argv[1]
    trans_model   = sys.argv[2] if len(sys.argv) > 2 else "nllb"

    # 1. 查询服务状态
    try:
        info = requests.get(f"{BASE}/").json()
        print(f"✓ 服务已连接: {info['service']} | 设备: {info['device']} | 模型: {info['whisper_model']}")
    except Exception as e:
        print(f"✗ 无法连接服务，请先启动 subtitle_service.py\n  错误: {e}")
        sys.exit(1)

    # 2. 提交任务
    print(f"\n提交任务: {file_path}（翻译模型: {trans_model}）")
    r = requests.post(f"{BASE}/transcribe", json={
        "file_path": file_path,
        "translate_model": trans_model,
    })
    if r.status_code != 200:
        print(f"✗ 提交失败: {r.text}")
        sys.exit(1)

    job_id = r.json()["job_id"]
    print(f"✓ 任务已提交: job_id = {job_id}\n")

    # 3. 轮询进度
    start = time.time()
    while True:
        s = requests.get(f"{BASE}/status/{job_id}").json()
        elapsed = time.time() - start
        bar_len = int(s["progress"] / 5)
        bar = "█" * bar_len + "░" * (20 - bar_len)
        print(f"\r[{bar}] {s['progress']:3d}%  {s['step']:<30} ({elapsed:.0f}s)", end="", flush=True)

        if s["status"] == "done":
            print(f"\n\n✓ 完成！耗时 {elapsed:.0f}s，共 {s['segment_count']} 句")
            print(f"  SRT: {s['srt_path']}")
            print(f"  VTT: {s['vtt_path']}")

            # 打印前 5 句预览
            result = requests.get(f"{BASE}/result/{job_id}").json()
            if result.get("srt_content"):
                lines = result["srt_content"].strip().split("\n\n")[:5]
                print("\n── 字幕预览（前5句）──────────────────")
                for block in lines:
                    print(block)
                print("──────────────────────────────────────")
            break

        elif s["status"] == "failed":
            print(f"\n\n✗ 任务失败: {s['error']}")
            sys.exit(1)

        time.sleep(3)

if __name__ == "__main__":
    main()
