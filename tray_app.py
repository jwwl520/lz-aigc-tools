"""
tray_app.py — LZ AIGC Tools 系统托盘启动器

架构：纯 GUI 启动器，通过 subprocess + CREATE_NO_WINDOW 启动 main.py，
      stdout/stderr 管道接入内置日志窗口，无任何黑色命令行窗口弹出。

  python tray_app.py              正常模式：托盘 + 主窗口 + 启动后台服务
  python tray_app.py --collector  独立启动水印采集工具
"""
from __future__ import annotations

import logging
import os
import queue
import socket
import subprocess
import sys
import threading
import webbrowser
import winreg
from pathlib import Path

import tkinter as tk
from PIL import Image
import pystray

# Windows 标志：不弹出任何控制台窗口
_NO_WINDOW = 0x08000000

# ── 路径工具 ──────────────────────────────────────────────────────────────────

def _res(rel: str) -> str:
    """PyInstaller onefile 时返回 _MEIPASS 内路径，否则返回脚本目录"""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, rel)


def _work_dir() -> str:
    """工作目录：exe 所在目录（脚本模式下为脚本目录）"""
    return (
        os.path.dirname(sys.executable)
        if getattr(sys, "frozen", False)
        else os.path.dirname(os.path.abspath(__file__))
    )


def _lan_ip() -> str:
    """获取首选局域网 IPv4；失败时回退到 127.0.0.1。"""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def _tailscale_ip() -> str | None:
    """获取 Tailscale 网络 IPv4（100.x.x.x）；未安装或未登录时返回 None。"""
    # 优先用 tailscale CLI
    try:
        import shutil
        ts = shutil.which("tailscale")
        if ts:
            result = subprocess.run(
                [ts, "ip", "-4"],
                capture_output=True, text=True, timeout=5,
                creationflags=_NO_WINDOW,
            )
            if result.returncode == 0:
                ip = result.stdout.strip()
                if ip and ip.startswith("100."):
                    return ip
    except Exception:
        pass
    # 备用：遍历网卡找 100.x.x.x
    try:
        import netifaces
        for iface in netifaces.interfaces():
            addrs = netifaces.ifaddresses(iface).get(netifaces.AF_INET, [])
            for a in addrs:
                ip = a.get("addr", "")
                if ip.startswith("100."):
                    return ip
    except Exception:
        pass
    return None


def _find_python() -> str:
    """找到 venv 里的 Python 解释器"""
    if not getattr(sys, "frozen", False):
        # 开发模式：直接用当前解释器（已在 venv 内）
        return sys.executable
    # 打包模式：查找 exe 同目录的 .venv
    venv_py = os.path.join(_work_dir(), ".venv", "Scripts", "python.exe")
    if os.path.exists(venv_py):
        return venv_py
    raise FileNotFoundError(
        f"找不到 Python 解释器\n请确保 .venv 目录与 exe 在同一文件夹:\n{_work_dir()}"
    )


def _find_script(name: str) -> str:
    """在工作目录找脚本文件"""
    p = os.path.join(_work_dir(), name)
    if not os.path.exists(p):
        raise FileNotFoundError(f"找不到脚本: {p}")
    return p


def _ensure_firewall_port(port: int) -> None:
    """确保 Windows 防火墙放行指定端口（私有网络）。"""
    rule = f"LZ_AIGC_{port}"
    check_cmd = [
        "netsh", "advfirewall", "firewall", "show", "rule", f"name={rule}"
    ]
    add_cmd = [
        "netsh", "advfirewall", "firewall", "add", "rule",
        f"name={rule}", "dir=in", "action=allow", "protocol=TCP",
        f"localport={port}", "profile=private",
    ]
    try:
        res = subprocess.run(
            check_cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=_NO_WINDOW,
            check=False,
        )
        if res.returncode != 0:
            subprocess.run(
                add_cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=_NO_WINDOW,
                check=False,
            )
    except Exception:
        pass

# ── 常量 ──────────────────────────────────────────────────────────────────────

APP_NAME = "LZ AIGC Tools"
PORT     = 8765
ICO_PATH = _res("favicon.ico")
REG_KEY  = r"Software\Microsoft\Windows\CurrentVersion\Run"

# ── 日志队列 ──────────────────────────────────────────────────────────────────

_log_q: queue.Queue = queue.Queue()


class _GuiLogHandler(logging.Handler):
    _FMT = logging.Formatter("%(asctime)s  %(message)s", datefmt="%H:%M:%S")

    def emit(self, record: logging.LogRecord) -> None:
        try:
            _log_q.put_nowait(self._FMT.format(record) + "\n")
        except Exception:
            pass


def _setup_logging() -> None:
    h = _GuiLogHandler()
    h.setLevel(logging.DEBUG)
    logging.getLogger(APP_NAME).addHandler(h)


_log = logging.getLogger(APP_NAME)
_log.setLevel(logging.INFO)

# ── 服务子进程 ────────────────────────────────────────────────────────────────

_server_proc: subprocess.Popen | None = None


def _spawn_server() -> None:
    """在守护线程里启动 main.py 子进程，将其输出接入日志队列"""
    global _server_proc
    _ensure_firewall_port(PORT)
    try:
        python = _find_python()
        script = _find_script("main.py")
    except FileNotFoundError as exc:
        _log_q.put_nowait(f"[ERROR] {exc}\n")
        return

    _log.info(f"启动服务子进程: {os.path.basename(python)} main.py")
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8:replace"
    env["PYTHONUTF8"]       = "1"
    _server_proc = subprocess.Popen(
        [python, "-X", "utf8", "-u", script],  # -X utf8: 强制UTF-8; -u: 无缓冲输出
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        creationflags=_NO_WINDOW,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=_work_dir(),
        env=env,
    )
    # 持续读取输出 → 日志队列
    for line in _server_proc.stdout:
        _log_q.put_nowait(line)
    _server_proc.wait()
    _log.info(f"服务子进程已退出，返回码: {_server_proc.returncode}")

# ── 开机自启（注册表） ─────────────────────────────────────────────────────────

def _autostart_get() -> bool:
    try:
        k = winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_KEY, 0, winreg.KEY_READ)
        val, _ = winreg.QueryValueEx(k, APP_NAME)
        winreg.CloseKey(k)
        return bool(val)
    except Exception:
        return False


def _autostart_set(enable: bool) -> None:
    try:
        k = winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_KEY, 0, winreg.KEY_SET_VALUE)
        if enable:
            exe = sys.executable if getattr(sys, "frozen", False) else os.path.abspath(__file__)
            winreg.SetValueEx(k, APP_NAME, 0, winreg.REG_SZ, f'"{exe}"')
        else:
            try:
                winreg.DeleteValue(k, APP_NAME)
            except FileNotFoundError:
                pass
        winreg.CloseKey(k)
        _log.info("开机自启已%s" % ("开启" if enable else "关闭"))
    except Exception as exc:
        _log.warning(f"注册表操作失败: {exc}")


# ── 主窗口 ────────────────────────────────────────────────────────────────────

class MainWindow:
    # Catppuccin Mocha 风格配色
    BG     = "#0f0f17"
    PANEL  = "#1a1a27"
    BAR    = "#12121c"
    ACCENT = "#7c3aed"
    LIGHT  = "#a78bfa"
    FG     = "#cdd6f4"
    MUTED  = "#585b70"
    GREEN  = "#a6e3a1"
    YELLOW = "#f9e2af"
    RED    = "#f38ba8"

    def __init__(self, quit_cb) -> None:
        self._quit_cb    = quit_cb
        self._server_up  = False

        self.root = tk.Tk()
        self.root.title(APP_NAME)
        self.root.geometry("800x560")
        self.root.minsize(640, 430)
        self.root.configure(bg=self.BG)
        self.root.protocol("WM_DELETE_WINDOW", self._hide)

        try:
            self.root.iconbitmap(ICO_PATH)
        except Exception:
            pass

        self._build_ui()
        self._poll_logs()

    # ── UI ────────────────────────────────────────────────────────────────────

    def _build_ui(self) -> None:
        # ── 顶部标题栏 ──
        top = tk.Frame(self.root, bg=self.BAR)
        top.pack(fill=tk.X)
        tk.Frame(top, bg=self.ACCENT, width=4).pack(side=tk.LEFT, fill=tk.Y)
        tk.Label(
            top, text=f"  {APP_NAME}", bg=self.BAR, fg=self.FG,
            font=("Segoe UI", 12, "bold"), pady=11
        ).pack(side=tk.LEFT)

        for label, cmd in [
            ("打开监控面板", self._open_panel),
            ("打开采集工具", self._open_collector),
        ]:
            btn = tk.Button(
                top, text=label, command=cmd,
                bg="#1e1e2e", fg=self.LIGHT, relief=tk.FLAT,
                font=("Segoe UI", 9), padx=12, pady=7,
                cursor="hand2", activebackground=self.ACCENT,
                activeforeground="#fff", bd=0,
            )
            btn.pack(side=tk.RIGHT, padx=4, pady=4)

        # ── 选项栏 ──
        opts = tk.Frame(self.root, bg=self.PANEL, pady=1)
        opts.pack(fill=tk.X)

        self._auto_var = tk.BooleanVar(value=_autostart_get())
        tk.Checkbutton(
            opts, text="  开机自动启动",
            variable=self._auto_var,
            command=lambda: _autostart_set(self._auto_var.get()),
            bg=self.PANEL, fg="#a6adc8", selectcolor=self.BAR,
            activebackground=self.PANEL, font=("Segoe UI", 9),
            padx=12, pady=7, cursor="hand2",
        ).pack(side=tk.LEFT)

        # 状态指示灯
        sf = tk.Frame(opts, bg=self.PANEL)
        sf.pack(side=tk.LEFT, padx=8)
        self._dot = tk.Label(sf, text="●", fg="#45475a", bg=self.PANEL, font=("Segoe UI", 12))
        self._dot.pack(side=tk.LEFT)
        self._status_lbl = tk.Label(
            sf, text="  服务启动中…", fg=self.MUTED, bg=self.PANEL, font=("Segoe UI", 9)
        )
        self._status_lbl.pack(side=tk.LEFT)

        # ── 日志标题栏 ──
        lh = tk.Frame(self.root, bg=self.BG)
        lh.pack(fill=tk.X)
        tk.Label(lh, text="  运行日志", bg=self.BG, fg=self.MUTED,
                 font=("Segoe UI", 8), pady=5).pack(side=tk.LEFT)
        tk.Button(
            lh, text="清空日志", command=self._clear_log,
            bg=self.BG, fg="#45475a", relief=tk.FLAT,
            font=("Segoe UI", 8), padx=8, cursor="hand2",
            activebackground=self.PANEL
        ).pack(side=tk.RIGHT, padx=8)

        # ── 日志文本框 ──
        lw = tk.Frame(self.root, bg=self.BG)
        lw.pack(fill=tk.BOTH, expand=True)

        self._log_txt = tk.Text(
            lw, bg="#0a0a12", fg="#6c7086",
            font=("Consolas", 9), wrap=tk.WORD,
            state=tk.DISABLED, relief=tk.FLAT,
            padx=10, pady=6, insertbackground=self.FG,
        )
        sb = tk.Scrollbar(
            lw, command=self._log_txt.yview,
            bg=self.PANEL, troughcolor=self.BG, relief=tk.FLAT, width=8
        )
        self._log_txt.configure(yscrollcommand=sb.set)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        self._log_txt.pack(fill=tk.BOTH, expand=True)

        # 颜色标签
        self._log_txt.tag_configure("access",  foreground="#45475a")
        self._log_txt.tag_configure("info",    foreground="#6c7086")
        self._log_txt.tag_configure("startup", foreground=self.LIGHT)
        self._log_txt.tag_configure("warn",    foreground=self.YELLOW)
        self._log_txt.tag_configure("error",   foreground=self.RED)

        # ── 底部状态栏 ──
        foot = tk.Frame(self.root, bg=self.BAR, pady=3)
        foot.pack(fill=tk.X)
        tk.Label(
            foot, text=f"  端口 {PORT}  |  LAN http://{_lan_ip()}:{PORT}" + (f"  |  Tailscale http://{ts}:{PORT}" if (ts := _tailscale_ip()) else ""),
            bg=self.BAR, fg=self.MUTED, font=("Segoe UI", 8)
        ).pack(side=tk.LEFT)
        tk.Label(
            foot, text="关闭窗口后程序最小化至系统托盘  ",
            bg=self.BAR, fg="#313244", font=("Segoe UI", 8)
        ).pack(side=tk.RIGHT)

    # ── 日志轮询 ──────────────────────────────────────────────────────────────

    def _classify(self, line: str) -> str:
        ll = line.lower()
        if any(k in ll for k in ("error", "traceback", "exception", "critical")):
            return "error"
        if "warn" in ll:
            return "warn"
        if any(k in ll for k in ("started", "running", "uvicorn", "startup", "启动", "运行")):
            return "startup"
        if any(k in ll for k in ("200", "get /", "post /", "put /", "delete /")):
            return "access"
        return "info"

    def _poll_logs(self) -> None:
        changed = False
        try:
            while True:
                line = _log_q.get_nowait()
                self._log_txt.configure(state=tk.NORMAL)
                self._log_txt.insert(tk.END, line, self._classify(line))
                self._log_txt.configure(state=tk.DISABLED)
                changed = True
                if not self._server_up and any(
                    k in line.lower() for k in ("started", "running", "application startup")
                ):
                    self._server_up = True
                    self._dot.configure(fg=self.GREEN)
                    ts_ip = _tailscale_ip()
                    status_text = f"  服务运行中  http://{_lan_ip()}:{PORT}"
                    if ts_ip:
                        status_text += f"  |  Tailscale  http://{ts_ip}:{PORT}"
                    self._status_lbl.configure(text=status_text, fg="#a6e3a1")
        except queue.Empty:
            pass
        if changed:
            self._log_txt.see(tk.END)
        self.root.after(200, self._poll_logs)

    def _clear_log(self) -> None:
        self._log_txt.configure(state=tk.NORMAL)
        self._log_txt.delete("1.0", tk.END)
        self._log_txt.configure(state=tk.DISABLED)

    # ── 动作 ──────────────────────────────────────────────────────────────────

    def _open_panel(self) -> None:
        ts = _tailscale_ip()
        url = f"http://{ts}:{PORT}/monitor" if ts else f"http://{_lan_ip()}:{PORT}/monitor"
        webbrowser.open(url)

    def _open_collector(self) -> None:
        """独立进程启动采集工具，无窗口闪烁"""
        try:
            python = _find_python()
            script = _find_script("水印样本采集工具.py")
        except FileNotFoundError as exc:
            _log.warning(str(exc))
            return
        subprocess.Popen(
            [python, script],
            creationflags=_NO_WINDOW,
            cwd=_work_dir(),
        )
        _log.info("已启动采集工具")

    def _hide(self) -> None:
        self.root.withdraw()

    def show(self) -> None:
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()


# ── 系统托盘 ──────────────────────────────────────────────────────────────────

class TrayIcon:
    def __init__(self, win: MainWindow, quit_cb) -> None:
        self._win     = win
        self._quit_cb = quit_cb

        img = Image.open(ICO_PATH).resize((64, 64), Image.LANCZOS)
        menu = pystray.Menu(
            pystray.MenuItem("显示主界面",   self._show, default=True),
            pystray.MenuItem("打开监控面板", self._open_panel),
            pystray.MenuItem("打开采集工具", self._open_collector),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("退出",         self._quit),
        )
        self._icon = pystray.Icon(APP_NAME, img, APP_NAME, menu)

    def _show(self, icon=None, item=None) -> None:
        self._win.root.after(0, self._win.show)

    def _open_panel(self, icon=None, item=None) -> None:
        ts = _tailscale_ip()
        url = f"http://{ts}:{PORT}/monitor" if ts else f"http://{_lan_ip()}:{PORT}/monitor"
        webbrowser.open(url)

    def _open_collector(self, icon=None, item=None) -> None:
        self._win.root.after(0, self._win._open_collector)

    def _quit(self, icon=None, item=None) -> None:
        self._icon.stop()
        self._win.root.after(0, self._quit_cb)

    def run_async(self) -> None:
        threading.Thread(target=self._icon.run, daemon=True, name="tray").start()


# ── 主入口 ────────────────────────────────────────────────────────────────────

def main() -> None:
    _setup_logging()

    # 后台守护线程：启动 main.py 子进程，管道接收日志
    threading.Thread(target=_spawn_server, daemon=True, name="server").start()

    def _quit():
        if _server_proc and _server_proc.poll() is None:
            _server_proc.terminate()
        os._exit(0)

    win  = MainWindow(quit_cb=_quit)
    tray = TrayIcon(win, quit_cb=_quit)
    tray.run_async()

    # 首次静默启动：不弹主窗口，直接进托盘
    win.root.withdraw()
    win.root.mainloop()


if __name__ == "__main__":
    main()
