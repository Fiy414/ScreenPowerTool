# -*- coding: utf-8 -*-
"""屏幕电源助手 (ScreenPowerTool) —— 轻量常驻托盘小工具

功能：一键熄屏 / 锁屏并熄屏 / 自定义全局热键 / 空闲自动熄屏 / 定时关机·重启·睡眠
依赖：零第三方库 —— 界面用 Python 自带的 tkinter，托盘/热键/熄屏/空闲检测全部 ctypes 直调 Win32

设计要点（轻量）：
  * 热键用 Windows 原生 RegisterHotKey（GetMessage 阻塞等待，0% CPU），不用低级键盘钩子
  * 空闲检测由 Event.wait(timeout) 驱动，最长 20 秒才醒一次；未开启时 20 秒空等
  * 关机/重启交给系统 shutdown.exe 自行计时；睡眠才用一条 Timer 线程
  * 配置改动即时生效并自动落盘到程序同目录 config.json
"""
from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
import json
import os
import queue
import re
import socket
import subprocess
import sys
import threading
import time

try:                       # 与源码同目录；打包后由 PyInstaller 一起收进 exe
    from icon_data import ICO_SIZE, ICO_B64
except Exception:          # 没有图标数据也能跑，只是托盘用系统默认图标
    ICO_SIZE, ICO_B64 = 0, ""
try:
    from license_text import LICENSE_TEXT
except Exception:
    LICENSE_TEXT = "Apache License 2.0\n\nCopyright 2026 Fiy"

APP_NAME = "屏幕电源助手"
APP_ID = "ScreenPowerTool"
APP_VERSION = "1.0.0"
CREATOR = "Fiy"
UPDATE_REPO = "Fiy414/ScreenPowerTool"      # GitHub 仓库（用户名/仓库名）
REPO_URL = f"https://github.com/{UPDATE_REPO}"

IS_WINDOWS = os.name == "nt"

# ---------- 尽早声明 DPI 感知：高分屏下字体不发虚 ----------
if IS_WINDOWS:
    try:
        ctypes.WinDLL("shcore").SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.WinDLL("user32").SetProcessDPIAware()
        except Exception:
            pass

if IS_WINDOWS:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    shell32 = ctypes.WinDLL("shell32")
    powrprof = ctypes.WinDLL("powrprof")
else:  # 仅方便在非 Windows 上做纯逻辑测试
    user32 = kernel32 = shell32 = powrprof = None


# =====================================================================
#  路径 / 配置
# =====================================================================
def _appdata_dir() -> str:
    return os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), APP_ID)


def _resolve_data_dir() -> str:
    env = os.environ.get("SPTOOL_HOME")
    if env:
        cands = [env]
    elif getattr(sys, "frozen", False):
        cands = [os.path.dirname(os.path.abspath(sys.executable))]
    else:
        cands = [os.path.dirname(os.path.abspath(__file__))]
    cands.append(_appdata_dir())
    for d in cands:
        try:
            os.makedirs(d, exist_ok=True)
            probe = os.path.join(d, ".write_probe")
            with open(probe, "w", encoding="utf-8") as fh:
                fh.write("")
            os.remove(probe)
            return d
        except OSError:
            continue
    return os.getcwd()


DATA_DIR = _resolve_data_dir()
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
PENDING_PATH = os.path.join(DATA_DIR, "pending.json")


def log_callback_error(exc_type, exc, tb) -> None:
    """界面回调里没被接住的异常 → 记到数据目录 error.log，方便排查（平时不产生文件）。"""
    try:
        import traceback
        path = os.path.join(DATA_DIR, "error.log")
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(time.strftime("[%Y-%m-%d %H:%M:%S] ") + "".join(traceback.format_exception(exc_type, exc, tb)))
    except Exception:
        pass


DEFAULT_CONFIG = {
    "version": 1,
    "hotkey_blank": "Ctrl+Alt+F9",
    "hotkey_blank_lock": "",
    "hotkey_cancel": "",
    "idle_blank_min": 0,
    "autostart": False,
}

HK_ACTIONS = ("blank", "blank_lock", "cancel")
HK_KEY = {"blank": "hotkey_blank", "blank_lock": "hotkey_blank_lock", "cancel": "hotkey_cancel"}
ACTION_LABEL = {"blank": "熄屏", "blank_lock": "熄屏并锁屏", "cancel": "取消定时"}
TIMER_LABEL = {"shutdown": "关机", "restart": "重启", "sleep": "睡眠"}


def _atomic_write_json(path: str, data) -> bool:
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp, path)
        return True
    except OSError:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        return False


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if isinstance(raw, dict):
            for k in DEFAULT_CONFIG:
                if k in raw:
                    cfg[k] = raw[k]
    except Exception:
        pass
    try:
        cfg["idle_blank_min"] = max(0, int(cfg.get("idle_blank_min") or 0))
    except Exception:
        cfg["idle_blank_min"] = 0
    for k in ("hotkey_blank", "hotkey_blank_lock", "hotkey_cancel"):
        if not isinstance(cfg.get(k), str):
            cfg[k] = ""
    return cfg


def save_config(cfg: dict) -> bool:
    return _atomic_write_json(CONFIG_PATH, cfg)


# =====================================================================
#  Win32：熄屏 / 锁屏 / 空闲 / 全屏检测
# =====================================================================
_HWND_BROADCAST = 0xFFFF
_WM_SYSCOMMAND = 0x0112
_SC_MONITORPOWER = 0xF170
_SMTO_ABORTIFHUNG = 0x0002

if IS_WINDOWS:
    user32.SendMessageTimeoutW.argtypes = [
        wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
        wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t),
    ]
    user32.SendMessageTimeoutW.restype = ctypes.c_ssize_t
    user32.LockWorkStation.restype = wintypes.BOOL
    shell32.SHQueryUserNotificationState.argtypes = [ctypes.POINTER(ctypes.c_int)]
    shell32.SHQueryUserNotificationState.restype = ctypes.c_long
    powrprof.SetSuspendState.argtypes = [wintypes.BOOLEAN, wintypes.BOOLEAN, wintypes.BOOLEAN]
    powrprof.SetSuspendState.restype = wintypes.BOOLEAN


def blank_display() -> bool:
    """让所有顶层窗口进入显示器节能态（DPMS 关屏）。主机、下载、渲染照常运行。"""
    if not IS_WINDOWS:
        return False
    result = ctypes.c_size_t(0)
    try:
        user32.SendMessageTimeoutW(
            _HWND_BROADCAST, _WM_SYSCOMMAND, _SC_MONITORPOWER, 2,
            _SMTO_ABORTIFHUNG, 800, ctypes.byref(result),
        )
        return True
    except Exception:
        return False


def lock_screen() -> bool:
    if not IS_WINDOWS:
        return False
    try:
        return bool(user32.LockWorkStation())
    except Exception:
        return False


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


def idle_seconds() -> float:
    if not IS_WINDOWS:
        return 0.0
    try:
        lii = _LASTINPUTINFO(ctypes.sizeof(_LASTINPUTINFO), 0)
        if not user32.GetLastInputInfo(ctypes.byref(lii)):
            return 0.0
        tick = kernel32.GetTickCount() & 0xFFFFFFFF
        return ((tick - lii.dwTime) & 0xFFFFFFFF) / 1000.0
    except Exception:
        return 0.0


def is_fullscreen_busy() -> bool:
    """全屏看视频 / 打游戏 / 演示模式时返回 True，用于跳过自动熄屏。"""
    if not IS_WINDOWS:
        return False
    try:
        state = ctypes.c_int(0)
        hr = shell32.SHQueryUserNotificationState(ctypes.byref(state))
        return hr == 0 and state.value in (2, 3, 4)  # BUSY / D3D 全屏 / 演示
    except Exception:
        return False


# =====================================================================
#  Win32：开机自启（仅 HKCU Run 一项，不写别处）
# =====================================================================
_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_RUN_VALUE = "ScreenPowerTool"


def _autostart_command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" --minimized'
    py = sys.executable
    pyw = os.path.join(os.path.dirname(py), "pythonw.exe")
    if os.path.exists(pyw):
        py = pyw
    return f'"{py}" "{os.path.abspath(__file__)}" --minimized'


def autostart_enabled() -> bool:
    if not IS_WINDOWS:
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, _RUN_VALUE)
            return bool(val)
    except OSError:
        return False


def set_autostart(enabled: bool) -> bool:
    if not IS_WINDOWS:
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                winreg.SetValueEx(key, _RUN_VALUE, 0, winreg.REG_SZ, _autostart_command())
            else:
                try:
                    winreg.DeleteValue(key, _RUN_VALUE)
                except FileNotFoundError:
                    pass
        return True
    except OSError:
        return False


# =====================================================================
#  全局热键：文本解析 + RegisterHotKey 管理线程
# =====================================================================
MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_WIN = 0x0001, 0x0002, 0x0004, 0x0008
MOD_NOREPEAT = 0x4000
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
PM_NOREMOVE = 0x0000

KEY_NAMES = {
    "Space": 0x20, "Esc": 0x1B, "Tab": 0x09, "Backspace": 0x08, "Enter": 0x0D,
    "Insert": 0x2D, "Delete": 0x2E, "Home": 0x24, "End": 0x23,
    "PageUp": 0x21, "PageDown": 0x22, "PrintScreen": 0x2C, "Pause": 0x13,
    "Up": 0x26, "Down": 0x28, "Left": 0x25, "Right": 0x27,
    "VolumeMute": 0xAD, "VolumeDown": 0xAE, "VolumeUp": 0xAF,
    "MediaPrev": 0xB1, "MediaNext": 0xB0, "MediaStop": 0xB2, "MediaPlay": 0xB3,
    "`": 0xC0, "-": 0xBD, "=": 0xBB, "[": 0xDB, "]": 0xDD, "\\": 0xDC,
    ";": 0xBA, "'": 0xDE, ",": 0xBC, ".": 0xBE, "/": 0xBF,
}
for _i in range(1, 25):
    KEY_NAMES[f"F{_i}"] = 0x6F + _i
for _c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
    KEY_NAMES[_c] = ord(_c)
for _c in "0123456789":
    KEY_NAMES[_c] = ord(_c)

VK_TO_NAME = {vk: name for name, vk in KEY_NAMES.items()}
_NAME_LOOKUP = {name.lower(): (name, vk) for name, vk in KEY_NAMES.items()}
_MOD_LOOKUP = {
    "ctrl": MOD_CONTROL, "control": MOD_CONTROL,
    "alt": MOD_ALT, "shift": MOD_SHIFT, "win": MOD_WIN, "super": MOD_WIN,
}


def format_hotkey(mods: int, vk: int) -> str:
    parts = []
    if mods & MOD_CONTROL:
        parts.append("Ctrl")
    if mods & MOD_ALT:
        parts.append("Alt")
    if mods & MOD_SHIFT:
        parts.append("Shift")
    if mods & MOD_WIN:
        parts.append("Win")
    parts.append(VK_TO_NAME.get(vk, f"0x{vk:02X}"))
    return "+".join(parts)


def parse_hotkey(text: str):
    """把 'Ctrl+Alt+F12' 解析为 (mods, vk)；空文本返回 None；非法抛 ValueError（中文原因）。"""
    raw = (text or "").strip()
    if not raw:
        return None
    tokens = [t for t in re.split(r"\s*\+\s*", raw) if t]
    if not tokens:
        return None
    mods = 0
    vk = None
    for tok in tokens:
        low = tok.lower()
        if low in _MOD_LOOKUP:
            mods |= _MOD_LOOKUP[low]
            continue
        hit = _NAME_LOOKUP.get(low)
        if hit is None:
            raise ValueError(f"不认识「{tok}」")
        if vk is not None:
            raise ValueError("只能设置一个主键")
        vk = hit[1]
    if vk is None:
        raise ValueError("缺少主键，如 F12、A、PrintScreen")
    if not (mods & (MOD_CONTROL | MOD_ALT | MOD_WIN)):
        raise ValueError("至少要有 Ctrl / Alt / Win 之一")
    return mods, vk


def held_modifiers() -> int:
    """录音时读取当前按住的修饰键（用 GetAsyncKeyState，比 Tk 的 state 位可靠）。"""
    if not IS_WINDOWS:
        return 0
    mods = 0
    if user32.GetAsyncKeyState(0x11) & 0x8000:
        mods |= MOD_CONTROL
    if user32.GetAsyncKeyState(0x12) & 0x8000:
        mods |= MOD_ALT
    if user32.GetAsyncKeyState(0x10) & 0x8000:
        mods |= MOD_SHIFT
    if (user32.GetAsyncKeyState(0x5B) | user32.GetAsyncKeyState(0x5C)) & 0x8000:
        mods |= MOD_WIN
    return mods


if IS_WINDOWS:
    user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
    user32.RegisterHotKey.restype = wintypes.BOOL
    user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    user32.GetMessageW.restype = ctypes.c_int
    user32.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT]
    user32.PeekMessageW.restype = wintypes.BOOL
    user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostThreadMessageW.restype = wintypes.BOOL


class HotkeyManager(threading.Thread):
    """在一个专属线程里注册并等待 WM_HOTKEY；线程阻塞在 GetMessage，空闲 0 CPU。"""

    def __init__(self, bindings, on_trigger):
        super().__init__(name="hotkey-loop", daemon=True)
        self._bindings = dict(bindings)          # action -> (mods, vk)
        self._on_trigger = on_trigger
        self.results = {}                         # action -> None 成功 / 错误码
        self._ready = threading.Event()
        self._tid = None
        self._id_to_action = {}

    def wait_ready(self, timeout: float = 2.0) -> None:
        self._ready.wait(timeout)

    def run(self) -> None:
        if not IS_WINDOWS:
            self._ready.set()
            return
        try:
            self._tid = kernel32.GetCurrentThreadId()
            msg = wintypes.MSG()
            user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_NOREMOVE)  # 先建立消息队列
            hid = 1
            for action, (mods, vk) in self._bindings.items():
                ok = user32.RegisterHotKey(None, hid, mods | MOD_NOREPEAT, vk)
                if ok:
                    self.results[action] = None
                    self._id_to_action[hid] = action
                else:
                    self.results[action] = ctypes.get_last_error() or -1
                hid += 1
        finally:
            self._ready.set()
        while True:
            r = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if r <= 0:  # 0 = WM_QUIT，-1 = 出错
                break
            if msg.message == WM_HOTKEY:
                action = self._id_to_action.get(int(msg.wParam))
                if action:
                    try:
                        self._on_trigger(action)
                    except Exception:
                        pass

    def stop(self) -> None:
        if not IS_WINDOWS or not self._tid:
            return
        try:
            user32.PostThreadMessageW(self._tid, WM_QUIT, 0, 0)
        except Exception:
            pass
        if self.is_alive():
            self.join(timeout=1.0)


# =====================================================================
#  控制器：熄屏 / 空闲循环 / 定时 / 热键 / 持久化
# =====================================================================
_NO_WINDOW = 0x08000000 if IS_WINDOWS else 0


class Controller:
    def __init__(self):
        self.cfg = load_config()
        self._lock = threading.RLock()
        self.armed = None                 # {"action": "shutdown|restart|sleep", "deadline": epoch}
        self._sleep_timer = None
        self._hk = None
        self.hk_errors = {}               # action -> 错误码（注册失败）
        self._stop = threading.Event()
        self._idle_wake = threading.Event()
        self._idle_blanked = False
        self._listeners = []
        self.show_window = lambda: None
        self.request_quit = lambda: None
        self.armed = self._load_pending()

    # ---------- 监听器（UI / 托盘刷新） ----------
    def add_listener(self, fn) -> None:
        self._listeners.append(fn)

    def _notify(self) -> None:
        for fn in list(self._listeners):
            try:
                fn()
            except Exception:
                pass

    # ---------- 启动 / 退出 ----------
    def start(self) -> None:
        self._stop.clear()
        threading.Thread(target=self._idle_loop, name="idle-watch", daemon=True).start()
        # 上次退出时有「睡眠」计划 → 按剩余时间续上（关机/重启由系统自己记着）
        if self.armed and self.armed.get("action") == "sleep":
            remain = self.armed["deadline"] - time.time()
            if remain > 0:
                self._start_sleep_timer(remain)
            else:
                self.armed = None
                self._save_pending()
        texts = {a: self.cfg.get(HK_KEY[a], "") for a in HK_ACTIONS}
        self.register_from_text(texts)

    def shutdown(self) -> None:
        self._stop.set()
        self._idle_wake.set()
        if self._hk:
            self._hk.stop()
            self._hk = None
        if self._sleep_timer:
            self._sleep_timer.cancel()
            self._sleep_timer = None

    # ---------- 熄屏 ----------
    def blank(self, lock: bool = False, delay: float = 0.0) -> None:
        """熄屏；lock=True 时先锁屏。delay 用于等按键/鼠标事件收尾（否则刚熄屏就被松开按键唤醒）。"""
        def job():
            if lock:
                lock_screen()
                time.sleep(0.35)
            blank_display()

        if delay and delay > 0:
            t = threading.Timer(delay, job)
            t.daemon = True
            t.start()
        else:
            job()

    # ---------- 热键 ----------
    def suspend_hotkeys(self) -> None:
        """录制热键期间先暂停全局热键：否则已注册过的组合（如 Ctrl+Alt+F9）会被系统直接截走，按了没反应。"""
        if self._hk:
            self._hk.stop()
            self._hk = None

    def resume_hotkeys(self) -> None:
        """按当前配置重新注册（取消录制时调用）。"""
        if self._hk:
            return
        bindings = {}
        for a in HK_ACTIONS:
            try:
                p = parse_hotkey(self.cfg.get(HK_KEY[a], ""))
            except Exception:
                p = None
            if p:
                bindings[a] = p
        self._apply_hotkeys(bindings)

    def _apply_hotkeys(self, bindings: dict) -> dict:
        if self._hk:
            self._hk.stop()
            self._hk = None
        self.hk_errors = {}
        if not bindings or not IS_WINDOWS:
            return {}
        mgr = HotkeyManager(bindings, self._on_hotkey)
        mgr.start()
        mgr.wait_ready()
        self._hk = mgr
        self.hk_errors = {a: code for a, code in mgr.results.items() if code is not None}
        return dict(self.hk_errors)

    def _on_hotkey(self, action: str) -> None:
        if action == "blank":
            self.blank(lock=False, delay=0.45)     # 留出按键松开的时间，避免熄屏后立刻被唤醒
        elif action == "blank_lock":
            self.blank(lock=True, delay=0.35)
        elif action == "cancel":
            self.cancel_timer()

    def register_from_text(self, texts: dict):
        """texts: action -> 输入框原文。返回 (是否已保存, 错误字典)。
        解析有错 → 不保存、不注册，错误为中文原因；保存成功 → 错误为注册失败的错误码。"""
        parsed = {}
        parse_errors = {}
        for action in HK_ACTIONS:
            try:
                parsed[action] = parse_hotkey(texts.get(action, ""))
            except ValueError as exc:
                parse_errors[action] = str(exc)
        if parse_errors:
            return False, parse_errors
        with self._lock:
            for action in HK_ACTIONS:
                p = parsed[action]
                self.cfg[HK_KEY[action]] = format_hotkey(*p) if p else ""
            save_config(self.cfg)
            bindings = {a: parsed[a] for a in HK_ACTIONS if parsed[a]}
            reg_errors = self._apply_hotkeys(bindings)
        self._notify()
        return True, reg_errors

    # ---------- 空闲自动熄屏 ----------
    def set_idle(self, minutes) -> None:
        try:
            minutes = max(0, int(minutes))
        except Exception:
            return
        if self.cfg.get("idle_blank_min") == minutes:
            return
        self.cfg["idle_blank_min"] = minutes
        save_config(self.cfg)
        self._idle_blanked = False
        self._idle_wake.set()
        self._notify()

    def _idle_loop(self) -> None:
        while not self._stop.is_set():
            try:
                minutes = int(self.cfg.get("idle_blank_min") or 0)
            except Exception:
                minutes = 0
            if minutes <= 0:
                self._idle_wake.wait(20.0)
                self._idle_wake.clear()
                continue
            idle = idle_seconds()
            remain = minutes * 60 - idle
            if remain <= 0:
                if self._idle_blanked:
                    self._idle_wake.wait(4.0)      # 已熄屏：低频等待，直到检测到有人操作再复位
                    self._idle_wake.clear()
                    continue
                if is_fullscreen_busy():            # 全屏看视频/打游戏：跳过，过一会儿再判断
                    self._idle_wake.wait(12.0)
                    self._idle_wake.clear()
                    continue
                self._idle_blanked = True
                blank_display()
                self._idle_wake.wait(4.0)
                self._idle_wake.clear()
                continue
            if self._idle_blanked and idle < 3:
                self._idle_blanked = False
            self._idle_wake.wait(min(max(remain, 0.5), 20.0))
            self._idle_wake.clear()

    # ---------- 定时：关机 / 重启 / 睡眠 ----------
    def _run_shutdown_cmd(self, args):
        try:
            proc = subprocess.run(
                ["shutdown"] + args, capture_output=True, timeout=8,
                creationflags=_NO_WINDOW if IS_WINDOWS else 0,
            )
        except Exception as exc:
            return 1, str(exc)
        raw = (proc.stderr or b"") + (proc.stdout or b"")
        try:
            msg = raw.decode("mbcs", errors="ignore").strip()
        except Exception:
            msg = raw.decode("utf-8", errors="ignore").strip()
        return proc.returncode, msg

    def _start_sleep_timer(self, seconds: float) -> None:
        if self._sleep_timer:
            self._sleep_timer.cancel()
        t = threading.Timer(max(1.0, float(seconds)), self._fire_sleep)
        t.daemon = True
        t.start()
        self._sleep_timer = t

    def _cancel_raw(self) -> bool:
        """撤销现有定时（系统计划 + 睡眠计时）。返回是否真的撤销了某个计划。"""
        had_armed = self.armed is not None
        had_sleep = False
        if self._sleep_timer is not None:
            self._sleep_timer.cancel()
            self._sleep_timer = None
            had_sleep = True
        rc, _ = self._run_shutdown_cmd(["/a"])
        self.armed = None
        # 之前本程序记着有定时（例如系统计划刚触发完 /a 返回 1116）也算「撤掉了」
        return had_sleep or rc == 0 or had_armed

    def arm(self, action: str, seconds: float):
        """设定定时。返回 (ok, 说明文字)。"""
        if action not in TIMER_LABEL:
            action = "shutdown"
        seconds = int(round(seconds))
        if seconds < 5:
            return False, "时间太近（至少 5 秒后）"
        if seconds > 31 * 86400:
            return False, "最长支持 31 天"
        with self._lock:
            self._cancel_raw()  # 先撤旧计划，避免系统报 1190（已存在关机计划）
            if action == "sleep":
                self._start_sleep_timer(seconds)
                self.armed = {"action": "sleep", "deadline": time.time() + seconds}
            else:
                verb = "/s" if action == "shutdown" else "/r"
                label = TIMER_LABEL[action]
                rc, msg = self._run_shutdown_cmd(
                    [verb, "/t", str(seconds), "/c", f"{APP_NAME}：已设置定时{label}，可在托盘图标中取消"]
                )
                if rc != 0:
                    self.armed = None
                    self._save_pending()
                    if rc == 1190:
                        return False, "系统里已有一个关机计划，请先点「取消定时」再重设"
                    tail = f"：{msg}" if msg else ""
                    return False, f"系统拒绝了下发（错误码 {rc}）{tail}"
                self.armed = {"action": action, "deadline": time.time() + seconds}
            self._save_pending()
        self._notify()
        return True, ""

    def cancel_timer(self) -> bool:
        with self._lock:
            had = self._cancel_raw()
            self._save_pending()
        self._notify()
        return had

    def _fire_sleep(self) -> None:
        with self._lock:
            if not self.armed or self.armed.get("action") != "sleep":
                return
            self.armed = None
            self._sleep_timer = None
            self._save_pending()
        try:
            powrprof.SetSuspendState(0, 0, 0)   # 0,0,0 = 睡眠（不休眠、不强制）
        except Exception:
            pass
        self._notify()

    # ---------- pending.json ----------
    def _load_pending(self):
        if not os.path.exists(PENDING_PATH):
            return None
        try:
            with open(PENDING_PATH, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            action = raw.get("action")
            deadline = float(raw.get("deadline") or 0)
            if action in TIMER_LABEL and deadline > time.time():
                return {"action": action, "deadline": deadline}
        except Exception:
            pass
        try:                       # 已过期 / 内容损坏 → 清掉残留文件
            os.remove(PENDING_PATH)
        except OSError:
            pass
        return None

    def _save_pending(self) -> None:
        if self.armed:
            _atomic_write_json(PENDING_PATH, self.armed)
        else:
            try:
                if os.path.exists(PENDING_PATH):
                    os.remove(PENDING_PATH)
            except OSError:
                pass


# =====================================================================
#  图标：ico 以 base64 内嵌（make_icon.py 生成），运行时释放到临时目录
# =====================================================================
def icon_file_path():
    if not ICO_B64:
        return None
    base = os.path.join(os.environ.get("TEMP") or DATA_DIR, APP_ID)
    path = os.path.join(base, "app_v" + APP_VERSION.replace(".", "") + ".ico")
    try:
        if os.path.exists(path) and os.path.getsize(path) == ICO_SIZE:
            return path
        os.makedirs(base, exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(base64.b64decode(ICO_B64))
        return path
    except Exception:
        return None


# =====================================================================
#  原生 Win32 托盘（ctypes 直调 Shell_NotifyIcon / TrackPopupMenuEx）
#  不依赖 pystray / Pillow / keyboard，整个程序只用 Python 标准库
# =====================================================================
_WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


class _WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", _WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


class _NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HANDLE),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", ctypes.c_byte * 16),
        ("hBalloonIcon", wintypes.HANDLE),
    ]


_WM_APP = 0x8000
WM_TRAY = _WM_APP + 1
_WM_COMMAND = 0x0111
_WM_DESTROY = 0x0002
_WM_CLOSE = 0x0010
_WM_NULL = 0x0000
WM_RBUTTONUP = 0x0205
WM_LBUTTONUP = 0x0202
_WM_CONTEXTMENU = 0x007B
_NIM_ADD, _NIM_MODIFY, _NIM_DELETE = 0, 1, 2
_NIF_MESSAGE, _NIF_ICON, _NIF_TIP, _NIF_INFO = 0x1, 0x2, 0x4, 0x10
_NIIF_INFO = 0x1
_MF_STRING, _MF_SEPARATOR, _MF_CHECKED, _MF_GRAYED, _MF_POPUP = 0x0, 0x800, 0x8, 0x1, 0x10
_TPM_RIGHTBUTTON, _TPM_LEFTALIGN, _TPM_BOTTOMALIGN = 0x2, 0x0, 0x20
_TPM_RETURNCMD, _TPM_NONOTIFY = 0x100, 0x80
_IMAGE_ICON, _LR_LOADFROMFILE = 1, 0x10
_WM_SETICON = 0x0080

_CMD_SHOW = 101
_CMD_BLANK = 102
_CMD_BLANK_LOCK = 103
_CMD_IDLE_BASE = 200          # 200 + i
_CMD_SHUT_BASE = 300          # 300 + i
_CMD_RESTART_BASE = 310       # 310 + i
_CMD_CANCEL = 320
_CMD_QUIT = 399

IDLE_CHOICES = (0, 3, 5, 10, 15, 30, 60)
TIMER_MINUTES = (15, 30, 60, 120)

if IS_WINDOWS:
    user32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT,
                                  ctypes.c_int, ctypes.c_int, wintypes.UINT]
    user32.LoadImageW.restype = wintypes.HANDLE
    user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.SendMessageW.restype = ctypes.c_ssize_t
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL
    user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                       ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                       wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.RegisterClassExW.argtypes = [ctypes.c_void_p]
    user32.RegisterClassExW.restype = wintypes.ATOM
    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.DefWindowProcW.restype = ctypes.c_ssize_t
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.restype = ctypes.c_ssize_t
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    user32.CreatePopupMenu.restype = wintypes.HMENU
    user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
    user32.AppendMenuW.restype = wintypes.BOOL
    user32.TrackPopupMenuEx.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int,
                                        wintypes.HWND, ctypes.c_void_p]
    user32.TrackPopupMenuEx.restype = ctypes.c_int
    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.DestroyMenu.argtypes = [wintypes.HMENU]
    user32.DestroyIcon.argtypes = [wintypes.HICON]
    user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
    user32.RegisterWindowMessageW.restype = wintypes.UINT
    user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.c_void_p]
    shell32.Shell_NotifyIconW.restype = wintypes.BOOL


class TrayIcon(threading.Thread):
    """托盘图标 + 原生弹出菜单。线程里跑一个隐藏窗口的消息循环，空闲阻塞、0 CPU。"""

    _CLASS = "ScreenPowerToolTrayWnd"

    def __init__(self, ctrl):
        super().__init__(name="tray", daemon=True)
        self.ctrl = ctrl
        self._hwnd = None
        self._hicon = None
        self._ready = threading.Event()
        self._proc = _WNDPROC(self._wndproc) if IS_WINDOWS else None
        self._taskbar_msg = 0

    # ---------- 生命周期 ----------
    def wait_ready(self, timeout: float = 2.5) -> None:
        self._ready.wait(timeout)

    def stop(self) -> None:
        if not IS_WINDOWS:
            return
        self._ready.wait(2.0)
        if self._hwnd:
            try:
                user32.PostMessageW(self._hwnd, _WM_CLOSE, 0, 0)
            except Exception:
                pass
        if self.is_alive():
            self.join(timeout=1.5)

    def _nid(self, flags: int):
        nid = _NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(_NOTIFYICONDATAW)
        nid.hWnd = self._hwnd
        nid.uID = 1
        nid.uFlags = flags
        return nid

    def _add(self) -> None:
        nid = self._nid(_NIF_MESSAGE | _NIF_ICON | _NIF_TIP)
        nid.uCallbackMessage = WM_TRAY
        nid.hIcon = self._hicon or 0
        nid.szTip = f"{APP_NAME} v{APP_VERSION}"
        shell32.Shell_NotifyIconW(_NIM_ADD, ctypes.byref(nid))

    def notify(self, text: str, title: str = APP_NAME) -> None:
        """气泡提示（托盘菜单操作失败时用）。"""
        if not (IS_WINDOWS and self._hwnd):
            return
        try:
            nid = self._nid(_NIF_INFO)
            nid.szInfo = text
            nid.szInfoTitle = title
            nid.dwInfoFlags = _NIIF_INFO
            shell32.Shell_NotifyIconW(_NIM_MODIFY, ctypes.byref(nid))
        except Exception:
            pass

    def run(self) -> None:
        if not IS_WINDOWS:
            self._ready.set()
            return
        try:
            hinst = kernel32.GetModuleHandleW(None)
            self._taskbar_msg = user32.RegisterWindowMessageW("TaskbarCreated")
            icon_path = icon_file_path() or ""
            self._hicon = user32.LoadImageW(None, icon_path, _IMAGE_ICON,
                                            user32.GetSystemMetrics(49), user32.GetSystemMetrics(50),
                                            _LR_LOADFROMFILE)
            wc = _WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
            wc.lpfnWndProc = self._proc
            wc.hInstance = hinst
            wc.lpszClassName = self._CLASS
            user32.RegisterClassExW(ctypes.byref(wc))
            self._hwnd = user32.CreateWindowExW(
                0, self._CLASS, APP_NAME, 0, 0, 0, 0, 0, None, None, hinst, None)
            if self._hwnd:
                self._add()
        except Exception:
            self._hwnd = None
        finally:
            self._ready.set()
        if not self._hwnd:
            return
        msg = wintypes.MSG()
        while True:
            r = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if r <= 0:
                break
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        try:
            nid = self._nid(0)
            shell32.Shell_NotifyIconW(_NIM_DELETE, ctypes.byref(nid))
            user32.DestroyWindow(self._hwnd)
            user32.UnregisterClassW(self._CLASS, kernel32.GetModuleHandleW(None))
            if self._hicon:
                user32.DestroyIcon(self._hicon)
        except Exception:
            pass

    # ---------- 消息处理 ----------
    def _wndproc(self, hwnd, msg, wparam, lparam):
        try:
            if msg == WM_TRAY:
                ev = int(lparam) & 0xFFFF
                if ev in (WM_RBUTTONUP, _WM_CONTEXTMENU):
                    self._popup_menu(hwnd)
                elif ev == WM_LBUTTONUP:
                    self.ctrl.show_window()
                return 0
            if msg == _WM_COMMAND:
                self._run_command(int(wparam) & 0xFFFF)
                return 0
            if self._taskbar_msg and msg == self._taskbar_msg:
                self._add()                      # 资源管理器重启后把图标补回去
                return 0
            if msg == _WM_CLOSE:
                user32.DestroyWindow(hwnd)
                return 0
            if msg == _WM_DESTROY:
                user32.PostQuitMessage(0)
                return 0
        except Exception:
            pass
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _build_menu_handle(self):
        """按当前状态拼一份弹出菜单（每次右键都重建，勾选/置灰永远是最新的）。"""
        hmenu = user32.CreatePopupMenu()
        user32.AppendMenuW(hmenu, _MF_STRING, _CMD_SHOW, "打开设置")
        user32.AppendMenuW(hmenu, _MF_SEPARATOR, 0, None)
        user32.AppendMenuW(hmenu, _MF_STRING, _CMD_BLANK, "立即熄屏")
        user32.AppendMenuW(hmenu, _MF_STRING, _CMD_BLANK_LOCK, "熄屏并锁屏")
        user32.AppendMenuW(hmenu, _MF_SEPARATOR, 0, None)

        # 空闲自动熄屏（单选）
        cur_idle = int(self.ctrl.cfg.get("idle_blank_min") or 0)
        sub_idle = user32.CreatePopupMenu()
        for i, minutes in enumerate(IDLE_CHOICES):
            flags = _MF_STRING | (_MF_CHECKED if minutes == cur_idle else 0)
            label = "关闭" if minutes == 0 else f"{minutes} 分钟"
            user32.AppendMenuW(sub_idle, flags, _CMD_IDLE_BASE + i, label)
        user32.AppendMenuW(hmenu, _MF_POPUP, sub_idle, "空闲自动熄屏")

        # 定时关机 / 重启
        sub_timer = user32.CreatePopupMenu()
        for i, minutes in enumerate(TIMER_MINUTES):
            user32.AppendMenuW(sub_timer, _MF_STRING, _CMD_SHUT_BASE + i, f"{minutes} 分钟后关机")
        for i, minutes in enumerate(TIMER_MINUTES):
            user32.AppendMenuW(sub_timer, _MF_STRING, _CMD_RESTART_BASE + i, f"{minutes} 分钟后重启")
        user32.AppendMenuW(sub_timer, _MF_SEPARATOR, 0, None)
        cancel_flags = _MF_STRING | (0 if self.ctrl.armed else _MF_GRAYED)
        user32.AppendMenuW(sub_timer, cancel_flags, _CMD_CANCEL, "取消定时")
        user32.AppendMenuW(hmenu, _MF_POPUP, sub_timer, "定时关机 / 重启")

        user32.AppendMenuW(hmenu, _MF_SEPARATOR, 0, None)
        user32.AppendMenuW(hmenu, _MF_STRING, _CMD_QUIT, "退出")
        return hmenu

    def _popup_menu(self, hwnd) -> None:
        hmenu = self._build_menu_handle()
        if not hmenu:
            return
        pt = wintypes.POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        user32.SetForegroundWindow(hwnd)
        cmd = user32.TrackPopupMenuEx(
            hmenu, _TPM_RIGHTBUTTON | _TPM_BOTTOMALIGN | _TPM_LEFTALIGN | _TPM_RETURNCMD | _TPM_NONOTIFY,
            pt.x, pt.y, hwnd, None)
        user32.PostMessageW(hwnd, _WM_NULL, 0, 0)
        user32.DestroyMenu(hmenu)
        if cmd:
            self._run_command(int(cmd))

    def _run_command(self, cmd: int) -> None:
        if cmd == _CMD_SHOW:
            self.ctrl.show_window()
        elif cmd == _CMD_BLANK:
            self.ctrl.blank(False, 0.05)
        elif cmd == _CMD_BLANK_LOCK:
            self.ctrl.blank(True, 0.05)
        elif _CMD_IDLE_BASE <= cmd < _CMD_IDLE_BASE + len(IDLE_CHOICES):
            self.ctrl.set_idle(IDLE_CHOICES[cmd - _CMD_IDLE_BASE])
        elif _CMD_SHUT_BASE <= cmd < _CMD_SHUT_BASE + len(TIMER_MINUTES):
            self._arm_from_tray("shutdown", TIMER_MINUTES[cmd - _CMD_SHUT_BASE])
        elif _CMD_RESTART_BASE <= cmd < _CMD_RESTART_BASE + len(TIMER_MINUTES):
            self._arm_from_tray("restart", TIMER_MINUTES[cmd - _CMD_RESTART_BASE])
        elif cmd == _CMD_CANCEL:
            self.ctrl.cancel_timer()
        elif cmd == _CMD_QUIT:
            self.ctrl.request_quit()

    def _arm_from_tray(self, action: str, minutes: int) -> None:
        ok, msg = self.ctrl.arm(action, minutes * 60)
        if not ok:
            self.notify(msg)


# =====================================================================
#  设置窗口（tkinter，浅色卡片 + 深色标题带）
# =====================================================================
import tkinter as tk  # noqa: E402  （仅窗口部分用到，放后面便于纯逻辑测试）
import tkinter.font as tkfont  # noqa: E402
from tkinter import messagebox  # noqa: E402

# ---- 调色板 ----
BG = "#EEF2F7"
CARD = "#FFFFFF"
BORDER = "#DCE3EE"
DIVIDER = "#EDF1F6"
TEXT = "#101B2D"
SUB = "#5A6A82"
MUTED = "#8B99AD"
ACCENT = "#2563EB"
ACCENT_H = "#1D4ED8"
ACCENT_SOFT = "#E9F0FE"
ACCENT_BORDER = "#9DBBF3"
DANGER = "#C81E1E"
DANGER_BG = "#FEF1F1"
DANGER_BD = "#F2C6C6"
OK_TEXT = "#0F7B4F"

FONT = "Microsoft YaHei UI"
WIN_W = 640


def fnt(size: int, bold: bool = False):
    return (FONT, -size, "bold") if bold else (FONT, -size)


# (常态底色, 悬停底色, 文字色, 边框色)
_BTN = {
    "primary":   ("#2563EB", "#1D4ED8", "#FFFFFF", "#2563EB"),
    "secondary": ("#FFFFFF", "#F1F5FA", "#1B2A3F", "#CFD9E6"),
    "danger":    (DANGER_BG, "#FBE1E1", DANGER, DANGER_BD),
    "chip":      ("#F1F5FA", "#E5ECF6", "#3B4C63", "#E2E9F2"),
    "chip_on":   (ACCENT_SOFT, ACCENT_SOFT, ACCENT_H, ACCENT_BORDER),
}


_FONT_OBJS = {}


def _font_obj(spec):
    key = spec if isinstance(spec, str) else tuple(spec)
    obj = _FONT_OBJS.get(key)
    if obj is None:
        obj = tkfont.Font(font=spec)
        _FONT_OBJS[key] = obj
    return obj


class FlatButton(tk.Canvas):
    """单控件自绘按钮：整个按钮就是一个 Canvas（没有 Frame+Label 嵌套）。

    之前用 Frame + Label 两层时，鼠标一停留就触发两层互相 Enter/Leave，
    界面会不停抖动、选项乱闪、点击失效；单 Canvas 只有 1 个原生窗口，
    没有父子交叉事件，再配合「颜色没变就不重绘」的缓存，彻底杜绝抖动。
    """

    def __init__(self, parent, text, command=None, kind="secondary", width=None,
                 height=32, font=None, bg=CARD, pad_x=10):
        self._kind = kind
        self._cmd = command
        self._enabled = True
        self._hover = False
        self._cur = None
        self._font = font or fnt(13)
        h = int(height)
        w = int(width) if width is not None else self._measure(text, pad_x)
        try:
            parent_bg = parent.cget("bg")
        except Exception:
            parent_bg = bg
        super().__init__(parent, width=w, height=h, bg=parent_bg, bd=0,
                         highlightthickness=0, cursor="hand2", takefocus=0)
        b = _BTN[kind]
        self._rect = self.create_rectangle(0, 0, w - 1, h - 1, fill=b[0], outline=b[3], width=1)
        self._txt = self.create_text(w / 2.0, h / 2.0, text=text, fill=b[2], font=self._font)
        self._apply(b[0], b[2], b[3])
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<Button-1>", self._on_click)

    def _measure(self, text, pad_x):
        try:
            tw = _font_obj(self._font).measure(text)
        except Exception:
            tw = 9 * len(str(text))
        return int(tw + 2 * (pad_x if pad_x is not None else 10) + 2)

    def _apply(self, bg, fg, border):
        """颜色不变就直接跳过，不触发任何重绘。"""
        cur = (bg, fg, border)
        if self._cur == cur:
            return
        self._cur = cur
        self.itemconfigure(self._rect, fill=bg, outline=border)
        self.itemconfigure(self._txt, fill=fg)

    def _paint(self, bg, fg, border):     # 兼容外部直接调用
        self._apply(bg, fg, border)

    def _on_enter(self, event=None):
        if event is not None and getattr(event, "detail", "") in ("NotifyInferior",):
            return
        if not self._enabled or self._hover:
            return
        self._hover = True
        b = _BTN[self._kind]
        self._apply(b[1], b[2], b[3])

    def _on_leave(self, event=None):
        if event is not None and getattr(event, "detail", "") in ("NotifyInferior", "NotifyVirtual"):
            return
        if not self._hover:
            return
        self._hover = False
        b = _BTN[self._kind]
        self._apply(b[0], b[2], b[3])

    def _on_click(self, _event=None):
        if self._enabled and self._cmd:
            self._cmd()

    def set_kind(self, kind: str) -> None:
        if kind == self._kind:
            return
        self._kind = kind
        b = _BTN[kind]
        self._apply(b[1] if self._hover and self._enabled else b[0], b[2], b[3])

    def set_text(self, text: str) -> None:
        self.itemconfigure(self._txt, text=text)

    def text(self) -> str:
        return str(self.itemcget(self._txt, "text"))


class ChipRow(tk.Frame):
    """单选标签组（药丸样式）。options = [(显示文字, 值), ...]"""

    def __init__(self, parent, options, value=None, command=None, height=28, bg=CARD):
        super().__init__(parent, bg=bg)
        self._cmd = command
        self._chips = []
        self.value = value
        for i, (label, val) in enumerate(options):
            b = FlatButton(self, label, kind="chip", height=height, font=fnt(12), bg=bg, pad_x=10)
            b.pack(side="left", padx=(0 if i == 0 else 6, 0))
            b._cmd = (lambda v=val: self._select(v))
            self._chips.append((val, b))
        self.set(value)

    def _select(self, val) -> None:
        changed = val != self.value
        self.set(val)
        if changed and self._cmd:
            self._cmd(val)

    def set(self, val) -> None:
        self.value = val
        for v, b in self._chips:
            b.set_kind("chip_on" if v == val else "chip")


class Toggle(tk.Canvas):
    """自绘开关（44×24 药丸 + 圆滑块）。"""

    def __init__(self, parent, value=False, command=None, bg=CARD):
        super().__init__(parent, width=44, height=24, bg=bg, highlightthickness=0, cursor="hand2")
        self._cmd = command
        self._on = bool(value)
        self._track = self.create_line(14, 12, 30, 12, width=20, capstyle="round", fill="#CBD5E1")
        self._knob = self.create_oval(4, 4, 20, 20, fill="#FFFFFF", outline="#D7DFEA")
        self.bind("<Button-1>", self._click)
        self._paint()

    def _paint(self) -> None:
        self.itemconfigure(self._track, fill=ACCENT if self._on else "#CBD5E1")
        if self._on:
            self.coords(self._knob, 24, 4, 40, 20)
            self.itemconfigure(self._knob, outline=ACCENT)
        else:
            self.coords(self._knob, 4, 4, 20, 20)
            self.itemconfigure(self._knob, outline="#D7DFEA")

    def _click(self, _=None) -> None:
        self._on = not self._on
        self._paint()
        if self._cmd:
            self._cmd(self._on)

    def set(self, val) -> None:
        self._on = bool(val)
        self._paint()


def make_entry(parent, var, width=10, justify="left", font=None, bg="#F7F9FC"):
    return tk.Entry(
        parent, textvariable=var, width=width, justify=justify, relief="flat", bd=0,
        bg=bg, fg=TEXT, insertbackground=TEXT, font=font or fnt(14),
        highlightthickness=1, highlightbackground=BORDER, highlightcolor=ACCENT,
        selectbackground=ACCENT_SOFT, selectforeground=TEXT,
    )


def parse_clock(text: str):
    """'23:30' / '23:30:15' -> 当天秒数；非法返回 None。"""
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{1,2})(?::(\d{1,2}))?\s*", text or "")
    if not m:
        return None
    h, mi, s = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)
    if not (0 <= h <= 23 and 0 <= mi <= 59 and 0 <= s <= 59):
        return None
    return h * 3600 + mi * 60 + s


# =====================================================================
#  关于 / 检查更新（GitHub Releases，仅点击时才联网）
# =====================================================================
def parse_ver(text: str):
    """'v1.2.3' -> (1, 2, 3)；解析不出返回 ()。"""
    m = re.search(r"(\d+(?:\.\d+){0,3})", str(text or "").strip())
    if not m:
        return ()
    parts = [int(x) for x in m.group(1).split(".")]
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def is_newer(remote: str, local: str) -> bool:
    r, l = parse_ver(remote), parse_ver(local)
    return bool(r) and bool(l) and r > l


def fetch_latest_release(timeout: float = 8.0) -> dict:
    """查 GitHub 最新 Release。返回 {ok, version, url, notes, error, no_release}。"""
    import urllib.error
    import urllib.request

    api = f"https://api.github.com/repos/{UPDATE_REPO}/releases/latest"
    req = urllib.request.Request(api, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": f"{APP_ID}/{APP_VERSION}",
        "Cache-Control": "no-cache",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return {"ok": False, "no_release": True,
                    "error": f"仓库 {UPDATE_REPO} 还没有发布版本（或仓库尚未公开）"}
        return {"ok": False, "error": f"GitHub 返回 HTTP {e.code}"}
    except Exception as e:
        return {"ok": False, "error": f"网络不可用或访问 GitHub 超时（{type(e).__name__}）"}
    tag = str(data.get("tag_name") or data.get("name") or "").strip()
    return {
        "ok": True,
        "version": tag.lstrip("vV"),
        "url": str(data.get("html_url") or f"{REPO_URL}/releases"),
        "notes": str(data.get("body") or "").strip(),
    }


class SettingsUI:
    def __init__(self, ctrl: Controller, root: tk.Tk):
        self.ctrl = ctrl
        self.root = root
        self._queue = queue.Queue()
        self._visible = False
        self._recording = None
        self._record_backup = ""
        self._hk_after = None
        self.poll_ms_visible = 500     # 窗口可见时的轮询间隔（刷新倒计时用，一秒两跳足够顺眼）
        self.poll_ms_hidden = 1500     # 藏在托盘时的轮询间隔（只等跨线程事件）
        self._build()
        self._sync_from_cfg()
        self.root.after(250, self._poll)      # 唯一的一条轮询链（main 里不要再重复 after）

    # ------------------------------ 构建 ------------------------------
    def _build(self) -> None:
        root = self.root
        root.title(APP_NAME)
        root.configure(bg=BG)
        root.resizable(False, False)
        root.protocol("WM_DELETE_WINDOW", self.hide)

        self.header = tk.Canvas(root, width=WIN_W, height=76, bg="#0B1626", highlightthickness=0)
        self.header.pack(fill="x")
        self._draw_header()

        body = tk.Frame(root, bg=BG)
        body.pack(fill="both", expand=True, padx=16, pady=(12, 12))

        self._build_screen_card(body)
        self._build_hotkey_card(body)
        self._build_timer_card(body)
        self._build_footer(body)

        root.update_idletasks()
        h = root.winfo_reqheight()
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        x = max(0, (sw - WIN_W) // 2)
        y = max(0, (sh - h) // 2 - 24)
        root.geometry(f"{WIN_W}x{h}+{x}+{y}")

    def _apply_window_icon(self) -> None:
        """给 Tk 窗口设图标：用内嵌 ico 释放出的文件交给 Win32（不依赖 Pillow）。"""
        if not IS_WINDOWS:
            return
        try:
            path = icon_file_path()
            if not path:
                return
            hwnd = int(self.root.wm_frame(), 16)
            if not hwnd:
                return
            big = user32.LoadImageW(None, path, _IMAGE_ICON, user32.GetSystemMetrics(11),
                                    user32.GetSystemMetrics(12), _LR_LOADFROMFILE)
            small = user32.LoadImageW(None, path, _IMAGE_ICON, user32.GetSystemMetrics(49),
                                      user32.GetSystemMetrics(50), _LR_LOADFROMFILE)
            if big:
                user32.SendMessageW(hwnd, _WM_SETICON, 1, big)     # ICON_BIG
            if small:
                user32.SendMessageW(hwnd, _WM_SETICON, 0, small)   # ICON_SMALL
        except Exception:
            pass

    def _draw_header(self) -> None:
        c = self.header
        top, bot = (9, 18, 34), (24, 46, 78)
        for y in range(76):
            t = y / 75.0
            r = int(top[0] + (bot[0] - top[0]) * t)
            g = int(top[1] + (bot[1] - top[1]) * t)
            b = int(top[2] + (bot[2] - top[2]) * t)
            c.create_line(0, y, WIN_W, y, fill=f"#{r:02x}{g:02x}{b:02x}")
        # 右侧淡圆装饰
        c.create_oval(430, -110, 700, 160, outline="#152C4C", width=2)
        c.create_oval(486, -54, 644, 104, outline="#17304F", width=2)
        # 标题与副标题
        c.create_text(22, 29, text=APP_NAME, anchor="w", fill="#F8FAFC", font=fnt(21, True))
        c.create_text(22, 54, text="轻量常驻 · 一键熄屏 · 全局热键 · 空闲熄屏 · 定时关机",
                      anchor="w", fill="#92A7C3", font=fnt(12))
        # 右上「运行中」药丸
        c.create_line(546, 32, 600, 32, width=24, capstyle="round", fill="#12304A")
        c.create_oval(545, 29, 551, 35, fill="#34D399", outline="")
        c.create_text(558, 32, text="运行中", anchor="w", fill="#B7F0D4", font=fnt(11))
        # 版本号
        c.create_text(WIN_W - 16, 60, text=f"v{APP_VERSION}", anchor="e", fill="#54698A", font=fnt(11))

    def _card(self, parent, title, hint=None):
        card = tk.Frame(parent, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        card.pack(fill="x", pady=(0, 10))
        inner = tk.Frame(card, bg=CARD)
        inner.pack(fill="x", padx=14, pady=(11, 12))
        head = tk.Frame(inner, bg=CARD)
        head.pack(fill="x")
        tk.Label(head, text=title, bg=CARD, fg=TEXT, font=fnt(14, True)).pack(side="left")
        if hint:
            tk.Label(head, text=hint, bg=CARD, fg=MUTED, font=fnt(12)).pack(side="right")
        return inner

    @staticmethod
    def _divider(parent, pady=(10, 9)):
        tk.Frame(parent, bg=DIVIDER, height=1).pack(fill="x", pady=pady)

    def _build_screen_card(self, body) -> None:
        c = self._card(body, "屏幕控制", "熄屏 ≠ 关机，主机照常运行")
        row = tk.Frame(c, bg=CARD)
        row.pack(fill="x", pady=(10, 0))
        FlatButton(row, "立即熄屏", self._do_blank, kind="primary", width=132, height=36,
                   font=fnt(14, True)).pack(side="left")
        FlatButton(row, "锁屏并熄屏", self._do_blank_lock, kind="secondary", width=132, height=36,
                   font=fnt(13)).pack(side="left", padx=(10, 0))
        tk.Label(row, text="熄屏后下载、渲染、挂机都不中断\n移动鼠标或按任意键盘即可恢复",
                 bg=CARD, fg=SUB, font=fnt(12), justify="left").pack(side="left", padx=(14, 0))

        self._divider(c)

        row2 = tk.Frame(c, bg=CARD)
        row2.pack(fill="x")
        tk.Label(row2, text="空闲自动熄屏", bg=CARD, fg=TEXT, font=fnt(13)).pack(side="left")
        presets = [0, 3, 5, 10, 15, 30, 60]
        cur = int(self.ctrl.cfg.get("idle_blank_min") or 0)
        vals = presets if cur in presets else sorted(presets + [cur])
        opts = [("关闭" if v == 0 else f"{v} 分", v) for v in vals]
        self.idle_chips = ChipRow(row2, opts, value=cur, command=self.ctrl.set_idle, height=28)
        self.idle_chips.pack(side="left", padx=(12, 0))
        tk.Label(c, text="只熄屏，不锁屏、不休眠；全屏看视频或玩游戏时会自动跳过。",
                 bg=CARD, fg=MUTED, font=fnt(12)).pack(anchor="w", pady=(7, 0))

    def _build_hotkey_card(self, body) -> None:
        c = self._card(body, "全局热键", "点「录制」后直接按下组合键，Esc 取消")
        grid = tk.Frame(c, bg=CARD)
        grid.pack(fill="x", pady=(9, 0))
        grid.grid_columnconfigure(0, minsize=92)
        grid.grid_columnconfigure(1, weight=1)
        grid.grid_columnconfigure(2, minsize=62)
        grid.grid_columnconfigure(3, minsize=62)
        self.hk_vars = {}
        self.hk_entries = {}
        for i, action in enumerate(HK_ACTIONS):
            key = HK_KEY[action]
            tk.Label(grid, text=ACTION_LABEL[action], bg=CARD, fg=TEXT, font=fnt(13)).grid(
                row=i, column=0, sticky="w", pady=3)
            var = tk.StringVar(value=self.ctrl.cfg.get(key, ""))
            ent = make_entry(grid, var, width=20, font=fnt(13), bg="#F7F9FC")
            ent.grid(row=i, column=1, sticky="ew", padx=(4, 8), pady=3, ipady=4)
            FlatButton(grid, "录制", command=lambda a=action: self._start_record(a),
                       kind="secondary", width=58, height=30, font=fnt(12)).grid(row=i, column=2, pady=3)
            FlatButton(grid, "清除", command=lambda a=action: self._clear_hotkey(a),
                       kind="secondary", width=58, height=30, font=fnt(12)).grid(row=i, column=3, padx=(6, 0), pady=3)
            ent.bind("<Return>", lambda e: self._commit_hotkeys())
            ent.bind("<FocusOut>", self._on_hk_focus_out)
            self.hk_vars[action] = var
            self.hk_entries[action] = ent

        self.hk_status = tk.Label(c, text="", bg=CARD, fg=MUTED, font=fnt(12), anchor="w",
                                  justify="left", wraplength=560)
        self.hk_status.pack(fill="x", pady=(8, 0))

    def _build_timer_card(self, body) -> None:
        c = self._card(body, "定时关机 · 重启 · 睡眠", "由系统计时，关掉设置窗口照常执行")

        row = tk.Frame(c, bg=CARD)
        row.pack(fill="x", pady=(10, 0))
        tk.Label(row, text="方式", bg=CARD, fg=SUB, font=fnt(12)).pack(side="left")
        self.mode_chips = ChipRow(row, [("倒计时", "countdown"), ("指定时刻", "clock")],
                                  value="countdown", command=self._on_mode_change, height=28)
        self.mode_chips.pack(side="left", padx=(8, 18))
        tk.Label(row, text="动作", bg=CARD, fg=SUB, font=fnt(12)).pack(side="left")
        self.act_chips = ChipRow(row, [("关机", "shutdown"), ("重启", "restart"), ("睡眠", "sleep")],
                                 value="shutdown", height=28)
        self.act_chips.pack(side="left", padx=(8, 0))

        holder = tk.Frame(c, bg=CARD, height=36)
        holder.pack(fill="x", pady=(9, 0))
        holder.pack_propagate(False)

        # —— 倒计时面板 ——
        self.panel_countdown = tk.Frame(holder, bg=CARD)
        tk.Label(self.panel_countdown, text="分钟后执行", bg=CARD, fg=TEXT, font=fnt(13)).pack(side="left")
        self.min_var = tk.StringVar(value="60")
        e_min = make_entry(self.panel_countdown, self.min_var, width=5, justify="center")
        e_min.pack(side="left", padx=(10, 10), ipady=3)
        e_min.bind("<Return>", lambda e: self._do_arm())
        for m in (15, 30, 60, 120):
            FlatButton(self.panel_countdown, f"{m} 分", command=lambda v=m: self.min_var.set(str(v)),
                       kind="chip", height=28, font=fnt(12), pad_x=10).pack(side="left", padx=(0, 6))
        tk.Label(self.panel_countdown, text="最长 31 天", bg=CARD, fg=MUTED, font=fnt(12)).pack(
            side="left", padx=(4, 0))

        # —— 指定时刻面板 ——
        self.panel_clock = tk.Frame(holder, bg=CARD)
        tk.Label(self.panel_clock, text="在此时刻执行", bg=CARD, fg=TEXT, font=fnt(13)).pack(side="left")
        nxt = time.localtime(time.time() + 3600)
        self.clock_var = tk.StringVar(value=time.strftime("%H:00:00", nxt))
        e_clk = make_entry(self.panel_clock, self.clock_var, width=9, justify="center")
        e_clk.pack(side="left", padx=(10, 10), ipady=3)
        e_clk.bind("<Return>", lambda e: self._do_arm())
        tk.Label(self.panel_clock, text="24 小时制：23:30 或 23:30:00；已过则顺延到明天",
                 bg=CARD, fg=MUTED, font=fnt(12)).pack(side="left")
        self.panel_countdown.place(x=0, y=0, relwidth=1.0)

        btns = tk.Frame(c, bg=CARD)
        btns.pack(fill="x", pady=(8, 0))
        FlatButton(btns, "开始定时", self._do_arm, kind="primary", width=110, height=34,
                   font=fnt(13, True)).pack(side="left")
        FlatButton(btns, "取消定时", self._do_cancel, kind="danger", width=96, height=34,
                   font=fnt(13)).pack(side="left", padx=(10, 0))
        self.timer_msg = tk.Label(btns, text="", bg=CARD, fg=DANGER, font=fnt(12), anchor="w",
                                  justify="left")
        self.timer_msg.pack(side="left", padx=(12, 0), fill="x", expand=True)

        strip = tk.Frame(c, bg="#F7F9FC", highlightthickness=1, highlightbackground="#E6EBF3",
                         height=66)
        strip.pack(fill="x", pady=(10, 0))
        strip.pack_propagate(False)
        self.cd_big = tk.Label(strip, text="00:00:00", bg="#F7F9FC", fg="#BCC8D9",
                               font=("Consolas", -34, "bold"))
        self.cd_big.place(x=16, rely=0.5, anchor="w")
        right = tk.Frame(strip, bg="#F7F9FC")
        right.place(relx=1.0, x=-14, rely=0.5, anchor="e")
        self.cd_title = tk.Label(right, text="", bg="#F7F9FC", fg=TEXT, font=fnt(13, True))
        self.cd_title.pack(anchor="e")
        self.cd_sub = tk.Label(right, text="", bg="#F7F9FC", fg=SUB, font=fnt(12))
        self.cd_sub.pack(anchor="e", pady=(3, 0))

    def _build_footer(self, body) -> None:
        card = tk.Frame(body, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        card.pack(fill="x")
        inner = tk.Frame(card, bg=CARD)
        inner.pack(fill="x", padx=14, pady=11)
        row = tk.Frame(inner, bg=CARD)
        row.pack(fill="x")
        self.autostart_toggle = Toggle(row, value=bool(self.ctrl.cfg.get("autostart")),
                                       command=self._on_autostart)
        self.autostart_toggle.pack(side="left")
        tk.Label(row, text="开机自动启动", bg=CARD, fg=TEXT, font=fnt(13)).pack(side="left", padx=(10, 0))
        tk.Label(row, text="登录后静默常驻托盘，不弹窗口", bg=CARD, fg=MUTED,
                 font=fnt(12)).pack(side="left", padx=(8, 0))
        self._divider(inner, (10, 8))
        row2 = tk.Frame(inner, bg=CARD)
        row2.pack(fill="x")
        tk.Label(row2, text="更改即时生效并自动保存 · 配置文件 config.json 与程序同目录",
                 bg=CARD, fg=MUTED, font=fnt(12)).pack(side="left")
        FlatButton(row2, "隐藏到托盘", self.hide, kind="secondary", width=104, height=30,
                   font=fnt(12)).pack(side="right")

        self._divider(inner, (10, 9))
        row3 = tk.Frame(inner, bg=CARD)
        row3.pack(fill="x")
        tk.Label(row3, text=f"{APP_NAME}  V{APP_VERSION}", bg=CARD, fg=TEXT,
                 font=fnt(13, True)).pack(side="left")
        tk.Label(row3, text=f"·  作者：{CREATOR}", bg=CARD, fg=SUB, font=fnt(12)).pack(side="left", padx=(8, 0))
        self.update_btn = FlatButton(row3, "检查更新", self._check_update, kind="secondary",
                                     width=88, height=28, font=fnt(12))
        self.update_btn.pack(side="right")
        self.update_status = tk.Label(row3, text="点击右侧查看最新版本", bg=CARD, fg=MUTED,
                                      font=fnt(12), anchor="e")
        self.update_status.pack(side="right", padx=(0, 10))

        self.repo_link = tk.Label(inner, text=f"开源仓库：{UPDATE_REPO}（点击打开 GitHub）",
                                  bg=CARD, fg=ACCENT, font=("Microsoft YaHei UI", -12, "underline"),
                                  cursor="hand2", anchor="w")
        self.repo_link.pack(fill="x", pady=(7, 0))
        self.repo_link.bind("<Button-1>", lambda _e: self._open_repo())

        lic_row = tk.Frame(inner, bg=CARD)
        lic_row.pack(fill="x", pady=(4, 0))
        tk.Label(lic_row, text="开源许可：", bg=CARD, fg=MUTED, font=fnt(12)).pack(side="left")
        self.license_link = tk.Label(lic_row, text="Apache License 2.0（点击查看详细内容）", bg=CARD,
                                     fg=ACCENT, font=("Microsoft YaHei UI", -12, "underline"), cursor="hand2")
        self.license_link.pack(side="left")
        self.license_link.bind("<Button-1>", lambda _e: self._show_license())

    # ------------------------------ 关于 / 更新 ------------------------------
    def _open_repo(self, _event=None) -> None:
        try:
            import webbrowser
            webbrowser.open(REPO_URL)
        except Exception:
            pass

    def _show_license(self, _event=None) -> None:
        """单独弹一个小窗口展示 Apache License 2.0 全文。"""
        win = getattr(self, "_lic_win", None)
        if win is not None:
            try:
                if win.winfo_exists():
                    win.deiconify()
                    win.lift()
                    win.focus_force()
                    return
            except Exception:
                pass
        win = tk.Toplevel(self.root)
        self._lic_win = win
        win.title("开源许可 · Apache License 2.0")
        win.configure(bg=BG)
        win.resizable(False, False)
        win.transient(self.root)
        W, H = 680, 580
        sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
        wx = max(0, (sw - W) // 2)
        wy = max(0, (sh - H) // 2 - 30)
        win.geometry(f"{W}x{H}+{wx}+{wy}")

        head = tk.Canvas(win, width=W, height=64, bg="#0B1626", highlightthickness=0)
        head.pack(fill="x")
        top, bot = (9, 18, 34), (24, 46, 78)
        for yy in range(64):
            t = yy / 63.0
            r = int(top[0] + (bot[0] - top[0]) * t)
            g = int(top[1] + (bot[1] - top[1]) * t)
            b = int(top[2] + (bot[2] - top[2]) * t)
            head.create_line(0, yy, W, yy, fill=f"#{r:02x}{g:02x}{b:02x}")
        head.create_text(20, 23, text="开源许可 · Apache License 2.0", anchor="w", fill="#F8FAFC",
                         font=fnt(17, True))
        head.create_text(20, 46, text=f"{APP_NAME} V{APP_VERSION}  ·  作者：{CREATOR}  ·  Copyright 2026 {CREATOR}",
                         anchor="w", fill="#92A7C3", font=fnt(11))

        intro = tk.Label(win, text="本软件以 Apache License 2.0 开源：个人使用、学习、修改、分享及商业使用均可；"
                                   "再次分发或商用请保留版权声明、LICENSE 与本许可声明。",
                         bg=BG, fg=SUB, font=fnt(11), justify="left", anchor="w", wraplength=W - 28)
        intro.pack(fill="x", padx=14, pady=(10, 6))

        def close():
            self._lic_win = None
            try:
                win.grab_release()
            except Exception:
                pass
            win.destroy()

        # 底栏必须先于正文卡片占位（side="bottom"），否则会被 expand 的卡片挤出窗口
        foot = tk.Frame(win, bg=BG, height=44)
        foot.pack(side="bottom", fill="x", padx=14, pady=(8, 8))
        foot.pack_propagate(False)
        tk.Label(foot, text="Apache License, Version 2.0  ·  http://www.apache.org/licenses/LICENSE-2.0",
                 bg=BG, fg=MUTED, font=fnt(11)).pack(side="left")
        FlatButton(foot, "关闭", close, kind="secondary", width=84, height=30, font=fnt(12),
                   bg=BG).pack(side="right")

        card = tk.Frame(win, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        card.pack(fill="both", expand=True, padx=14, pady=(0, 0))
        txt = tk.Text(card, bg=CARD, fg=TEXT, font=("Microsoft YaHei UI", -11), relief="flat", bd=0,
                      wrap="word", padx=12, pady=8, highlightthickness=0, spacing1=1, spacing3=1,
                      selectbackground=ACCENT_SOFT, selectforeground=TEXT,
                      insertbackground=CARD)
        sb = tk.Scrollbar(card, orient="vertical", command=txt.yview)
        txt.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        txt.pack(side="left", fill="both", expand=True)
        txt.insert("1.0", LICENSE_TEXT)
        txt.configure(state="disabled")

        def _wheel(e):
            txt.yview_scroll(int(-1 * (e.delta / 120)), "units")
            return "break"

        for w in (txt, card, win):
            w.bind("<MouseWheel>", _wheel)

        win.protocol("WM_DELETE_WINDOW", close)
        win.update_idletasks()
        try:
            win.grab_set()
        except Exception:
            pass
        win.focus_force()

    def _check_update(self) -> None:
        if getattr(self, "_updating", False):
            return
        self._updating = True
        self.update_btn._enabled = False
        self.update_btn._paint("#F1F5FA", "#9AA8BB", "#DCE3EE")
        self.update_status.configure(text="正在检查更新…", fg=MUTED)

        def work():
            res = fetch_latest_release()
            self.post(lambda: self._on_update_result(res))

        threading.Thread(target=work, name="update-check", daemon=True).start()

    def _on_update_result(self, res: dict) -> None:
        self._updating = False
        self.update_btn._enabled = True
        self.update_btn._paint("#FFFFFF", "#1B2A3F", "#CFD9E6")
        if not res.get("ok"):
            msg = res.get("error") or "检查更新失败"
            self.update_status.configure(text="暂无发布版本" if res.get("no_release") else "检查更新失败", fg=DANGER)
            messagebox.showinfo("检查更新", msg, parent=self.root)
            return
        remote = str(res.get("version") or "").strip().lstrip("vV")
        if not parse_ver(remote):
            self.update_status.configure(text="未识别到版本号", fg=DANGER)
            messagebox.showinfo("检查更新", "GitHub Release 里没有可识别的版本号。", parent=self.root)
            return
        if not is_newer(remote, APP_VERSION):
            self.update_status.configure(text=f"已是最新版本 V{APP_VERSION}", fg=OK_TEXT)
            messagebox.showinfo("检查更新", f"当前已经是最新版本 V{APP_VERSION}。", parent=self.root)
            return
        self.update_status.configure(text=f"发现新版本 V{remote}", fg=ACCENT_H)
        notes = (res.get("notes") or "").strip()
        if len(notes) > 600:
            notes = notes[:600] + "…"
        text = f"发现新版本 V{remote}（当前 V{APP_VERSION}）"
        if notes:
            text += f"\n\n更新内容：\n{notes}"
        text += "\n\n点「是」打开 GitHub 下载页面，下载新版 exe 覆盖即可。"
        if messagebox.askyesno("发现新版本", text, parent=self.root):
            try:
                import webbrowser
                webbrowser.open(str(res.get("url") or f"{REPO_URL}/releases"))
            except Exception:
                pass

    # ------------------------------ 状态同步 ------------------------------
    def _sync_from_cfg(self) -> None:
        for action in HK_ACTIONS:
            if self._recording != action:
                self.hk_vars[action].set(self.ctrl.cfg.get(HK_KEY[action], ""))
        self.idle_chips.set(int(self.ctrl.cfg.get("idle_blank_min") or 0))
        self.autostart_toggle.set(bool(self.ctrl.cfg.get("autostart")))
        self._render_hk_status(saved=True, errs=self.ctrl.hk_errors)
        self._refresh_timer_view()

    def _render_hk_status(self, saved=True, errs=None) -> None:
        if self._recording is not None:        # 录制中不要覆盖录制提示
            return
        errs = errs or {}
        if not saved:
            parts = [f"「{ACTION_LABEL[a]}」{msg}" for a, msg in errs.items()]
            self.hk_status.configure(text="未生效：" + "；".join(parts), fg=DANGER)
            return
        if errs:
            parts = []
            for a, code in errs.items():
                hk = self.ctrl.cfg.get(HK_KEY[a], "")
                if code == 1409:
                    parts.append(f"{hk} 已被占用（其他程序或本工具的另一项）")
                else:
                    parts.append(f"{hk} 注册失败（错误码 {code}）")
            self.hk_status.configure(text="已保存，但没能生效：" + "；".join(parts) + "，请换一组组合键",
                                     fg=DANGER)
            return
        active = [f"{ACTION_LABEL[a]} {self.ctrl.cfg[HK_KEY[a]]}" for a in HK_ACTIONS
                  if self.ctrl.cfg.get(HK_KEY[a])]
        if active:
            self.hk_status.configure(text="已生效：" + " · ".join(active), fg=OK_TEXT)
        else:
            self.hk_status.configure(
                text="尚未设置热键：点「录制」直接按组合键，或手动输入（例：Ctrl+Alt+F12）", fg=MUTED)

    def on_ctrl_change(self) -> None:
        self._sync_from_cfg()

    # ------------------------------ 热键输入 / 录制 ------------------------------
    def _on_hk_focus_out(self, _event=None) -> None:
        if self._recording is not None:
            return
        self._schedule_commit()

    def _schedule_commit(self) -> None:
        if self._hk_after is not None:
            try:
                self.root.after_cancel(self._hk_after)
            except Exception:
                pass
        self._hk_after = self.root.after(160, self._commit_hotkeys)

    def _start_record(self, action: str) -> None:
        if self._recording == action:      # 再点一次 = 取消
            self._stop_record(restore=True)
            return
        if self._recording is not None:
            self._stop_record(restore=True)
        if self._hk_after is not None:     # 取消还没执行的提交，免得刚开录就被覆盖
            try:
                self.root.after_cancel(self._hk_after)
            except Exception:
                pass
            self._hk_after = None
        self._recording = action
        self._record_backup = self.hk_vars[action].get()
        self.ctrl.suspend_hotkeys()        # 录制期间先撤掉全局热键，已占用的组合也能重新录
        for a, ent in self.hk_entries.items():
            ent.configure(state="readonly")
        self.hk_entries[action].configure(fg=ACCENT)
        self._record_hint("按下组合键…")
        self.root.bind_all("<KeyPress>", self._on_record_key)
        try:
            self.root.focus_force()
        except Exception:
            pass

    def _stop_record(self, restore: bool = True) -> None:
        action = self._recording
        self._recording = None
        try:
            self.root.unbind_all("<KeyPress>")
        except Exception:
            pass
        for a, ent in self.hk_entries.items():
            ent.configure(state="normal", fg=TEXT)
        if restore and action:
            self.hk_vars[action].set(self._record_backup)
        if restore and action:             # 取消录制：把刚才暂停的全局热键恢复回来
            self.ctrl.resume_hotkeys()
            self._render_hk_status(saved=True, errs=self.ctrl.hk_errors)

    def _record_hint(self, text: str) -> None:
        if not self._recording:
            return
        self.hk_vars[self._recording].set(text)
        if text.startswith("按下组合键"):
            self.hk_status.configure(
                text=f"正在录制「{ACTION_LABEL[self._recording]}」：直接按下组合键（须含 Ctrl / Alt / Win），按 Esc 取消",
                fg=ACCENT_H)
        else:
            self.hk_status.configure(text="录制提示：" + text, fg=DANGER)

    def _on_record_key(self, event):
        if self._recording is None:
            return None
        vk = int(getattr(event, "keycode", 0) or 0)
        if vk in (0x10, 0x11, 0x12, 0x5B, 0x5C, 0x5D, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5):
            return "break"                     # 只按了修饰键：继续等主键
        mods = held_modifiers()
        if vk == 0x1B and mods == 0:           # Esc 取消
            self._stop_record(restore=True)
            return "break"
        name = VK_TO_NAME.get(vk)
        if name is None:                       # 个别输入法下 keycode 异常时，用 keysym 兜底
            hit = _NAME_LOOKUP.get(str(getattr(event, "keysym", "") or "").lower())
            if hit:
                name, vk = hit
        if name is None:
            self._record_hint("这个按键不支持，换一个（例：F10、B、PrintScreen）")
            return "break"
        if not (mods & (MOD_CONTROL | MOD_ALT | MOD_WIN)):
            self._record_hint("要带 Ctrl / Alt / Win 至少一个，例如 Ctrl+Alt+F10")
            return "break"
        action = self._recording
        text = format_hotkey(mods, vk)
        self._stop_record(restore=False)
        self.hk_vars[action].set(text)
        self._commit_hotkeys()
        return "break"

    def _clear_hotkey(self, action: str) -> None:
        if self._recording == action:
            self._stop_record(restore=False)
        self.hk_vars[action].set("")
        self._commit_hotkeys()

    def _commit_hotkeys(self, _event=None) -> None:
        self._hk_after = None
        if self._recording is not None:
            return
        texts = {a: self.hk_vars[a].get().strip() for a in HK_ACTIONS}
        saved, errs = self.ctrl.register_from_text(texts)
        if saved:
            for a in HK_ACTIONS:
                self.hk_vars[a].set(self.ctrl.cfg.get(HK_KEY[a], ""))
            self._render_hk_status(saved=True, errs=errs)
        else:
            self._render_hk_status(saved=False, errs=errs)

    # ------------------------------ 熄屏 / 定时 ------------------------------
    def _do_blank(self) -> None:
        self.ctrl.blank(lock=False, delay=0.12)

    def _do_blank_lock(self) -> None:
        self.ctrl.blank(lock=True, delay=0.12)

    def _on_mode_change(self, mode: str) -> None:
        if mode == "clock":
            self.panel_countdown.place_forget()
            self.panel_clock.place(x=0, y=0, relwidth=1.0)
        else:
            self.panel_clock.place_forget()
            self.panel_countdown.place(x=0, y=0, relwidth=1.0)
        self.timer_msg.configure(text="")

    def _timer_error(self, text: str) -> None:
        self.timer_msg.configure(text=text, fg=DANGER)

    def _do_arm(self) -> None:
        mode = self.mode_chips.value
        action = self.act_chips.value
        self.timer_msg.configure(text="")
        if mode == "countdown":
            raw = self.min_var.get().strip()
            if not raw.isdigit():
                self._timer_error("请输入整数分钟，例如 60")
                return
            minutes = int(raw)
            if minutes < 1 or minutes > 44640:
                self._timer_error("分钟数需在 1 ~ 44640 之间（最长 31 天）")
                return
            seconds = minutes * 60
        else:
            t = parse_clock(self.clock_var.get())
            if t is None:
                self._timer_error("时刻格式应为 HH:MM 或 HH:MM:SS，例如 23:30")
                return
            now = time.localtime()
            delta = t - (now.tm_hour * 3600 + now.tm_min * 60 + now.tm_sec)
            if delta <= 0:
                delta += 86400
            seconds = delta
        if seconds < 5:
            self._timer_error("时间太近，至少设到 5 秒以后")
            return
        ok, msg = self.ctrl.arm(action, seconds)
        if not ok:
            self._timer_error(msg)
            return
        self._refresh_timer_view()

    def _do_cancel(self) -> None:
        had = self.ctrl.cancel_timer()
        if had:
            self.timer_msg.configure(text="已取消", fg=OK_TEXT)
        else:
            self.timer_msg.configure(text="当前没有进行中的定时任务", fg=MUTED)
        self._refresh_timer_view()

    def _refresh_timer_view(self) -> None:
        armed = self.ctrl.armed
        if not armed:
            self.cd_big.configure(text="00:00:00", fg="#BCC8D9")
            self.cd_title.configure(text="未设置定时任务", fg=TEXT)
            self.cd_sub.configure(text="设定后会在这里显示剩余时间")
            return
        action = armed.get("action", "shutdown")
        deadline = float(armed.get("deadline") or 0)
        left = max(0.0, deadline - time.time())
        h = int(left // 3600)
        m = int(left % 3600 // 60)
        s = int(left % 60)
        name = TIMER_LABEL.get(action, "关机")
        color = {"shutdown": DANGER, "restart": "#B45309", "sleep": ACCENT}.get(action, DANGER)
        self.cd_big.configure(text=f"{h:02d}:{m:02d}:{s:02d}", fg=color)
        at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(deadline))
        if left <= 0:
            self.cd_title.configure(text=f"正在{name}…")
        else:
            self.cd_title.configure(text=f"距离{name}还有")
        sub = f"将于 {at} {name}"
        if action == "sleep":
            sub += "（需保持程序运行）"
        self.cd_sub.configure(text=sub)

    def _on_autostart(self, value: bool) -> None:
        ok = set_autostart(value)
        if ok:
            self.ctrl.cfg["autostart"] = bool(value)
            save_config(self.ctrl.cfg)
        else:
            self.autostart_toggle.set(not value)
        self._refresh_timer_view()

    # ------------------------------ 显示 / 队列 ------------------------------
    def post(self, fn) -> None:
        self._queue.put(fn)

    def show(self) -> None:
        self._visible = True
        self._sync_from_cfg()
        self.root.deiconify()
        self.root.update_idletasks()
        self._apply_window_icon()      # Tk 的顶层窗口句柄在首次显示时才固定，这里再设一次
        self.root.lift()
        try:
            self.root.attributes("-topmost", True)
            self.root.after(80, lambda: self.root.attributes("-topmost", False))
        except Exception:
            pass
        self.root.focus_force()
        self._refresh_timer_view()

    def hide(self) -> None:
        if self._recording is not None:
            self._stop_record(restore=True)
        self._visible = False
        self.root.withdraw()

    def _poll(self) -> None:
        try:
            while True:
                fn = self._queue.get_nowait()
                try:
                    fn()
                except Exception:
                    try:
                        log_callback_error(*sys.exc_info())
                    except Exception:
                        pass
        except queue.Empty:
            pass
        if self._visible and self.ctrl.armed:
            self._refresh_timer_view()
        self.root.after(self.poll_ms_visible if self._visible else self.poll_ms_hidden, self._poll)


# =====================================================================
#  单实例：用 127.0.0.1 固定端口当作「已运行」标记和唤起通道
# =====================================================================
IPC_PORT = 47421


def acquire_single_instance():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", IPC_PORT))
        sock.listen(4)
        return sock
    except OSError:
        sock.close()
        for _ in range(8):
            try:
                conn = socket.create_connection(("127.0.0.1", IPC_PORT), timeout=0.4)
                conn.sendall(b"show\n")
                conn.close()
                return None
            except OSError:
                time.sleep(0.2)
        return None


def start_ipc_listener(sock, on_show) -> None:
    def loop():
        while True:
            try:
                conn, _ = sock.accept()
            except OSError:
                return
            try:
                conn.settimeout(0.6)
                data = conn.recv(64)
                if b"show" in data:
                    on_show()
            except OSError:
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    threading.Thread(target=loop, name="ipc", daemon=True).start()


# =====================================================================
#  main
# =====================================================================
def main() -> None:
    argv = sys.argv[1:]
    if "--version" in argv:
        print(APP_VERSION)
        return

    sock = acquire_single_instance()
    if sock is None:
        return  # 已有实例在跑，并且已经通知它把设置窗口弹出来

    ctrl = Controller()
    try:
        ctrl.cfg["autostart"] = autostart_enabled()
    except Exception:
        pass
    ctrl.start()

    root = tk.Tk()
    root.withdraw()
    root.report_callback_exception = log_callback_error
    ui = SettingsUI(ctrl, root)
    ctrl.show_window = lambda: ui.post(ui.show)
    ctrl.add_listener(lambda: ui.post(ui.on_ctrl_change))

    tray = TrayIcon(ctrl)

    def _quit():
        try:
            ctrl.shutdown()
        except Exception:
            pass
        try:
            tray.stop()
        except Exception:
            pass
        try:
            root.quit()
            root.destroy()
        except Exception:
            pass
    ctrl.request_quit = lambda: ui.post(_quit)

    start_ipc_listener(sock, lambda: ui.post(ui.show))
    tray.start()
    tray.wait_ready()
    if tray._hwnd is None:          # 托盘建不起来也不能让程序「看不见地活着」
        ui.post(ui.show)

    if "--minimized" not in argv:
        root.after(120, ui.show)
    try:
        root.mainloop()
    finally:
        try:
            tray.stop()
        except Exception:
            pass


if __name__ == "__main__":
    main()
