"""
水印训练样本采集工具
━━━━━━━━━━━━━━━━━━━━
加载视频 → 拖拽框选裁剪区域 → 按间隔提取帧 → 保存到 dataset_watermark/
"""
from __future__ import annotations

import base64
import threading
import time
import webbrowser
from pathlib import Path

import cv2
import numpy as np
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
from PIL import Image, ImageTk

DATASET_DIR = Path(__file__).parent / "dataset_watermark"
IMG_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}

CANVAS_W = 760
CANVAS_H = 480


class CropSampler:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("水印样本采集工具")
        self.root.resizable(True, True)
        self.root.minsize(900, 620)

        self.cap: cv2.VideoCapture | None = None
        self.total_frames = 0
        self.fps = 30.0
        self.frame_w = 1
        self.frame_h = 1

        # display scale / offset
        self._scale = 1.0
        self._off_x = 0
        self._off_y = 0

        # selection in normalized coords (0~1)
        self.sel: tuple[float, float, float, float] | None = None
        self._strip_rects: list | None = None  # 多段条带模式
        self._drag_start: tuple[int, int] | None = None

        self._stop_flag = False
        self._photo: ImageTk.PhotoImage | None = None

        self._build_ui()
        self._refresh_stats()

    # ──────────────────────────────────────────────────────── UI build ──────

    def _build_ui(self):
        self.root.configure(bg="#f5f5f5")

        # ── top bar: path input ──────────────────────────────────────────────
        top = tk.Frame(self.root, bg="#f5f5f5")
        top.pack(fill=tk.X, padx=10, pady=(10, 4))

        tk.Label(top, text="视频路径:", bg="#f5f5f5").pack(side=tk.LEFT)
        self._path_var = tk.StringVar()
        tk.Entry(top, textvariable=self._path_var, width=60,
                 font=("", 10)).pack(side=tk.LEFT, padx=6)
        tk.Button(top, text="浏览…", command=self._browse_video).pack(side=tk.LEFT)
        tk.Button(top, text="加载", bg="#7c3aed", fg="white",
                  command=self._load_video).pack(side=tk.LEFT, padx=(4, 0))

        # ── main area ────────────────────────────────────────────────────────
        body = tk.Frame(self.root, bg="#f5f5f5")
        body.pack(fill=tk.BOTH, padx=10, pady=4)

        # left: canvas
        left = tk.Frame(body, bg="#f5f5f5")
        left.pack(side=tk.LEFT)

        self.canvas = tk.Canvas(left, width=CANVAS_W, height=CANVAS_H,
                                bg="#1a1a1a", cursor="crosshair",
                                highlightthickness=1, highlightbackground="#ccc")
        self.canvas.pack()
        self.canvas.bind("<ButtonPress-1>",   self._on_press)
        self.canvas.bind("<B1-Motion>",        self._on_drag)
        self.canvas.bind("<ButtonRelease-1>",  self._on_release)

        # canvas placeholder text
        self._hint_id = self.canvas.create_text(
            CANVAS_W // 2, CANVAS_H // 2,
            text="请先加载视频\n\n加载后拖拽鼠标框选裁剪区域",
            fill="#555", font=("", 14), justify=tk.CENTER, tags="hint"
        )

        # scrubber
        scrub = tk.Frame(left, bg="#f5f5f5")
        scrub.pack(fill=tk.X, pady=(4, 0))
        tk.Button(scrub, text="◀◀", width=3,
                  command=lambda: self._seek_rel(-int(self.fps * 5))).pack(side=tk.LEFT)
        tk.Button(scrub, text="◀",  width=2,
                  command=lambda: self._seek_rel(-1)).pack(side=tk.LEFT)
        self._scrubber = ttk.Scale(scrub, from_=0, to=1000,
                                   orient=tk.HORIZONTAL, command=self._on_scrub)
        self._scrubber.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=4)
        tk.Button(scrub, text="▶",  width=2,
                  command=lambda: self._seek_rel(1)).pack(side=tk.LEFT)
        tk.Button(scrub, text="▶▶", width=3,
                  command=lambda: self._seek_rel(int(self.fps * 5))).pack(side=tk.LEFT)
        self._time_lbl = tk.Label(scrub, text="0:00 / 0:00",
                                  width=14, bg="#f5f5f5")
        self._time_lbl.pack(side=tk.LEFT)

        # selection info
        self._sel_lbl = tk.Label(
            left, text="拖拽鼠标在画面上框选要裁剪的区域  |  不框选则保存全帧",
            fg="#888", bg="#f5f5f5", font=("", 9)
        )
        self._sel_lbl.pack(anchor=tk.W, pady=(3, 0))

        # right: controls (scrollable)
        _right_outer = tk.Frame(body, bg="#f5f5f5", width=220)
        _right_outer.pack(side=tk.LEFT, fill=tk.Y, padx=(14, 0))
        _right_outer.pack_propagate(False)

        _right_canvas = tk.Canvas(_right_outer, bg="#f5f5f5",
                                   highlightthickness=0, width=200)
        _right_sb = tk.Scrollbar(_right_outer, orient=tk.VERTICAL,
                                  command=_right_canvas.yview)
        _right_canvas.configure(yscrollcommand=_right_sb.set)
        _right_sb.pack(side=tk.RIGHT, fill=tk.Y)
        _right_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        right = tk.Frame(_right_canvas, bg="#f5f5f5")
        _right_win = _right_canvas.create_window((0, 0), window=right, anchor="nw")

        def _on_right_configure(e):
            _right_canvas.configure(scrollregion=_right_canvas.bbox("all"))
        def _on_canvas_resize(e):
            _right_canvas.itemconfig(_right_win, width=e.width)
        right.bind("<Configure>", _on_right_configure)
        _right_canvas.bind("<Configure>", _on_canvas_resize)

        # 鼠标滚轮滚动
        def _on_mousewheel(e):
            _right_canvas.yview_scroll(int(-1 * (e.delta / 120)), "units")
        _right_canvas.bind_all("<MouseWheel>", _on_mousewheel)

        def _section(title):
            tk.Label(right, text=title, bg="#f5f5f5",
                     font=("", 10, "bold"), fg="#374151").pack(anchor=tk.W, pady=(12, 2))

        # ── interval ────────────────────────────────────────────────────────
        _section("采样间隔（秒）")
        self._interval_var = tk.DoubleVar(value=1.0)
        sp = tk.Spinbox(right, from_=0.1, to=120, increment=0.5,
                        textvariable=self._interval_var,
                        width=8, font=("", 11))
        sp.pack(anchor=tk.W)

        # ── label ───────────────────────────────────────────────────────────
        _section("标签")
        self._label_var = tk.StringVar(value="watermark")
        tk.Radiobutton(right, text="有水印  (watermark)",
                       variable=self._label_var, value="watermark",
                       bg="#f5f5f5").pack(anchor=tk.W)
        tk.Radiobutton(right, text="无水印  (clean)",
                       variable=self._label_var, value="clean",
                       bg="#f5f5f5").pack(anchor=tk.W)

        # ── output dir ──────────────────────────────────────────────────────
        _section("输出目录")
        self._out_var = tk.StringVar(value=str(DATASET_DIR))
        tk.Entry(right, textvariable=self._out_var,
                 width=24, font=("", 9)).pack(anchor=tk.W)
        tk.Button(right, text="选择目录…",
                  command=self._browse_out).pack(anchor=tk.W, pady=2)

        # ── 快捷条带选区 ─────────────────────────────────────────────────────
        ttk.Separator(right, orient=tk.HORIZONTAL).pack(fill=tk.X, pady=8)
        tk.Label(right, text="快捷条带（上/下边水印区域）", bg="#f5f5f5",
                 font=("", 10, "bold"), fg="#374151").pack(anchor=tk.W, pady=(0, 4))

        strip_row = tk.Frame(right, bg="#f5f5f5")
        strip_row.pack(anchor=tk.W)
        self._strip_top_var = tk.BooleanVar(value=True)
        self._strip_bot_var = tk.BooleanVar(value=True)
        self._strip_top_cb = tk.Checkbutton(
            strip_row, text="▀ 上边", variable=self._strip_top_var,
            bg="#f5f5f5", command=self._on_strip_toggle)
        self._strip_top_cb.pack(side=tk.LEFT)
        self._strip_bot_cb = tk.Checkbutton(
            strip_row, text="▄ 下边", variable=self._strip_bot_var,
            bg="#f5f5f5", command=self._on_strip_toggle)
        self._strip_bot_cb.pack(side=tk.LEFT)

        pct_row = tk.Frame(right, bg="#f5f5f5")
        pct_row.pack(anchor=tk.W, pady=(2, 0))
        tk.Label(pct_row, text="高度", bg="#f5f5f5", font=("", 9)).pack(side=tk.LEFT)
        self._strip_pct_var = tk.IntVar(value=15)
        tk.Spinbox(pct_row, from_=1, to=50, increment=1,
                   textvariable=self._strip_pct_var, width=4,
                   font=("", 10)).pack(side=tk.LEFT, padx=2)
        tk.Label(pct_row, text="%", bg="#f5f5f5", font=("", 9)).pack(side=tk.LEFT)
        tk.Button(pct_row, text="应用", font=("", 9),
                  bg="#ede9fe", fg="#7c3aed",
                  command=self._apply_strip_sel).pack(side=tk.LEFT, padx=(6, 0))

        # ── clear sel ───────────────────────────────────────────────────────
        ttk.Separator(right, orient=tk.HORIZONTAL).pack(fill=tk.X, pady=8)
        tk.Button(right, text="清除选区（还原全帧）",
                  command=self._clear_sel).pack(fill=tk.X)

        # ── extract ─────────────────────────────────────────────────────────
        ttk.Separator(right, orient=tk.HORIZONTAL).pack(fill=tk.X, pady=8)
        self._run_btn = tk.Button(
            right, text="开始提取", font=("", 11, "bold"),
            bg="#7c3aed", fg="white", command=self._start_extract
        )
        self._run_btn.pack(fill=tk.X)
        self._stop_btn = tk.Button(
            right, text="停止", state=tk.DISABLED,
            command=self._stop_extract
        )
        self._stop_btn.pack(fill=tk.X, pady=(4, 0))

        self._prog_bar = ttk.Progressbar(right, maximum=100)
        self._prog_bar.pack(fill=tk.X, pady=(8, 2))
        self._prog_lbl = tk.Label(right, text="", fg="#555",
                                  bg="#f5f5f5", font=("", 9))
        self._prog_lbl.pack(anchor=tk.W)

        # ── dataset stats ───────────────────────────────────────────────────
        ttk.Separator(right, orient=tk.HORIZONTAL).pack(fill=tk.X, pady=8)
        tk.Label(right, text="数据集统计", bg="#f5f5f5",
                 font=("", 10, "bold"), fg="#374151").pack(anchor=tk.W)
        self._stats_lbl = tk.Label(right, text="clean: 0\nwatermark: 0",
                                   fg="#374151", bg="#f5f5f5",
                                   justify=tk.LEFT, font=("", 10))
        self._stats_lbl.pack(anchor=tk.W, pady=2)
        tk.Button(right, text="刷新统计",
                  command=self._refresh_stats).pack(anchor=tk.W)

        # ── 短剧拆解 ────────────────────────────────────────────────────────
        ttk.Separator(right, orient=tk.HORIZONTAL).pack(fill=tk.X, pady=8)
        tk.Button(
            right, text="🎬 短剧拆解报告…",
            font=("", 10, "bold"), bg="#ede9fe", fg="#7c3aed",
            command=lambda: DramaAnalyzer(self.root)
        ).pack(fill=tk.X)

    # ──────────────────────────────────────────────────────── video ─────────

    def _browse_video(self):
        path = filedialog.askopenfilename(
            filetypes=[("视频文件", "*.mp4 *.mov *.avi *.mkv *.flv"), ("所有文件", "*.*")]
        )
        if path:
            self._path_var.set(path)
            self._load_video()

    def _browse_out(self):
        path = filedialog.askdirectory()
        if path:
            self._out_var.set(path)

    def _load_video(self):
        path = self._path_var.get().strip().strip('"')
        if not path or not Path(path).exists():
            messagebox.showerror("错误", "视频文件不存在")
            return
        if self.cap:
            self.cap.release()
        self.cap = cv2.VideoCapture(path)
        if not self.cap.isOpened():
            messagebox.showerror("错误", "无法打开视频")
            return
        self.fps          = self.cap.get(cv2.CAP_PROP_FPS) or 30.0
        self.total_frames = int(self.cap.get(cv2.CAP_PROP_FRAME_COUNT))
        self.frame_w      = int(self.cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        self.frame_h      = int(self.cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        self._scrubber.config(to=max(1, self.total_frames - 1))
        self.canvas.delete("hint")
        self._show_frame(0)

    def _show_frame(self, idx: int):
        if not self.cap:
            return
        idx = max(0, min(idx, self.total_frames - 1))
        self.cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
        ret, frame = self.cap.read()
        if not ret:
            return
        self._cur_frame = frame
        self._render_frame(frame)
        sec = idx / self.fps
        total_sec = self.total_frames / self.fps
        self._time_lbl.config(text=f"{self._fmt(sec)} / {self._fmt(total_sec)}")

    def _fmt(self, sec: float) -> str:
        m = int(sec // 60)
        s = int(sec % 60)
        return f"{m}:{s:02d}"

    def _render_frame(self, frame: cv2.Mat):
        h, w = frame.shape[:2]
        scale = min(CANVAS_W / w, CANVAS_H / h)
        dw, dh = int(w * scale), int(h * scale)
        self._scale = scale
        self._off_x = (CANVAS_W - dw) // 2
        self._off_y = (CANVAS_H - dh) // 2

        rgb  = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        img  = Image.fromarray(rgb).resize((dw, dh), Image.LANCZOS)
        self._photo = ImageTk.PhotoImage(img)
        self.canvas.delete("frame")
        self.canvas.create_image(
            self._off_x, self._off_y, anchor=tk.NW,
            image=self._photo, tags="frame"
        )
        self._draw_sel()

    # ──────────────────────────────────────────────────────── selection ──────

    def _canvas_to_norm(self, cx: int, cy: int) -> tuple[float, float]:
        fx = (cx - self._off_x) / (self.frame_w * self._scale)
        fy = (cy - self._off_y) / (self.frame_h * self._scale)
        return max(0.0, min(1.0, fx)), max(0.0, min(1.0, fy))

    def _norm_to_canvas(self, nx: float, ny: float) -> tuple[float, float]:
        return (
            self._off_x + nx * self.frame_w * self._scale,
            self._off_y + ny * self.frame_h * self._scale,
        )

    def _draw_sel(self):
        self.canvas.delete("sel")
        if not self.sel:
            return
        x1n, y1n, x2n, y2n = self.sel
        cx1, cy1 = self._norm_to_canvas(x1n, y1n)
        cx2, cy2 = self._norm_to_canvas(x2n, y2n)
        # dim overlay outside selection
        self.canvas.create_rectangle(
            self._off_x, self._off_y, cx1, cy2,
            fill="#000", stipple="gray50", outline="", tags="sel"
        )
        self.canvas.create_rectangle(
            cx2, self._off_y,
            self._off_x + self.frame_w * self._scale, cy2,
            fill="#000", stipple="gray50", outline="", tags="sel"
        )
        self.canvas.create_rectangle(
            self._off_x, self._off_y,
            self._off_x + self.frame_w * self._scale, cy1,
            fill="#000", stipple="gray50", outline="", tags="sel"
        )
        self.canvas.create_rectangle(
            self._off_x, cy2,
            self._off_x + self.frame_w * self._scale,
            self._off_y + self.frame_h * self._scale,
            fill="#000", stipple="gray50", outline="", tags="sel"
        )
        # border
        self.canvas.create_rectangle(
            cx1, cy1, cx2, cy2,
            outline="#a855f7", width=2, tags="sel"
        )
        # size label
        pw = int((x2n - x1n) * self.frame_w)
        ph = int((y2n - y1n) * self.frame_h)
        self.canvas.create_text(
            cx1 + 4, cy1 + 4, anchor=tk.NW,
            text=f"{pw}×{ph}", fill="#a855f7",
            font=("", 9, "bold"), tags="sel"
        )

    def _on_press(self, e):
        if not self.cap:
            return
        self._drag_start = (e.x, e.y)
        self.canvas.delete("sel")

    def _on_drag(self, e):
        if not self._drag_start:
            return
        x0, y0 = self._drag_start
        self.canvas.delete("sel")
        self.canvas.create_rectangle(
            x0, y0, e.x, e.y,
            outline="#a855f7", width=2, dash=(5, 3), tags="sel"
        )

    def _on_release(self, e):
        if not self._drag_start or not self.cap:
            return
        x0, y0 = self._drag_start
        self._drag_start = None
        x1n, y1n = self._canvas_to_norm(min(x0, e.x), min(y0, e.y))
        x2n, y2n = self._canvas_to_norm(max(x0, e.x), max(y0, e.y))
        if (x2n - x1n) < 0.01 or (y2n - y1n) < 0.01:
            self.sel = None
            self._sel_lbl.config(text="选区太小，请重新框选", fg="#e53e3e")
            self._draw_sel()
            return
        self.sel = (x1n, y1n, x2n, y2n)
        pw = int((x2n - x1n) * self.frame_w)
        ph = int((y2n - y1n) * self.frame_h)
        self._sel_lbl.config(
            text=f"选区: x={x1n:.2f}~{x2n:.2f}, y={y1n:.2f}~{y2n:.2f}"
                 f"  |  {pw}×{ph} px"
                 f"  ({(x2n-x1n)*100:.0f}%宽 × {(y2n-y1n)*100:.0f}%高)",
            fg="#7c3aed"
        )
        self._draw_sel()

    def _on_strip_toggle(self):
        """勾选框变化时自动重新应用条带"""
        if self._strip_top_var.get() or self._strip_bot_var.get():
            self._apply_strip_sel()
        else:
            self._clear_sel()

    def _apply_strip_sel(self):
        """根据上/下勾选 + 百分比，更新 self.sel（合并两段为最小外接矩形）"""
        pct = max(1, min(50, self._strip_pct_var.get())) / 100
        top = self._strip_top_var.get()
        bot = self._strip_bot_var.get()
        if not top and not bot:
            self._clear_sel()
            return
        if top and bot:
            # 上下都选：外接矩形 = 整幅但只保存上下两条 → 用多段模式
            self.sel = None
            self._strip_rects = [
                (0.0, 0.0,       1.0, pct),
                (0.0, 1.0 - pct, 1.0, pct),
            ]
            self._sel_lbl.config(
                text=f"条带模式：上边 {pct*100:.0f}% + 下边 {pct*100:.0f}%（分开保存）",
                fg="#7c3aed"
            )
        elif top:
            self._strip_rects = None
            self.sel = (0.0, 0.0, 1.0, pct)          # (x1n, y1n, x2n, y2n)
            self._sel_lbl.config(
                text=f"条带模式：上边 {pct*100:.0f}%", fg="#7c3aed"
            )
        else:
            self._strip_rects = None
            self.sel = (0.0, 1.0 - pct, 1.0, 1.0)   # (x1n, y1n, x2n, y2n)
            self._sel_lbl.config(
                text=f"条带模式：下边 {pct*100:.0f}%", fg="#7c3aed"
            )
        if self.cap and hasattr(self, "_cur_frame"):
            self._render_frame(self._cur_frame)

    def _clear_sel(self):
        self.sel = None
        self._strip_rects = None
        if self.cap and hasattr(self, "_cur_frame"):
            self._draw_sel()
        self._sel_lbl.config(
            text="已清除选区，将保存全帧", fg="#888"
        )

    # ──────────────────────────────────────────────────────── scrubber ──────

    def _on_scrub(self, val):
        if hasattr(self, "_scrub_job"):
            self.root.after_cancel(self._scrub_job)
        self._scrub_job = self.root.after(
            60, lambda: self._show_frame(int(float(val)))
        )

    def _seek_rel(self, delta: int):
        if not self.cap:
            return
        cur = int(self.cap.get(cv2.CAP_PROP_POS_FRAMES))
        nxt = max(0, min(self.total_frames - 1, cur + delta))
        self._scrubber.set(nxt)
        self._show_frame(nxt)

    # ──────────────────────────────────────────────────────── extraction ──

    def _start_extract(self):
        if not self.cap:
            messagebox.showerror("错误", "请先加载视频")
            return
        self._stop_flag = False
        self._run_btn.config(state=tk.DISABLED)
        self._stop_btn.config(state=tk.NORMAL)
        self._prog_bar["value"] = 0
        self._prog_lbl.config(text="正在准备…")
        threading.Thread(target=self._extract_worker, daemon=True).start()

    def _stop_extract(self):
        self._stop_flag = True

    def _extract_worker(self):
        label        = self._label_var.get()
        interval_sec = float(self._interval_var.get())
        out_dir      = Path(self._out_var.get()) / label
        out_dir.mkdir(parents=True, exist_ok=True)

        step         = max(1, int(self.fps * interval_sec))
        total        = self.total_frames
        strip_rects  = getattr(self, "_strip_rects", None)  # 多段模式快照

        self.cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
        saved = 0
        idx   = 0

        while True:
            if self._stop_flag:
                break
            ret, frame = self.cap.read()
            if not ret:
                break

            if idx % step == 0:
                if strip_rects:
                    # 上下都选：每段分别保存为独立图片
                    crops = [self._crop_by_rect(frame, r) for r in strip_rects]
                    crops = [(ci, c) for ci, c in enumerate(crops) if c is not None and c.size > 0]
                else:
                    c = self._apply_crop(frame)
                    crops = [(0, c)] if c is not None and c.size > 0 else []

                ts = int(time.time() * 1000)
                for ci, crop in crops:
                    fname = f"{ts}_{idx}_{ci}.jpg"
                    ok, buf = cv2.imencode(".jpg", crop, [cv2.IMWRITE_JPEG_QUALITY, 92])
                    if ok:
                        (out_dir / fname).write_bytes(buf.tobytes())
                        saved += 1

                pct = min(100, int(idx / max(1, total) * 100))
                self.root.after(
                    0, self._update_prog, pct, saved, frame
                )
            idx += 1

        self.root.after(0, self._on_done, saved)

    def _crop_by_rect(self, frame: cv2.Mat,
                       rect: tuple[float, float, float, float]) -> cv2.Mat | None:
        """按归一化 (x, y, w, h) 裁剪，返回 None 表示区域无效"""
        h, w = frame.shape[:2]
        x1 = max(0, int(rect[0] * w))
        y1 = max(0, int(rect[1] * h))
        x2 = min(w, x1 + int(rect[2] * w))
        y2 = min(h, y1 + int(rect[3] * h))
        if x2 <= x1 or y2 <= y1:
            return None
        return frame[y1:y2, x1:x2]

    def _apply_crop(self, frame: cv2.Mat) -> cv2.Mat | None:
        if not self.sel:
            return frame
        h, w = frame.shape[:2]
        x1n, y1n, x2n, y2n = self.sel
        x1 = max(0, int(x1n * w))
        y1 = max(0, int(y1n * h))
        x2 = min(w, int(x2n * w))
        y2 = min(h, int(y2n * h))
        if x2 <= x1 or y2 <= y1:
            return frame
        return frame[y1:y2, x1:x2]

    def _update_prog(self, pct: int, saved: int, frame: cv2.Mat):
        self._prog_bar["value"] = pct
        self._prog_lbl.config(text=f"已保存 {saved} 张  ({pct}%)")
        # show live frame preview
        self._render_frame(frame)

    def _on_done(self, saved: int):
        self._run_btn.config(state=tk.NORMAL)
        self._stop_btn.config(state=tk.DISABLED)
        self._prog_bar["value"] = 100
        stopped = "（已手动停止）" if self._stop_flag else ""
        self._prog_lbl.config(text=f"完成{stopped}，共保存 {saved} 张")
        self._refresh_stats()
        messagebox.showinfo("完成", f"提取完成{stopped}\n共保存 {saved} 张图片")

    # ──────────────────────────────────────────────────────── stats ─────────

    def _refresh_stats(self):
        base = Path(self._out_var.get())

        def _count(folder: str) -> int:
            p = base / folder
            if not p.exists():
                return 0
            return sum(1 for f in p.iterdir() if f.suffix.lower() in IMG_EXTS)

        c = _count("clean")
        w = _count("watermark")
        self._stats_lbl.config(text=f"clean:      {c}\nwatermark: {w}")


# ─────────────────────────────────────────────────────────────────────────────
# 短剧拆解报告 HTML 生成
# ─────────────────────────────────────────────────────────────────────────────

def _make_drama_report_html(folder: str, episodes: list, strip_pct: float = 0.12) -> str:
    import html as _h
    from datetime import datetime

    folder_name = Path(folder).name
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def _fmt(sec: float) -> str:
        m = int(sec // 60); s = int(sec % 60)
        return f"{m}:{s:02d}"

    def _safe(s: str) -> str:
        return s.replace(".", "_").replace(" ", "_").replace("(", "_").replace(")", "_")\
                .replace("/", "_").replace("\\", "_").replace("'", "_")

    cards = ""
    for ep_idx, ep in enumerate(episodes):
        name   = ep["name"]
        frames = ep.get("frames", [])
        error  = ep.get("error")
        dur    = ep.get("duration", 0)

        if error:
            cards += (f'<div class="error-item">'
                      f'<span class="vname">{_h.escape(name)}</span>'
                      f'<span class="badge err">✗ {_h.escape(error)}</span>'
                      f'</div>\n')
            continue
        if not frames:
            continue

        ep_id = f"ep{ep_idx}"
        grid = ""
        for i, frm in enumerate(frames):
            fid = f"{ep_id}_f{i}"
            grid += (
                f'<div class="thumb-item" id="card_{fid}" data-ep="{ep_id}">'
                # 上条带图
                f'<img class="thumb" src="data:image/jpeg;base64,{frm["b64_top"]}" id="{fid}_top"'
                f' onclick="openLightbox(\'{fid}_top\')" title="上条带">'
                # 分隔间距
                f'<div style="height:3px"></div>'
                # 下条带图
                f'<img class="thumb" src="data:image/jpeg;base64,{frm["b64_bot"]}" id="{fid}_bot"'
                f' onclick="openLightbox(\'{fid}_bot\')" title="下条带">'
                f'<div class="thumb-label">{_fmt(frm["time"])}</div>'
                f'<div class="thumb-btns">'
                f'<button class="btn-w" onclick="markFrame(\'{fid}\',\'watermark\')">🏷 水印</button>'
                f'<button class="btn-c" onclick="markFrame(\'{fid}\',\'clean\')">✓ 干净</button>'
                f'</div>'
                f'</div>'
            )

        pct_lbl = f"{strip_pct*100:.0f}%"
        cards += (
            f'<div class="episode-card">'
            f'<div class="ep-name">'
            f'<span>{_h.escape(name)}</span>'
            f'<span class="ep-meta">{len(frames)} 帧 · {_fmt(dur)} · 上下{pct_lbl}条带</span>'
            f'<span class="ep-batch">'
            f'<button class="batch-w" onclick="markEpisode(\'{ep_id}\',\'watermark\')" title="本集全部标记为水印">⚡ 全部水印</button>'
            f'<button class="batch-c" onclick="markEpisode(\'{ep_id}\',\'clean\')" title="本集全部标记为干净">⚡ 全部干净</button>'
            f'</span>'
            f'</div>'
            f'<div class="thumbs-grid">{grid}</div>'
            f'</div>\n'
        )

    return f'''<!DOCTYPE html>
<html lang="zh-CN"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>短剧拆解报告 — {_h.escape(folder_name)}</title>
<style>
*,*::before,*::after{{box-sizing:border-box;margin:0;padding:0}}
body{{font-family:"Microsoft YaHei","PingFang SC",system-ui,sans-serif;font-size:14px;color:#1f2328;background:#f9f7f3;padding:24px}}
h1{{font-size:20px;font-weight:700;color:#7c3aed;margin-bottom:8px}}
.meta{{font-size:12px;color:#6b7280;margin-bottom:16px;line-height:1.8}}
.api-bar{{display:flex;align-items:center;gap:8px;margin-bottom:20px;padding:10px 14px;background:#fff;border:1px solid #e2ddd4;border-radius:8px;font-size:12px;flex-wrap:wrap}}
.api-bar input{{flex:1;min-width:180px;font-size:12px;padding:3px 6px;border:1px solid #d1d5db;border-radius:4px}}
.episode-card{{background:#fff;border:1px solid #e2ddd4;border-radius:10px;padding:16px;margin-bottom:16px;transition:box-shadow 0.2s}}
.episode-card:hover{{box-shadow:0 4px 12px rgba(0,0,0,.08)}}
.ep-name{{font-size:14px;font-weight:700;color:#1f2328;margin-bottom:12px;padding-bottom:8px;border-bottom:2px solid #f0f0f0;display:flex;align-items:center;gap:10px;flex-wrap:wrap}}
.ep-meta{{font-size:12px;font-weight:400;color:#9ca3af;flex:1}}
.ep-batch{{display:flex;gap:5px;margin-left:auto}}
.batch-w,.batch-c{{font-size:11px;padding:3px 10px;border-radius:4px;cursor:pointer;border:1px solid;font-weight:600}}
.batch-w{{background:#fef2f2;border-color:#fca5a5;color:#dc2626}}
.batch-c{{background:#f0fdf4;border-color:#86efac;color:#16a34a}}
.batch-w:disabled,.batch-c:disabled{{opacity:.4;cursor:default}}
.thumbs-grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(160px,1fr));gap:10px}}
.thumb-item{{display:flex;flex-direction:column;align-items:stretch;gap:4px}}
.thumb{{width:100%;height:auto;display:block;border:2px solid #e2ddd4;border-radius:6px;cursor:zoom-in;transition:box-shadow 0.2s}}
.thumb:hover{{box-shadow:0 2px 8px rgba(0,0,0,.15)}}
.thumb.marked-w{{border-color:#ef4444}}.thumb.marked-c{{border-color:#22c55e}}
.thumb-label{{font-size:11px;color:#6b7280;text-align:center}}
.thumb-btns{{display:flex;gap:4px;justify-content:center}}
.btn-w,.btn-c{{font-size:10px;padding:2px 8px;border-radius:3px;cursor:pointer;border:1px solid}}
.btn-w{{background:#fef2f2;border-color:#fca5a5;color:#dc2626}}
.btn-c{{background:#f0fdf4;border-color:#86efac;color:#16a34a}}
.btn-w:disabled,.btn-c:disabled{{opacity:.5;cursor:default}}
.marked-lbl{{font-size:10px;text-align:center;font-weight:600;padding:2px 0}}
.badge{{display:inline-flex;align-items:center;padding:3px 10px;border-radius:99px;font-size:12px;font-weight:600}}
.badge.err{{background:#fee2e2;color:#b91c1c}}
.error-item{{background:#fff;border:1px solid #fca5a5;border-radius:10px;padding:12px 16px;margin-bottom:8px;display:flex;align-items:center;gap:10px}}
.error-item .vname{{flex:1;font-weight:600}}
.lightbox-overlay{{display:none;position:fixed;top:0;left:0;width:100%;height:100%;background:rgba(0,0,0,.88);z-index:9999;align-items:center;justify-content:center}}
.lightbox-overlay.active{{display:flex}}
.lightbox-img{{max-width:90vw;max-height:90vh;display:block;border-radius:6px}}
.lightbox-close{{position:fixed;top:16px;right:20px;width:38px;height:38px;background:#f3f4f6;border:none;border-radius:50%;cursor:pointer;font-size:22px;color:#374151}}
@media(max-width:900px){{.thumbs-grid{{grid-template-columns:repeat(auto-fill,minmax(120px,1fr))}}}}
@media(max-width:520px){{.thumbs-grid{{grid-template-columns:repeat(3,1fr)}}}}
</style></head><body>
<h1>🎬 短剧拆解报告</h1>
<div class="meta">
  <div>来源文件夹：{_h.escape(folder)}</div>
  <div>生成时间：{now} &nbsp;|&nbsp; 共 {len([e for e in episodes if not e.get("error")])} 集 &nbsp;|&nbsp; 截图区域：上下各 {strip_pct*100:.0f}% 条带</div>
</div>
<div class="api-bar">
  <span>后端地址：</span>
  <input id="api-url" value="http://localhost:8765">
  <button onclick="checkApi()" style="font-size:11px;padding:3px 10px;cursor:pointer;border:1px solid #d1d5db;border-radius:4px;background:#fff">检测连接</button>
  <span id="api-status" style="font-size:11px;color:#9ca3af">未检测</span>
</div>

{cards}

<div id="lightbox" class="lightbox-overlay" onclick="closeLightbox()">
  <button class="lightbox-close" onclick="closeLightbox()">✕</button>
  <img id="lightbox-img" class="lightbox-img" src="" onclick="event.stopPropagation()">
</div>

<script>
function getApiBase() {{ return document.getElementById('api-url').value.replace(/\\/$/, ''); }}

// 发送单张图片到后端（不操作 UI）
async function _postImg(imgId, label) {{
  const apiBase = getApiBase();
  const img = document.getElementById(imgId);
  if (!img) return false;
  const b64 = img.src.replace('data:image/jpeg;base64,', '');
  const resp = await fetch(apiBase + '/api/watermark/dataset/add', {{
    method: 'POST',
    headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify({{image_b64: b64, label}})
  }});
  const data = await resp.json();
  if (data.ok) {{
    img.className = 'thumb ' + (label === 'watermark' ? 'marked-w' : 'marked-c');
    if (data.stats) {{
      const st = document.getElementById('api-status');
      st.textContent = `✓ 已连接  clean:${{data.stats.clean}} watermark:${{data.stats.watermark}}`;
      st.style.color = '#16a34a';
    }}
    return true;
  }}
  return false;
}}

// 标记单帧：上下条带各发送一次（两张独立样本）
async function markFrame(fid, label) {{
  const card = document.getElementById('card_' + fid);
  const btns = card ? card.querySelectorAll('button') : [];
  btns.forEach(b => b.disabled = true);
  try {{
    const ok1 = await _postImg(fid + '_top', label);
    const ok2 = await _postImg(fid + '_bot', label);
    if (ok1 && ok2) {{
      if (card) {{
        card.querySelector('.thumb-btns').innerHTML = label === 'watermark'
          ? '<span class="marked-lbl" style="color:#ef4444">✓ 已存为水印</span>'
          : '<span class="marked-lbl" style="color:#22c55e">✓ 已存为干净</span>';
        card.dataset.marked = '1';
      }}
    }} else {{
      btns.forEach(b => b.disabled = false);
      alert('保存失败，请检查后端连接');
    }}
  }} catch(e) {{
    btns.forEach(b => b.disabled = false);
    alert('请求失败，请确认后端已启动：' + getApiBase());
  }}
}}

async function markEpisode(epId, label) {{
  const cards = document.querySelectorAll(`[data-ep="${{epId}}"]:not([data-marked])`);
  if (!cards.length) return;
  const ep = cards[0].closest('.episode-card');
  const batchBtns = ep ? ep.querySelectorAll('.batch-w,.batch-c') : [];
  batchBtns.forEach(b => b.disabled = true);
  let ok = 0, fail = 0;
  for (const card of cards) {{
    const fid = card.id.replace(/^card_/, '');
    try {{
      const ok1 = await _postImg(fid + '_top', label);
      const ok2 = await _postImg(fid + '_bot', label);
      if (ok1 && ok2) {{ card.dataset.marked = '1'; ok++; }}
      else fail++;
    }} catch {{ fail++; }}
  }}
  batchBtns.forEach(b => b.disabled = false);
  if (fail > 0) alert(`完成，${{ok}} 帧成功，${{fail}} 帧失败，请检查后端连接`);
}}

async function checkApi() {{
  const apiBase = getApiBase();
  const st = document.getElementById('api-status');
  st.style.color = '#9ca3af'; st.textContent = '检测中…';
  try {{
    const resp = await fetch(apiBase + '/api/watermark/dataset/stats',
      {{signal: AbortSignal.timeout(3000)}});
    const data = await resp.json();
    st.style.color = '#16a34a';
    st.textContent = `✓ 已连接  clean:${{data.clean}} watermark:${{data.watermark}}`;
  }} catch {{
    st.style.color = '#dc2626';
    st.textContent = '✗ 无法连接，请先启动后端服务';
  }}
}}
function openLightbox(fid) {{
  document.getElementById('lightbox-img').src = document.getElementById(fid).src;
  document.getElementById('lightbox').classList.add('active');
}}
function closeLightbox() {{
  document.getElementById('lightbox').classList.remove('active');
  document.getElementById('lightbox-img').src = '';
}}
document.addEventListener('keydown', e => {{ if (e.key === 'Escape') closeLightbox(); }});
</script>
</body></html>'''


# ─────────────────────────────────────────────────────────────────────────────
# 短剧拆解窗口
# ─────────────────────────────────────────────────────────────────────────────

class DramaAnalyzer(tk.Toplevel):
    """从文件夹批量截图，生成可标注 HTML 报告"""

    VIDEO_EXTS = {".mp4", ".mov", ".avi", ".mkv", ".flv", ".wmv", ".ts", ".m2ts"}

    def __init__(self, parent):
        super().__init__(parent)
        self.title("短剧拆解 — 批量截图生成报告")
        self.geometry("680x340")
        self.resizable(True, True)
        self.configure(bg="#f5f5f5")
        self._stop_flag = False
        self._last_html: str | None = None
        self._build_ui()

    def _build_ui(self):
        pad = {"padx": 12, "pady": 4}

        # 文件夹
        r1 = tk.Frame(self, bg="#f5f5f5")
        r1.pack(fill=tk.X, padx=12, pady=(14, 3))
        tk.Label(r1, text="视频文件夹:", bg="#f5f5f5", width=10, anchor=tk.W).pack(side=tk.LEFT)
        self._folder_var = tk.StringVar()
        tk.Entry(r1, textvariable=self._folder_var, width=52, font=("", 10)).pack(side=tk.LEFT, padx=4)
        tk.Button(r1, text="浏览…", command=self._browse_folder).pack(side=tk.LEFT)

        # 报告路径
        r2 = tk.Frame(self, bg="#f5f5f5")
        r2.pack(fill=tk.X, padx=12, pady=3)
        tk.Label(r2, text="报告路径:", bg="#f5f5f5", width=10, anchor=tk.W).pack(side=tk.LEFT)
        self._html_var = tk.StringVar()
        tk.Entry(r2, textvariable=self._html_var, width=52, font=("", 10)).pack(side=tk.LEFT, padx=4)
        tk.Button(r2, text="另存…", command=self._browse_html).pack(side=tk.LEFT)

        # 参数行
        r3 = tk.Frame(self, bg="#f5f5f5")
        r3.pack(fill=tk.X, padx=12, pady=3)
        tk.Label(r3, text="截图间隔:", bg="#f5f5f5").pack(side=tk.LEFT)
        self._interval_var = tk.DoubleVar(value=1.0)
        tk.Spinbox(r3, from_=0.5, to=60, increment=0.5, textvariable=self._interval_var,
                   width=5, font=("", 10)).pack(side=tk.LEFT, padx=(3, 1))
        tk.Label(r3, text="秒   缩略图宽:", bg="#f5f5f5").pack(side=tk.LEFT)
        self._thumb_var = tk.IntVar(value=320)
        tk.Spinbox(r3, from_=120, to=960, increment=80, textvariable=self._thumb_var,
                   width=5, font=("", 10)).pack(side=tk.LEFT, padx=(3, 1))
        tk.Label(r3, text="px   条带高度:", bg="#f5f5f5").pack(side=tk.LEFT)
        self._strip_pct_var = tk.IntVar(value=12)
        tk.Spinbox(r3, from_=5, to=40, increment=1, textvariable=self._strip_pct_var,
                   width=4, font=("", 10)).pack(side=tk.LEFT, padx=(3, 1))
        tk.Label(r3, text="%（上下各）", bg="#f5f5f5").pack(side=tk.LEFT)

        # 按钮行
        r4 = tk.Frame(self, bg="#f5f5f5")
        r4.pack(fill=tk.X, padx=12, pady=(6, 4))
        self._run_btn = tk.Button(r4, text="开始生成报告", font=("", 11, "bold"),
                                   bg="#7c3aed", fg="white", command=self._start)
        self._run_btn.pack(side=tk.LEFT)
        self._stop_btn = tk.Button(r4, text="停止", state=tk.DISABLED,
                                    command=self._stop)
        self._stop_btn.pack(side=tk.LEFT, padx=(6, 0))
        self._open_btn = tk.Button(r4, text="打开报告 ↗", state=tk.DISABLED,
                                    bg="#ede9fe", fg="#7c3aed",
                                    command=self._open_report)
        self._open_btn.pack(side=tk.LEFT, padx=(6, 0))

        # 进度
        self._prog_bar = ttk.Progressbar(self, maximum=100)
        self._prog_bar.pack(fill=tk.X, padx=12, pady=(2, 2))
        self._prog_lbl = tk.Label(self, text="", fg="#555", bg="#f5f5f5", font=("", 9))
        self._prog_lbl.pack(anchor=tk.W, padx=14)

    # ── 对话框 ────────────────────────────────────────────────────────────────

    def _browse_folder(self):
        path = filedialog.askdirectory(title="选择短剧文件夹")
        if path:
            self._folder_var.set(path)
            if not self._html_var.get():
                self._html_var.set(str(Path(path) / "短剧拆解报告.html"))

    def _browse_html(self):
        path = filedialog.asksaveasfilename(
            title="保存报告为",
            defaultextension=".html",
            filetypes=[("HTML 文件", "*.html"), ("所有文件", "*.*")]
        )
        if path:
            self._html_var.set(path)

    def _open_report(self):
        if self._last_html:
            webbrowser.open(Path(self._last_html).as_uri())

    # ── 控制 ─────────────────────────────────────────────────────────────────

    def _start(self):
        folder = self._folder_var.get().strip().strip('"')
        if not folder or not Path(folder).exists():
            messagebox.showerror("错误", "视频文件夹不存在", parent=self)
            return
        html_path = self._html_var.get().strip()
        if not html_path:
            html_path = str(Path(folder) / "短剧拆解报告.html")
            self._html_var.set(html_path)
        self._stop_flag = False
        self._run_btn.config(state=tk.DISABLED)
        self._stop_btn.config(state=tk.NORMAL)
        self._open_btn.config(state=tk.DISABLED)
        self._prog_bar["value"] = 0
        self._prog_lbl.config(text="正在扫描文件夹…")
        threading.Thread(
            target=self._worker, args=(folder, html_path), daemon=True
        ).start()

    def _stop(self):
        self._stop_flag = True

    # ── 后台处理 ──────────────────────────────────────────────────────────────

    def _worker(self, folder: str, html_path: str):
        files = sorted(
            [f for f in Path(folder).iterdir()
             if f.suffix.lower() in self.VIDEO_EXTS],
            key=lambda p: p.name
        )
        if not files:
            self.after(0, lambda: messagebox.showwarning(
                "提示", "文件夹内未找到视频文件", parent=self))
            self.after(0, self._reset_ui)
            return

        interval_sec = float(self._interval_var.get())
        thumb_w = int(self._thumb_var.get())
        strip_pct = max(0.05, min(0.40, self._strip_pct_var.get() / 100))
        episodes = []

        for fi, vf in enumerate(files):
            if self._stop_flag:
                break
            self.after(0, self._prog_lbl.config,
                       {"text": f"({fi+1}/{len(files)}) 正在处理：{vf.name}"})

            cap = cv2.VideoCapture(str(vf))
            if not cap.isOpened():
                episodes.append({"name": vf.name, "frames": [], "error": "无法打开文件"})
                continue

            fps   = cap.get(cv2.CAP_PROP_FPS) or 30.0
            total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
            step  = max(1, int(fps * interval_sec))
            dur   = total / fps

            strip_pct = float(self._strip_pct_var.get()) / 100
            frames: list = []
            idx = 0
            while cap.isOpened():
                if self._stop_flag:
                    break
                ret, frame = cap.read()
                if not ret:
                    break
                if idx % step == 0:
                    fh, fw = frame.shape[:2]
                    sh = max(1, int(fh * strip_pct))
                    top_strip = frame[0:sh, :]
                    bot_strip = frame[fh - sh:fh, :]
                    # 两张独立图片，不拼合，避免影响 AI 训练
                    scale = min(1.0, thumb_w / fw)
                    tw = int(fw * scale)
                    top_small = cv2.resize(top_strip, (tw, max(1, int(sh * scale))))
                    bot_small = cv2.resize(bot_strip, (tw, max(1, int(sh * scale))))
                    ok_t, buf_t = cv2.imencode(".jpg", top_small, [cv2.IMWRITE_JPEG_QUALITY, 85])
                    ok_b, buf_b = cv2.imencode(".jpg", bot_small, [cv2.IMWRITE_JPEG_QUALITY, 85])
                    if ok_t and ok_b:
                        frames.append({
                            "time": round(idx / fps, 1),
                            "b64_top": base64.b64encode(buf_t).decode(),
                            "b64_bot": base64.b64encode(buf_b).decode(),
                        })
                    pct_ep = min(100, int(idx / max(1, total) * 100))
                    overall = int((fi + pct_ep / 100) / len(files) * 100)
                    self.after(0, self._update_prog, overall,
                               fi + 1, len(files), vf.name, pct_ep)
                idx += 1

            cap.release()
            episodes.append({"name": vf.name, "frames": frames, "duration": dur})

        html_content = _make_drama_report_html(folder, episodes, strip_pct=strip_pct)
        Path(html_path).write_text(html_content, encoding="utf-8")
        self._last_html = html_path
        self.after(0, self._on_done, len(episodes))

    def _update_prog(self, overall, fi, total_files, name, ep_pct):
        self._prog_bar["value"] = overall
        self._prog_lbl.config(
            text=f"({fi}/{total_files}) {name}  集内 {ep_pct}%"
        )

    def _on_done(self, ep_count):
        self._reset_ui()
        self._open_btn.config(state=tk.NORMAL)
        self._prog_bar["value"] = 100
        stopped = "（已手动停止）" if self._stop_flag else ""
        self._prog_lbl.config(text=f"完成{stopped}，共 {ep_count} 集，报告已保存")
        if messagebox.askyesno(
            "完成", f"报告已生成{stopped}\n{self._last_html}\n\n是否立即打开？",
            parent=self
        ):
            self._open_report()

    def _reset_ui(self):
        self._run_btn.config(state=tk.NORMAL)
        self._stop_btn.config(state=tk.DISABLED)


# ─────────────────────────────────────────────────────────────────────────────

def main():
    import traceback
    try:
        root = tk.Tk()
        CropSampler(root)
        root.mainloop()
    except Exception:
        err = traceback.format_exc()
        log_path = Path(__file__).parent / "crash.log"
        log_path.write_text(err, encoding="utf-8")
        try:
            import tkinter.messagebox as _mb
            _mb.showerror("启动错误", f"程序崩溃，详情已写入 crash.log\n\n{err}")
        except Exception:
            pass
        raise


if __name__ == "__main__":
    main()
