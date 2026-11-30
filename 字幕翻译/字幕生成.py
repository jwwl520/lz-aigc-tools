"""
字幕生成工具 — UI 启动器
tkinter 界面，无需额外安装依赖

功能:
  - 一键启动/停止字幕服务
  - 选择单个视频或整个文件夹批量提交
  - 实时进度显示
  - 日志输出
"""

import os
import re
import sys
import subprocess
import threading
import time
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
from pathlib import Path

# ─── 路径配置 ─────────────────────────────────────────────────────────────────
ROOT_DIR    = Path(__file__).parent
SERVICE_PY  = ROOT_DIR / "subtitle_tool" / "subtitle_service.py"
MODELS_PY   = ROOT_DIR / "subtitle_tool" / "download_models.py"
SERVICE_URL = "http://127.0.0.1:8766"
VIDEO_EXTS  = {".mp4", ".mkv", ".avi", ".mov", ".flv", ".wmv", ".m4v", ".webm"}

def _find_python() -> str:
    """找到能 import torch 的 Python，避免 VS Code 用错 Windows Store 存根"""
    candidates = [
        sys.executable,
        r"C:\Python313\python.exe",
        r"C:\Python312\python.exe",
        r"C:\Python311\python.exe",
        r"C:\Python310\python.exe",
    ]
    for py in candidates:
        if not Path(py).exists():
            continue
        try:
            result = subprocess.run(
                [py, "-c", "import torch"],
                capture_output=True, timeout=8
            )
            if result.returncode == 0:
                return py
        except Exception:
            continue
    # 找不到就回退 sys.executable，让错误在服务侧报出来
    return sys.executable

PYTHON_EXE = _find_python()

# ─── 颜色主题 ─────────────────────────────────────────────────────────────────
C_BG     = "#1e1e2e"
C_PANEL  = "#2a2a3e"
C_ACCENT = "#7c6af7"
C_GREEN  = "#50fa7b"
C_RED    = "#ff5555"
C_YELLOW = "#f1fa8c"
C_FG     = "#cdd6f4"
C_FG2    = "#6c7086"
C_BTN    = "#313244"
C_BTN_H  = "#45475a"


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("字幕生成工具")
        self.geometry("900x660")
        self.minsize(760, 540)
        self.configure(bg=C_BG)

        self._service_proc: subprocess.Popen | None = None
        self._poll_thread: threading.Thread | None = None
        self._running = True
        self._jobs: dict[str, dict] = {}   # job_id → row data

        self._build_ui()
        self._start_poll_loop()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ─── 构建界面 ─────────────────────────────────────────────────────────────

    def _build_ui(self):
        # 顶栏
        top = tk.Frame(self, bg=C_BG, pady=8)
        top.pack(fill="x", padx=16)

        tk.Label(top, text="字幕生成工具", bg=C_BG, fg=C_FG,
                 font=("微软雅黑", 16, "bold")).pack(side="left")

        # 服务状态区
        svc_frame = tk.Frame(top, bg=C_BG)
        svc_frame.pack(side="right")
        self._svc_dot = tk.Label(svc_frame, text="●", bg=C_BG, fg=C_RED, font=("", 14))
        self._svc_dot.pack(side="left", padx=(0, 4))
        self._svc_label = tk.Label(svc_frame, text="服务未启动", bg=C_BG, fg=C_FG2,
                                   font=("微软雅黑", 10))
        self._svc_label.pack(side="left", padx=(0, 10))
        self._btn_svc = self._btn(svc_frame, "启动服务", self._toggle_service, C_ACCENT)
        self._btn_svc.pack(side="left", padx=4)
        self._btn(svc_frame, "下载模型", self._download_models).pack(side="left", padx=4)

        ttk.Separator(self, orient="horizontal").pack(fill="x", padx=16)

        # 主体（左右布局）
        body = tk.Frame(self, bg=C_BG)
        body.pack(fill="both", expand=True, padx=16, pady=8)

        # ── 左侧：提交任务 ────────────────────────────────────────────────────
        left = tk.Frame(body, bg=C_PANEL, bd=0, padx=12, pady=12)
        left.pack(side="left", fill="y", padx=(0, 8))
        left.pack_propagate(False)
        left.configure(width=240)

        tk.Label(left, text="添加任务", bg=C_PANEL, fg=C_FG,
                 font=("微软雅黑", 11, "bold")).pack(anchor="w", pady=(0, 10))

        # 文件选择
        tk.Label(left, text="视频文件 / 文件夹", bg=C_PANEL, fg=C_FG2,
                 font=("微软雅黑", 9)).pack(anchor="w")
        self._path_var = tk.StringVar()
        path_row = tk.Frame(left, bg=C_PANEL)
        path_row.pack(fill="x", pady=(2, 8))
        tk.Entry(path_row, textvariable=self._path_var, bg=C_BTN, fg=C_FG,
                 insertbackground=C_FG, relief="flat", bd=4,
                 font=("微软雅黑", 9)).pack(side="left", fill="x", expand=True)

        btn_row = tk.Frame(left, bg=C_PANEL)
        btn_row.pack(fill="x", pady=(0, 12))
        self._btn(btn_row, "选文件", self._pick_file).pack(side="left", padx=(0, 4))
        self._btn(btn_row, "选文件夹", self._pick_folder).pack(side="left")

        # 翻译模型
        tk.Label(left, text="翻译模型", bg=C_PANEL, fg=C_FG2,
                 font=("微软雅黑", 9)).pack(anchor="w")
        self._model_var = tk.StringVar(value="nllb")
        for val, label in [("nllb", "NLLB-200（推荐）"), ("qwen", "Qwen2.5（口语化）")]:
            tk.Radiobutton(left, text=label, variable=self._model_var, value=val,
                           bg=C_PANEL, fg=C_FG, selectcolor=C_BTN,
                           activebackground=C_PANEL, activeforeground=C_FG,
                           font=("微软雅黑", 9)).pack(anchor="w")

        # 源语言
        tk.Label(left, text="\n源语言（Whisper提示）", bg=C_PANEL, fg=C_FG2,
                 font=("微软雅黑", 9)).pack(anchor="w")
        self._lang_var = tk.StringVar(value="en")
        lang_row = tk.Frame(left, bg=C_PANEL)
        lang_row.pack(fill="x", pady=(2, 12))
        ttk.Combobox(lang_row, textvariable=self._lang_var, width=8,
                     values=["en", "zh", "ja", "ko", "th", "auto"],
                     state="readonly").pack(side="left")
        tk.Label(lang_row, text="（en=英文）", bg=C_PANEL, fg=C_FG2,
                 font=("微软雅黑", 8)).pack(side="left", padx=6)

        # 提交按钮
        self._btn_submit = self._btn(left, "提 交 任 务", self._submit,
                                     C_ACCENT, width=20, pady=6)
        self._btn_submit.pack(fill="x", pady=(8, 0))

        # 队列统计
        tk.Label(left, text="", bg=C_PANEL).pack(pady=4)
        self._stat_label = tk.Label(left, text="队列: 0  完成: 0  失败: 0",
                                    bg=C_PANEL, fg=C_FG2, font=("微软雅黑", 9))
        self._stat_label.pack(anchor="w")

        # ── 右侧：任务列表 + 日志 ─────────────────────────────────────────────
        right = tk.Frame(body, bg=C_BG)
        right.pack(side="left", fill="both", expand=True)

        # 任务列表
        list_frame = tk.Frame(right, bg=C_PANEL, padx=8, pady=8)
        list_frame.pack(fill="both", expand=True)

        hdr = tk.Frame(list_frame, bg=C_PANEL)
        hdr.pack(fill="x", pady=(0, 6))
        tk.Label(hdr, text="任务列表", bg=C_PANEL, fg=C_FG,
                 font=("微软雅黑", 11, "bold")).pack(side="left")
        self._btn(hdr, "清除已完成", self._clear_done).pack(side="right")

        cols = ("file", "model", "status", "progress", "elapsed")
        self._tree = ttk.Treeview(list_frame, columns=cols, show="headings",
                                  selectmode="browse", height=12)
        self._tree.heading("file",     text="文件名")
        self._tree.heading("model",    text="模型")
        self._tree.heading("status",   text="状态")
        self._tree.heading("progress", text="进度")
        self._tree.heading("elapsed",  text="耗时(s)")
        self._tree.column("file",     width=300, anchor="w")
        self._tree.column("model",    width=60,  anchor="center")
        self._tree.column("status",   width=160, anchor="w")
        self._tree.column("progress", width=60,  anchor="center")
        self._tree.column("elapsed",  width=60,  anchor="center")

        style = ttk.Style()
        style.theme_use("clam")
        style.configure("Treeview",
                         background=C_BTN, foreground=C_FG,
                         fieldbackground=C_BTN, rowheight=24,
                         font=("微软雅黑", 9))
        style.configure("Treeview.Heading",
                         background=C_PANEL, foreground=C_FG2,
                         font=("微软雅黑", 9, "bold"))
        style.map("Treeview", background=[("selected", C_ACCENT)])

        vsb = ttk.Scrollbar(list_frame, orient="vertical", command=self._tree.yview)
        self._tree.configure(yscrollcommand=vsb.set)
        self._tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="left", fill="y")

        # 日志区
        log_frame = tk.Frame(right, bg=C_PANEL, padx=8, pady=6)
        log_frame.pack(fill="x", pady=(8, 0))
        tk.Label(log_frame, text="日志", bg=C_PANEL, fg=C_FG2,
                 font=("微软雅黑", 9, "bold")).pack(anchor="w")
        self._log = tk.Text(log_frame, height=6, bg=C_BTN, fg=C_FG2,
                            font=("Consolas", 9), relief="flat",
                            state="disabled", wrap="word")
        self._log.pack(fill="x")

    def _btn(self, parent, text, cmd, bg=None, **kw):
        bg = bg or C_BTN
        kw.setdefault("padx", 8)
        kw.setdefault("pady", 3)
        b = tk.Button(parent, text=text, command=cmd, bg=bg, fg=C_FG,
                      activebackground=C_BTN_H, activeforeground=C_FG,
                      relief="flat", bd=0,
                      font=("微软雅黑", 9), cursor="hand2", **kw)
        return b

    # ─── 服务管理 ─────────────────────────────────────────────────────────────

    def _toggle_service(self):
        if self._service_proc and self._service_proc.poll() is None:
            self._stop_service()
        else:
            self._start_service()

    def _start_service(self):
        self._log_msg(f"正在启动字幕服务...（Python: {PYTHON_EXE}）")
        try:
            self._service_proc = subprocess.Popen(
                [PYTHON_EXE, str(SERVICE_PY)],
                cwd=str(ROOT_DIR),
                creationflags=subprocess.CREATE_NEW_CONSOLE if os.name == "nt" else 0,
            )
            self._log_msg(f"服务进程已启动 (PID {self._service_proc.pid})")
        except Exception as e:
            self._log_msg(f"启动失败: {e}", error=True)

    def _stop_service(self):
        if self._service_proc:
            self._service_proc.terminate()
            self._log_msg("服务已停止")
            self._service_proc = None

    def _download_models(self):
        self._log_msg("正在打开模型下载窗口...")
        subprocess.Popen(
            [PYTHON_EXE, str(MODELS_PY)],
            cwd=str(ROOT_DIR),
            creationflags=subprocess.CREATE_NEW_CONSOLE if os.name == "nt" else 0,
        )

    # ─── 文件选择 ─────────────────────────────────────────────────────────────

    def _pick_file(self):
        f = filedialog.askopenfilename(
            title="选择视频文件",
            filetypes=[("视频文件", "*.mp4 *.mkv *.avi *.mov *.flv *.wmv *.m4v *.webm"),
                       ("所有文件", "*.*")]
        )
        if f:
            self._path_var.set(f)

    def _pick_folder(self):
        d = filedialog.askdirectory(title="选择视频文件夹（批量处理）")
        if d:
            self._path_var.set(d)

    # ─── 提交任务 ─────────────────────────────────────────────────────────────

    def _submit(self):
        import requests as req

        path = self._path_var.get().strip()
        if not path:
            messagebox.showwarning("提示", "请先选择视频文件或文件夹")
            return

        p = Path(path)
        if p.is_file():
            files = [p] if p.suffix.lower() in VIDEO_EXTS else []
        elif p.is_dir():
            files = sorted(
                (f for f in p.rglob("*") if f.suffix.lower() in VIDEO_EXTS),
                key=lambda f: [int(c) if c.isdigit() else c.lower()
                               for c in re.split(r"(\d+)", f.name)]
            )
        else:
            messagebox.showerror("错误", f"路径不存在: {path}")
            return

        if not files:
            messagebox.showwarning("提示", "未找到支持的视频文件")
            return

        model = self._model_var.get()
        lang  = self._lang_var.get()

        def do_submit():
            ok = fail = 0
            for f in files:
                try:
                    r = req.post(f"{SERVICE_URL}/transcribe", json={
                        "file_path": str(f),
                        "translate_model": model,
                        "source_lang": lang,
                    }, timeout=5)
                    if r.status_code == 200:
                        job_id = r.json()["job_id"]
                        self._jobs[job_id] = {"file": f.name, "model": model}
                        self.after(0, self._add_row, job_id, f.name, model)
                        ok += 1
                    else:
                        fail += 1
                        self._log_msg(f"提交失败 {f.name}: {r.text}", error=True)
                except Exception as e:
                    fail += 1
                    self._log_msg(f"连接失败: {e}（服务是否已启动？）", error=True)
            self._log_msg(f"已提交 {ok} 个任务" + (f"，{fail} 个失败" if fail else ""))

        threading.Thread(target=do_submit, daemon=True).start()

    def _add_row(self, job_id, filename, model):
        self._tree.insert("", "end", iid=job_id,
                          values=(filename, model, "等待中...", "0%", "-"))

    # ─── 轮询进度 ─────────────────────────────────────────────────────────────

    def _start_poll_loop(self):
        def loop():
            import requests as req
            while self._running:
                # 检查服务状态
                try:
                    r = req.get(f"{SERVICE_URL}/", timeout=2)
                    alive = r.status_code == 200
                except Exception:
                    alive = False
                self.after(0, self._update_svc_status, alive)

                # 更新任务进度
                for job_id in list(self._jobs.keys()):
                    try:
                        r = req.get(f"{SERVICE_URL}/status/{job_id}", timeout=2)
                        if r.status_code == 200:
                            self.after(0, self._update_row, job_id, r.json())
                    except Exception:
                        pass

                # 更新统计
                counts = {"pending": 0, "running": 0, "done": 0, "failed": 0}
                for j in self._jobs.values():
                    s = j.get("status", "pending")
                    counts[s] = counts.get(s, 0) + 1
                self.after(0, self._stat_label.config,
                           {"text": f"队列: {counts['pending']+counts['running']}  "
                                    f"完成: {counts['done']}  失败: {counts['failed']}"})

                time.sleep(3)

        self._poll_thread = threading.Thread(target=loop, daemon=True)
        self._poll_thread.start()

    def _update_svc_status(self, alive: bool):
        if alive:
            self._svc_dot.config(fg=C_GREEN)
            self._svc_label.config(text="服务运行中")
            self._btn_svc.config(text="停止服务", bg=C_RED)
        else:
            self._svc_dot.config(fg=C_RED)
            self._svc_label.config(text="服务未启动")
            self._btn_svc.config(text="启动服务", bg=C_ACCENT)

    def _update_row(self, job_id: str, data: dict):
        if not self._tree.exists(job_id):
            return
        status   = data.get("status", "")
        step     = data.get("step", "")
        progress = data.get("progress", 0)
        elapsed  = data.get("elapsed", 0)

        status_text = step or status
        prog_text   = f"{progress}%"

        tag = ""
        if status == "done":
            tag = "done"
            status_text = f"✓ {data.get('segment_count','')}句"
            self._log_msg(f"✓ {self._jobs[job_id]['file']} 完成（{elapsed:.0f}s）")
        elif status == "failed":
            tag = "fail"
            status_text = f"✗ {data.get('error','')[:30]}"
            self._log_msg(f"✗ {self._jobs[job_id]['file']} 失败", error=True)

        self._jobs[job_id]["status"] = status
        self._tree.item(job_id, values=(
            self._jobs[job_id]["file"],
            self._jobs[job_id]["model"],
            status_text, prog_text,
            f"{elapsed:.0f}" if elapsed else "-"
        ))
        self._tree.tag_configure("done", foreground=C_GREEN)
        self._tree.tag_configure("fail", foreground=C_RED)
        if tag:
            self._tree.item(job_id, tags=(tag,))

    def _clear_done(self):
        to_del = [jid for jid, j in self._jobs.items()
                  if j.get("status") in ("done", "failed")]
        for jid in to_del:
            self._tree.delete(jid)
            del self._jobs[jid]

    # ─── 日志 ─────────────────────────────────────────────────────────────────

    def _log_msg(self, msg: str, error: bool = False):
        def _do():
            ts = time.strftime("%H:%M:%S")
            color = C_RED if error else C_FG2
            self._log.config(state="normal")
            self._log.insert("end", f"[{ts}] {msg}\n")
            self._log.see("end")
            self._log.config(state="disabled")
        self.after(0, _do)

    # ─── 关闭 ─────────────────────────────────────────────────────────────────

    def _on_close(self):
        self._running = False
        if self._service_proc and self._service_proc.poll() is None:
            if messagebox.askyesno("关闭", "字幕服务正在运行，是否同时停止服务？"):
                self._service_proc.terminate()
        self.destroy()


if __name__ == "__main__":
    app = App()
    app.mainloop()
