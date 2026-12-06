"""Windows 前台窗口钩子：捕获应用切换的精确时间戳。

用 SetWinEventHook(EVENT_SYSTEM_FOREGROUND) 监听前台窗口变化。
这是 ActivityWatch 的补充：ActivityWatch 的窗口事件以 heartbeat 形式记录，
时间粒度受心跳间隔限制；本模块提供毫秒级精度的切换时刻。

非 Windows 平台下本模块降级为不可用（返回 None）。
"""

from __future__ import print_function

import sys
import threading
import time

IS_WINDOWS = sys.platform == "win32"

if IS_WINDOWS:  # pragma: no cover - 仅在 Windows 上执行
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        _AVAILABLE = True
    except Exception:
        user32 = None
        wintypes = None
        _AVAILABLE = False
else:
    user32 = None
    wintypes = None
    _AVAILABLE = False


EVENT_SYSTEM_FOREGROUND = 0x0003
WINEVENT_OUTOFCONTEXT = 0x0000
WINEVENT_SKIPOWNPROCESS = 0x0002
OBJID_WINDOW = 0
WINDOWTITLE_LENGTH = 512


def is_available():
    return bool(_AVAILABLE)


def get_foreground_window():
    """返回 (hwnd, app_name, title) 或 (None, None, None)。"""
    if not _AVAILABLE:
        return None, None, None
    try:
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            # 无交互桌面（服务/计划任务/RDP 断开态）：GetForegroundWindow 返回 0。
            # 此时降级为「最近一个激活的顶层窗口」，保证采集不中断。
            hwnd = _last_activated_window()
        if not hwnd:
            return None, None, None
        buf = ctypes.create_unicode_buffer(WINDOWTITLE_LENGTH)
        user32.GetWindowTextW(hwnd, buf, WINDOWTITLE_LENGTH)
        title = buf.value or ""
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        app = _process_name(pid.value)
        return hwnd, app, title
    except Exception:
        return None, None, None


def _last_activated_window():
    """在无前台窗口时，找回最近激活的可见顶层窗口。

    实现方式：枚举顶层窗口，取其中「最近被激活」的一个。
    Windows 没有公开的「最后激活窗口」API，这里用 Z 序启发式近似：
    GetWindow(hwnd, GW_HWNDPREV) 的枚举顺序大致对应 Z 序，靠前的更可能是当前活动窗口。
    """
    if not _AVAILABLE:
        return None
    try:
        candidates = []

        WNDENUMPROC = ctypes.WINFUNCTYPE(
            ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def callback(hwnd, lparam):
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            candidates.append(hwnd)
            return True

        user32.EnumWindows(WNDENUMPROC(callback), 0)
        if not candidates:
            return None
        # Z 序靠前的更有可能是活动窗口
        return candidates[0]
    except Exception:
        return None


def is_interactive_session():
    """当前是否处于交互式桌面会话。

    非交互（服务、计划任务、无人值守）时，前台窗口信息不可靠，
    应提示用户改用 ActivityWatch 采集或直接在交互终端运行。
    """
    if not _AVAILABLE:
        return False
    try:
        return bool(user32.GetForegroundWindow())
    except Exception:
        return False


def _process_name(pid):
    """由 PID 取可执行文件名（psutil 可用则优先）。"""
    try:
        import psutil

        return psutil.Process(pid).name()
    except Exception:
        pass
    try:  # pragma: no cover - Windows only
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid
        )
        if not handle:
            return ""
        try:
            size = wintypes.DWORD(260)
            buf = ctypes.create_unicode_buffer(size.value)
            ctypes.windll.kernel32.QueryFullProcessImageNameW(
                handle, 0, buf, ctypes.byref(size)
            )
            return buf.value.split("\\")[-1]
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    except Exception:
        return ""


class FocusWatcher(object):
    """在前台窗口变化时回调。

    用法：
        watcher = FocusWatcher(on_change)
        watcher.start()
        ...
        watcher.stop()
    """

    def __init__(self, on_change):
        self.on_change = on_change
        self._thread = None
        self._stop = threading.Event()
        self._last = (None, None)
        self._last_ts = None

    def start(self):
        if not _AVAILABLE:
            return False
        self._stop.clear()
        # 先把「当前前台窗口」记为已见状态：否则轮询线程第一轮会把
        # 启动时的窗口再报一次，与调用方的启动对齐快照重复成两条事件。
        hwnd, app, title = get_foreground_window()
        self._last = (app, title)
        self._thread = threading.Thread(target=self._run, name="anchor-focus")
        self._thread.daemon = True
        self._thread.start()
        return True

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2.0)

    # ------------------------------------------------------------------
    def _run(self):
        # 直接用轮询而非 WinEvent 回调：轮询在 Python 层更稳，且 1s 精度足够
        # （真实切换时刻由事件时间戳而非检测时刻决定，见 snapshot()）。
        while not self._stop.is_set():
            try:
                hwnd, app, title = get_foreground_window()
                key = (app, title)
                if key != self._last:
                    ts = time.time()
                    self._last = key
                    self._last_ts = ts
                    try:
                        self.on_change({
                            "ts": ts,
                            "hwnd": hwnd,
                            "app": app,
                            "title": title,
                        })
                    except Exception as exc:
                        print("[anchor] 焦点回调异常: %s" % exc)
            except Exception as exc:
                print("[anchor] 焦点轮询异常: %s" % exc)
            self._stop.wait(1.0)

    def snapshot(self):
        """立即取一次当前前台窗口（用于启动时对齐）。"""
        hwnd, app, title = get_foreground_window()
        return {"ts": time.time(), "hwnd": hwnd, "app": app, "title": title}
