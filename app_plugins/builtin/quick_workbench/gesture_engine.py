"""Local Win32 global mouse gesture engine and HUD overlay for the Quick Workbench companion.

Strictly local and transparent: uses Windows native WH_MOUSE_LL + SendInput via ctypes
and a click-through Qt HUD overlay. Zero network access, zero third-party binaries.
"""
import ctypes
from ctypes import wintypes
import math
import os
from pathlib import Path
import random
import threading
import time

from qt_compat import QtCore, QtGui, QtWidgets
from .gesture_config import (
    describe_rule,
    format_gesture_arrows,
    normalize_gesture_settings,
)
from .text_gesture import match_text_gesture

IS_WINDOWS = os.name == "nt"

if IS_WINDOWS:
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32

    LPARAM = ctypes.c_ssize_t
    WPARAM = ctypes.c_size_t
    LRESULT = ctypes.c_ssize_t
    ULONG_PTR = ctypes.c_size_t

    WH_MOUSE_LL = 14
    WM_MOUSEMOVE = 0x0200
    WM_LBUTTONDOWN = 0x0201
    WM_RBUTTONDOWN = 0x0204
    WM_RBUTTONUP = 0x0205
    WM_QUIT = 0x0012
    WM_CLOSE = 0x0010

    LLMHF_INJECTED = 0x00000001
    LLMHF_LOWER_IL_INJECTED = 0x00000002

    INPUT_MOUSE = 0
    INPUT_KEYBOARD = 1
    MOUSEEVENTF_RIGHTDOWN = 0x0008
    MOUSEEVENTF_RIGHTUP = 0x0010
    KEYEVENTF_EXTENDEDKEY = 0x0001
    KEYEVENTF_KEYUP = 0x0002

    GA_ROOT = 2
    GWL_EXSTYLE = -20
    WS_EX_TOPMOST = 0x00000008
    WS_EX_LAYERED = 0x00080000
    LWA_ALPHA = 0x00000002
    HWND_TOPMOST = ctypes.c_void_p(-1)
    HWND_NOTOPMOST = ctypes.c_void_p(-2)
    SWP_NOSIZE = 0x0001
    SWP_NOMOVE = 0x0002
    SWP_NOACTIVATE = 0x0010
    SW_MINIMIZE = 6
    SW_MAXIMIZE = 3
    SW_RESTORE = 9

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

    class MSLLHOOKSTRUCT(ctypes.Structure):
        _fields_ = [
            ("pt", wintypes.POINT),
            ("mouseData", wintypes.DWORD),
            ("flags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", wintypes.LONG),
            ("dy", wintypes.LONG),
            ("mouseData", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wintypes.WORD),
            ("wScan", wintypes.WORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class HARDWAREINPUT(ctypes.Structure):
        _fields_ = [
            ("uMsg", wintypes.DWORD),
            ("wParamL", wintypes.WORD),
            ("wParamH", wintypes.WORD),
        ]

    class _INPUT_UNION(ctypes.Union):
        _fields_ = [
            ("mi", MOUSEINPUT),
            ("ki", KEYBDINPUT),
            ("hi", HARDWAREINPUT),
        ]

    class INPUT(ctypes.Structure):
        _anonymous_ = ("u",)
        _fields_ = [
            ("type", wintypes.DWORD),
            ("u", _INPUT_UNION),
        ]

    HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, WPARAM, LPARAM)

    user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
    user32.SetWindowsHookExW.restype = wintypes.HHOOK
    user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
    user32.UnhookWindowsHookEx.restype = wintypes.BOOL
    user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, WPARAM, LPARAM]
    user32.CallNextHookEx.restype = LRESULT
    user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    user32.GetMessageW.restype = wintypes.BOOL
    user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, WPARAM, LPARAM]
    user32.PostThreadMessageW.restype = wintypes.BOOL
    user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
    user32.SendInput.restype = wintypes.UINT
    user32.WindowFromPoint.argtypes = [wintypes.POINT]
    user32.WindowFromPoint.restype = wintypes.HWND
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL
    user32.IsZoomed.argtypes = [wintypes.HWND]
    user32.IsZoomed.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL
    user32.SetWindowPos.argtypes = [
        wintypes.HWND, ctypes.c_void_p,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT,
    ]
    user32.SetWindowPos.restype = wintypes.BOOL
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowLongW.restype = wintypes.LONG
    user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.LONG]
    user32.SetWindowLongW.restype = wintypes.LONG
    user32.SetLayeredWindowAttributes.argtypes = [wintypes.HWND, wintypes.COLORREF, ctypes.c_ubyte, wintypes.DWORD]
    user32.SetLayeredWindowAttributes.restype = wintypes.BOOL
    user32.GetLayeredWindowAttributes.argtypes = [
        wintypes.HWND,
        ctypes.POINTER(wintypes.COLORREF),
        ctypes.POINTER(ctypes.c_ubyte),
        ctypes.POINTER(wintypes.DWORD),
    ]
    user32.GetLayeredWindowAttributes.restype = wintypes.BOOL
    user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    user32.GetAsyncKeyState.restype = ctypes.c_short

    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.GetCurrentThreadId.argtypes = []
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD


_SHELL_CLASSES = frozenset({
    "Progman",
    "WorkerW",
    "Shell_TrayWnd",
    "Shell_SecondaryTrayWnd",
    "DV2ControlHost",
    "Windows.UI.Core.CoreWindow",
})

_VK_MAP = {
    "CTRL": 0x11,
    "CONTROL": 0x11,
    "ALT": 0x12,
    "SHIFT": 0x10,
    "WIN": 0x5B,
    "META": 0x5B,
    "SUPER": 0x5B,
    "TAB": 0x09,
    "ENTER": 0x0D,
    "RETURN": 0x0D,
    "ESC": 0x1B,
    "ESCAPE": 0x1B,
    "SPACE": 0x20,
    "BACKSPACE": 0x08,
    "BS": 0x08,
    "DEL": 0x2E,
    "DELETE": 0x2E,
    "INS": 0x2D,
    "INSERT": 0x2D,
    "HOME": 0x24,
    "END": 0x23,
    "PGUP": 0x21,
    "PAGEUP": 0x21,
    "PGDN": 0x22,
    "PAGEDOWN": 0x22,
    "LEFT": 0x25,
    "UP": 0x26,
    "RIGHT": 0x27,
    "DOWN": 0x28,
    "MEDIA_PLAY_PAUSE": 0xB3,
    "VOLUME_MUTE": 0xAD,
    "VOLUME_DOWN": 0xAE,
    "VOLUME_UP": 0xAF,
    "-": 0xBD,
    "=": 0xBB,
    "[": 0xDB,
    "]": 0xDD,
    ";": 0xBA,
    "'": 0xDE,
    ",": 0xBC,
    ".": 0xBE,
    "/": 0xBF,
    "`": 0xC0,
    "\\": 0xDC,
}
for _i in range(1, 13):
    _VK_MAP[f"F{_i}"] = 0x6F + _i
for _ch in "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ":
    _VK_MAP[_ch] = ord(_ch)

_EXTENDED_VKS = frozenset({
    0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B, 0x5C,
    0xAD, 0xAE, 0xAF, 0xB3,
})


def _window_class_name(hwnd):
    if not IS_WINDOWS or not hwnd:
        return ""
    buf = ctypes.create_unicode_buffer(128)
    length = user32.GetClassNameW(hwnd, buf, 128)
    return buf.value[:length] if length > 0 else ""


def target_root_window_at(x, y):
    if not IS_WINDOWS:
        return 0
    hwnd = user32.WindowFromPoint(wintypes.POINT(int(x), int(y)))
    if not hwnd:
        return 0
    root = user32.GetAncestor(hwnd, GA_ROOT)
    return int(root or hwnd)


def window_pid(hwnd):
    if not IS_WINDOWS or not hwnd:
        return 0
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def process_name_for_hwnd(hwnd):
    if not IS_WINDOWS or not hwnd:
        return ""
    pid = window_pid(hwnd)
    if not pid:
        return ""
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        size = wintypes.DWORD(512)
        buf = ctypes.create_unicode_buffer(512)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return Path(buf.value[: size.value]).name
        return ""
    finally:
        kernel32.CloseHandle(handle)


def _is_operable_window(hwnd):
    if not IS_WINDOWS or not hwnd or not user32.IsWindow(hwnd):
        return False
    cls = _window_class_name(hwnd)
    return cls not in _SHELL_CLASSES


def _send_right_click():
    if not IS_WINDOWS:
        return
    inputs = (INPUT * 2)()
    inputs[0].type = INPUT_MOUSE
    inputs[0].mi = MOUSEINPUT(0, 0, 0, MOUSEEVENTF_RIGHTDOWN, 0, 0)
    inputs[1].type = INPUT_MOUSE
    inputs[1].mi = MOUSEINPUT(0, 0, 0, MOUSEEVENTF_RIGHTUP, 0, 0)
    user32.SendInput(2, inputs, ctypes.sizeof(INPUT))


def send_vk_combo(vks):
    if not IS_WINDOWS or not vks:
        return False
    events = []
    for vk in vks:
        flags = KEYEVENTF_EXTENDEDKEY if vk in _EXTENDED_VKS else 0
        inp = INPUT()
        inp.type = INPUT_KEYBOARD
        inp.ki = KEYBDINPUT(vk, 0, flags, 0, 0)
        events.append(inp)
    for vk in reversed(vks):
        flags = KEYEVENTF_KEYUP | (KEYEVENTF_EXTENDEDKEY if vk in _EXTENDED_VKS else 0)
        inp = INPUT()
        inp.type = INPUT_KEYBOARD
        inp.ki = KEYBDINPUT(vk, 0, flags, 0, 0)
        events.append(inp)
    arr = (INPUT * len(events))(*events)
    return user32.SendInput(len(events), arr, ctypes.sizeof(INPUT)) > 0


def parse_shortcut_vks(text):
    tokens = [part.strip().upper() for part in str(text or "").split("+") if part.strip()]
    vks = []
    for token in tokens:
        vk = _VK_MAP.get(token)
        if vk is None:
            return []
        vks.append(vk)
    return vks


def _focus_window(hwnd):
    if _is_operable_window(hwnd):
        try:
            user32.SetForegroundWindow(hwnd)
        except Exception:
            pass


def execute_gesture_action(action_id, *, hwnd=0, shortcut="", workbench=None):
    """Execute a gesture action and return a short feedback string (or empty string)."""
    if action_id == "workbench_locate":
        if workbench is not None:
            workbench.locate_ball()
            return "已找回悬浮球"
        return ""
    if action_id == "workbench_raise_main":
        if workbench is not None:
            workbench.raise_or_launch_main()
            return "已唤起主程序"
        return ""
    if action_id == "workbench_clipboard_qr":
        if workbench is not None:
            workbench.show_clipboard_qr()
            return "已生成二维码"
        return ""

    if not IS_WINDOWS:
        return ""

    # --- Full Window Management ---
    if action_id == "window_toggle_topmost":
        if not _is_operable_window(hwnd):
            return "当前目标不可置顶"
        exstyle = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        is_topmost = bool(exstyle & WS_EX_TOPMOST)
        insert_after = HWND_NOTOPMOST if is_topmost else HWND_TOPMOST
        user32.SetWindowPos(hwnd, insert_after, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
        return "已取消置顶" if is_topmost else "窗口已置顶"

    if action_id == "window_maximize_restore":
        if not _is_operable_window(hwnd):
            return ""
        zoomed = bool(user32.IsZoomed(hwnd))
        user32.ShowWindow(hwnd, SW_RESTORE if zoomed else SW_MAXIMIZE)
        return "已还原窗口" if zoomed else "已最大化窗口"

    if action_id == "window_minimize":
        if not _is_operable_window(hwnd):
            return ""
        user32.ShowWindow(hwnd, SW_MINIMIZE)
        return "已最小化窗口"

    if action_id == "window_close":
        if not _is_operable_window(hwnd):
            return ""
        user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        return "已关闭窗口"

    if action_id == "window_snap_left":
        _focus_window(hwnd)
        send_vk_combo((0x5B, 0x25))
        return "已贴靠左半屏"

    if action_id == "window_snap_right":
        _focus_window(hwnd)
        send_vk_combo((0x5B, 0x27))
        return "已贴靠右半屏"

    if action_id == "window_switch_prev":
        send_vk_combo((0x12, 0x09))
        return "已切换窗口"

    if action_id == "window_show_desktop":
        send_vk_combo((0x5B, ord("D")))
        return "显示桌面"

    if action_id == "window_task_view":
        send_vk_combo((0x5B, 0x09))
        return "任务视图"

    if action_id == "window_opacity_toggle":
        if not _is_operable_window(hwnd):
            return "当前目标不支持半透明"
        exstyle = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        already_translucent = False
        if exstyle & WS_EX_LAYERED:
            color_key = wintypes.COLORREF(0)
            alpha = ctypes.c_ubyte(255)
            flags = wintypes.DWORD(0)
            if user32.GetLayeredWindowAttributes(hwnd, ctypes.byref(color_key), ctypes.byref(alpha), ctypes.byref(flags)):
                if (flags.value & LWA_ALPHA) and alpha.value < 245:
                    already_translucent = True
        if already_translucent:
            user32.SetLayeredWindowAttributes(hwnd, 0, 255, LWA_ALPHA)
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, exstyle & ~WS_EX_LAYERED)
            return "已恢复不透明"
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, exstyle | WS_EX_LAYERED)
        user32.SetLayeredWindowAttributes(hwnd, 0, 192, LWA_ALPHA)
        return "窗口半透明 (75%)"

    # --- Browser, Tab, Editing, Media ---
    combo_actions = {
        "browser_back": ((0x12, 0x25), "后退"),
        "browser_forward": ((0x12, 0x27), "前进"),
        "tab_close": ((0x11, ord("W")), "关闭标签页"),
        "tab_reopen": ((0x11, 0x10, ord("T")), "恢复标签页"),
        "tab_prev": ((0x11, 0x10, 0x09), "上一个标签页"),
        "tab_next": ((0x11, 0x09), "下一个标签页"),
        "tab_new": ((0x11, ord("T")), "新建标签页"),
        "page_refresh": ((0x74,), "刷新页面"),
        "edit_copy": ((0x11, ord("C")), "已复制"),
        "edit_paste": ((0x11, ord("V")), "已粘贴"),
        "edit_undo": ((0x11, ord("Z")), "撤销"),
        "edit_redo": ((0x11, ord("Y")), "重做"),
        "media_play_pause": ((0xB3,), "播放 / 暂停"),
        "volume_mute": ((0xAD,), "静音切换"),
        "volume_up": ((0xAF,), "音量增大"),
        "volume_down": ((0xAE,), "音量减小"),
    }
    if action_id in combo_actions:
        vks, label = combo_actions[action_id]
        if action_id not in {"media_play_pause", "volume_mute", "volume_up", "volume_down"}:
            _focus_window(hwnd)
        send_vk_combo(vks)
        return label

    if action_id == "custom_shortcut":
        vks = parse_shortcut_vks(shortcut)
        if not vks:
            return "无效快捷键"
        _focus_window(hwnd)
        send_vk_combo(vks)
        return f"已发送 {shortcut}"

    return ""


_DIAGONAL_NEIGHBORS = {
    "↗": frozenset({"↑", "→"}),
    "↘": frozenset({"↓", "→"}),
    "↙": frozenset({"↓", "←"}),
    "↖": frozenset({"↑", "←"}),
}


def _classify_direction(dx, dy, *, allow_diagonals=True, equal_sectors=False):
    """Classify a vector into 8 directions (↑↓←→↖↗↙↘) or 4 cardinal directions.

    Uses equal 45° sectors (±22.5°) for single-stroke straight lines so diagonals feel
    natural, and slightly wider cardinal sectors (±27°) for multi-segment strokes.
    """
    angle = math.degrees(math.atan2(dy, dx))  # -180..180, +x right, +y down
    if not allow_diagonals:
        if -45 <= angle < 45:
            return "→"
        if 45 <= angle < 135:
            return "↓"
        if -135 <= angle < -45:
            return "↑"
        return "←"

    half_card = 22.5 if equal_sectors else 27.0
    if -half_card <= angle <= half_card:
        return "→"
    if half_card < angle < 90.0 - half_card:
        return "↘"
    if 90.0 - half_card <= angle <= 90.0 + half_card:
        return "↓"
    if 90.0 + half_card < angle < 180.0 - half_card:
        return "↙"
    if angle >= 180.0 - half_card or angle <= -(180.0 - half_card):
        return "←"
    if -(180.0 - half_card) < angle < -(90.0 + half_card):
        return "↖"
    if -(90.0 + half_card) <= angle <= -(90.0 - half_card):
        return "↑"
    return "↗"


def _point_to_segment_dist(px, py, ax, ay, bx, by):
    vx = bx - ax
    vy = by - ay
    seg_len_sq = vx * vx + vy * vy
    if seg_len_sq <= 1e-6:
        return math.hypot(px - ax, py - ay)
    t = ((px - ax) * vx + (py - ay) * vy) / seg_len_sq
    t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
    return math.hypot(px - (ax + t * vx), py - (ay + t * vy))


def _rdp_simplify(points, epsilon):
    """Iterative Ramer-Douglas-Peucker polyline simplification."""
    n = len(points)
    if n <= 2:
        return list(points)
    keep = [False] * n
    keep[0] = True
    keep[-1] = True
    stack = [(0, n - 1)]
    while stack:
        start, end = stack.pop()
        if end <= start + 1:
            continue
        ax, ay = points[start]
        bx, by = points[end]
        max_dist = -1.0
        max_idx = start
        for idx in range(start + 1, end):
            px, py = points[idx]
            d = _point_to_segment_dist(px, py, ax, ay, bx, by)
            if d > max_dist:
                max_dist = d
                max_idx = idx
        if max_dist > epsilon:
            keep[max_idx] = True
            stack.append((start, max_idx))
            stack.append((max_idx, end))
    return [pt for pt, flag in zip(points, keep) if flag]


class GestureTracker:
    """Fixed-scale RDP 8-direction recognizer with irreversible overflow latch.

    Once a stroke exceeds max_segments turns (or scribbles wildly), it latches into
    `invalidated = True` permanently for the rest of the stroke and never reverts to
    an earlier simple direction.
    """

    def __init__(self, start_x, start_y, *, threshold=16, max_segments=4, allow_diagonals=True):
        self.start_x = int(start_x)
        self.start_y = int(start_y)
        self.threshold = max(10, int(threshold))
        self.max_segments = max_segments
        self.allow_diagonals = bool(allow_diagonals)
        self.activated = False
        self.invalidated = False
        self._points = [(self.start_x, self.start_y)]
        self._path_len = 0.0
        self.directions = []

    @property
    def code(self):
        return "" if self.invalidated else "".join(self.directions)

    def _recognize(self):
        if self.invalidated:
            return []
        pts = self._points
        if len(pts) < 2:
            return []
        sx, sy = pts[0]
        ex, ey = pts[-1]
        chord = math.hypot(ex - sx, ey - sy)
        path_len = max(self._path_len, chord, 1.0)

        # Scribble guard: very long non-straight stroke permanently invalidates
        if path_len > 2400.0 and (chord / path_len) < 0.85:
            self.invalidated = True
            return []

        # Single-stroke straightness check: wavy human lines stay 1 crisp direction
        if chord >= self.threshold and (chord / path_len) >= 0.86:
            max_dev = 0.0
            for px, py in pts[1:-1]:
                d = _point_to_segment_dist(px, py, sx, sy, ex, ey)
                if d > max_dev:
                    max_dev = d
            if max_dev <= min(68.0, max(32.0, chord * 0.16)):
                return [_classify_direction(ex - sx, ey - sy, allow_diagonals=self.allow_diagonals, equal_sectors=True)]

        # Fixed-scale RDP epsilon (never grows unbounded with path length!)
        eps = min(42.0, max(28.0, self.threshold * 1.8))
        simplified = _rdp_simplify(pts, eps)
        raw_segs = []
        for (ax, ay), (bx, by) in zip(simplified, simplified[1:]):
            dx = bx - ax
            dy = by - ay
            seg_len = math.hypot(dx, dy)
            if seg_len >= 18.0:
                raw_segs.append((dx, dy, seg_len))
        if not raw_segs:
            return []

        # Prune tiny accidental flicks at press/release only for short strokes
        if len(raw_segs) > 1:
            longest = max(s[2] for s in raw_segs)
            min_keep = min(34.0, max(20.0, longest * 0.18))
            filtered = [s for s in raw_segs if s[2] >= min_keep]
            if filtered:
                raw_segs = filtered

        equal_sectors = len(raw_segs) == 1
        dirs = []
        for dx, dy, _seg_len in raw_segs:
            d = _classify_direction(dx, dy, allow_diagonals=self.allow_diagonals, equal_sectors=equal_sectors)
            if dirs and dirs[-1] == d:
                continue
            if (
                len(dirs) >= 2
                and dirs[-1] in _DIAGONAL_NEIGHBORS
                and d not in _DIAGONAL_NEIGHBORS
            ):
                neighbors = _DIAGONAL_NEIGHBORS[dirs[-1]]
                if dirs[-2] in neighbors and d in neighbors and dirs[-2] != d:
                    dirs[-1] = d
                    continue
            dirs.append(d)
            if len(dirs) > self.max_segments:
                # Too many turns -> irreversibly invalid for the rest of this stroke
                self.invalidated = True
                return []
        return dirs

    def feed(self, x, y):
        x = int(x)
        y = int(y)
        if not self.activated:
            if math.hypot(x - self.start_x, y - self.start_y) < self.threshold:
                return False, False
            self.activated = True

        if self.invalidated:
            return True, False

        lx, ly = self._points[-1]
        step = math.hypot(x - lx, y - ly)
        if step < 12.0:
            return True, False

        self._points.append((x, y))
        self._path_len += step
        if len(self._points) > 160:
            self._points = self._points[::2]
            if self._points[-1] != (x, y):
                self._points.append((x, y))

        new_dirs = self._recognize()
        changed = new_dirs != self.directions
        self.directions = new_dirs
        return True, changed

    def feed_batch(self, points):
        """Ingest a batch of hook points and run RDP recognition at most once."""
        added = False
        for x, y in points:
            x = int(x)
            y = int(y)
            if not self.activated:
                if math.hypot(x - self.start_x, y - self.start_y) < self.threshold:
                    continue
                self.activated = True
            if self.invalidated:
                return True, False
            lx, ly = self._points[-1]
            step = math.hypot(x - lx, y - ly)
            if step < 12.0:
                continue
            self._points.append((x, y))
            self._path_len += step
            added = True
            if len(self._points) > 160:
                self._points = self._points[::2]
                if self._points[-1] != (x, y):
                    self._points.append((x, y))
        if not added or self.invalidated:
            return self.activated, False
        new_dirs = self._recognize()
        changed = new_dirs != self.directions
        self.directions = new_dirs
        return True, changed


_TRIGGER_MODIFIER_VK = {
    "ctrl": 0x11,
    "alt": 0x12,
    "shift": 0x10,
}


class MouseGestureHook(QtCore.QObject):
    """Ultra-lightweight Win32 WH_MOUSE_LL listener (O(1) per mouse-move, zero hook lag)."""

    gesture_started = QtCore.Signal(int, int)
    gesture_finished = QtCore.Signal(int)
    gesture_cancelled = QtCore.Signal()
    text_stroke_started = QtCore.Signal(int, int, int)
    text_stroke_finished = QtCore.Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._own_pid = os.getpid()
        self._lock = threading.Lock()
        self._enabled = True
        self._paused = False
        self._threshold = 16
        self._excluded = frozenset()
        self._text_enabled = True
        self._text_mod_vk = 0x11
        self._text_session_active = False
        self._pending_points = []

        self._thread = None
        self._thread_id = None
        self._hook_handle = None
        self._hook_proc = None
        self._running = False

        # Hook-thread-only tracking state (tiny integer ops only)
        self._tracking = False
        self._activated = False
        self._is_text_stroke = False
        self._swallow_next_rup = False
        self._start_x = 0
        self._start_y = 0
        self._last_x = 0
        self._last_y = 0
        self._active_threshold_sq = 256
        self._target_hwnd = 0

    def configure(self, *, enabled, paused, threshold, excluded_apps, text_enabled=True, text_modifier="ctrl"):
        with self._lock:
            self._enabled = bool(enabled)
            self._paused = bool(paused)
            self._threshold = max(10, min(60, int(threshold)))
            self._excluded = frozenset(str(app).casefold() for app in excluded_apps if app)
            self._text_enabled = bool(text_enabled)
            self._text_mod_vk = _TRIGGER_MODIFIER_VK.get(str(text_modifier).lower(), 0x11)

    def set_text_session_active(self, active):
        with self._lock:
            self._text_session_active = bool(active)

    def cancel_active_stroke(self):
        """Cancel an in-progress gesture from the UI thread (e.g. when Esc is pressed)."""
        self._tracking = False
        self._activated = False
        self._is_text_stroke = False
        self._swallow_next_rup = True
        self._target_hwnd = 0
        with self._lock:
            self._text_session_active = False
            self._pending_points = []

    def drain_points(self):
        with self._lock:
            if not self._pending_points:
                return ()
            pts = self._pending_points
            self._pending_points = []
            return pts

    def start(self):
        if not IS_WINDOWS or self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._run_loop, name="QuickWorkbenchMouseGestureHook", daemon=True)
        self._thread.start()

    def stop(self):
        self._running = False
        tid = self._thread_id
        if IS_WINDOWS and tid:
            try:
                user32.PostThreadMessageW(tid, WM_QUIT, 0, 0)
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.0)
        self._thread = None
        self._thread_id = None

    def _run_loop(self):
        self._thread_id = kernel32.GetCurrentThreadId()
        self._hook_proc = HOOKPROC(self._low_level_mouse_proc)
        self._hook_handle = user32.SetWindowsHookExW(WH_MOUSE_LL, self._hook_proc, None, 0)
        if not self._hook_handle:
            self._running = False
            return
        try:
            msg = wintypes.MSG()
            while self._running and user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                pass
        finally:
            if self._hook_handle:
                user32.UnhookWindowsHookEx(self._hook_handle)
                self._hook_handle = None

    def _reset_tracking(self):
        self._tracking = False
        self._activated = False
        self._is_text_stroke = False
        self._target_hwnd = 0

    def _low_level_mouse_proc(self, n_code, w_param, l_param):
        if n_code < 0 or not l_param:
            return user32.CallNextHookEx(self._hook_handle, n_code, w_param, l_param)

        info = ctypes.cast(l_param, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
        if info.flags & (LLMHF_INJECTED | LLMHF_LOWER_IL_INJECTED):
            return user32.CallNextHookEx(self._hook_handle, n_code, w_param, l_param)

        x = int(info.pt.x)
        y = int(info.pt.y)

        if w_param == WM_RBUTTONUP and self._swallow_next_rup:
            self._swallow_next_rup = False
            return 1

        if w_param == WM_RBUTTONDOWN:
            self._swallow_next_rup = False
            with self._lock:
                active = self._enabled and not self._paused
                threshold = self._threshold
                excluded = self._excluded
                text_enabled = self._text_enabled
                text_mod_vk = self._text_mod_vk
                text_session = self._text_session_active
            if not active:
                return user32.CallNextHookEx(self._hook_handle, n_code, w_param, l_param)

            hwnd = target_root_window_at(x, y)
            if hwnd and window_pid(hwnd) == self._own_pid:
                return user32.CallNextHookEx(self._hook_handle, n_code, w_param, l_param)

            if hwnd and excluded and not text_session:
                proc = process_name_for_hwnd(hwnd).casefold()
                if proc and proc in excluded:
                    return user32.CallNextHookEx(self._hook_handle, n_code, w_param, l_param)

            is_text = bool(text_enabled and (text_session or (user32.GetAsyncKeyState(text_mod_vk) & 0x8000)))
            self._tracking = True
            self._activated = False
            self._is_text_stroke = is_text
            self._start_x = self._last_x = x
            self._start_y = self._last_y = y
            self._active_threshold_sq = 36 if is_text else (threshold * threshold)
            self._target_hwnd = hwnd
            with self._lock:
                self._pending_points = []
            return 1

        if self._tracking:
            if w_param == WM_MOUSEMOVE:
                if not self._activated:
                    dx = x - self._start_x
                    dy = y - self._start_y
                    if dx * dx + dy * dy >= self._active_threshold_sq:
                        self._activated = True
                        self._last_x, self._last_y = x, y
                        with self._lock:
                            self._pending_points.append((x, y))
                        if self._is_text_stroke:
                            self.text_stroke_started.emit(self._start_x, self._start_y, self._target_hwnd)
                        else:
                            self.gesture_started.emit(self._start_x, self._start_y)
                else:
                    dx = x - self._last_x
                    dy = y - self._last_y
                    min_sq = 36 if self._is_text_stroke else 64
                    if dx * dx + dy * dy >= min_sq:
                        self._last_x, self._last_y = x, y
                        with self._lock:
                            if len(self._pending_points) < 256:
                                self._pending_points.append((x, y))
                return user32.CallNextHookEx(self._hook_handle, n_code, w_param, l_param)

            if w_param == WM_LBUTTONDOWN:
                was_active = self._activated or self._is_text_stroke
                self._reset_tracking()
                self._swallow_next_rup = True
                with self._lock:
                    self._text_session_active = False
                    self._pending_points = []
                if was_active:
                    self.gesture_cancelled.emit()
                return user32.CallNextHookEx(self._hook_handle, n_code, w_param, l_param)

            if w_param == WM_RBUTTONUP:
                was_active = self._activated
                is_text = self._is_text_stroke
                hwnd = self._target_hwnd
                self._reset_tracking()
                if was_active:
                    if user32.GetAsyncKeyState(0x1B) & 0x8000:
                        with self._lock:
                            self._text_session_active = False
                        self.gesture_cancelled.emit()
                        return 1
                    with self._lock:
                        self._pending_points.append((x, y))
                    if is_text:
                        self.text_stroke_finished.emit()
                    else:
                        self.gesture_finished.emit(hwnd)
                    return 1
                with self._lock:
                    in_session = self._text_session_active
                if in_session:
                    return 1
                threading.Thread(target=_send_right_click, daemon=True).start()
                return 1

        return user32.CallNextHookEx(self._hook_handle, n_code, w_param, l_param)


class GestureOverlay(QtWidgets.QWidget):
    """Click-through translucent HUD for directional trails, multi-stroke text gestures,
    fly-to-ball shrink animation, and ember burn-away effect.
    """

    def __init__(self, parent=None):
        flags = (
            QtCore.Qt.WindowType.Tool
            | QtCore.Qt.WindowType.FramelessWindowHint
            | QtCore.Qt.WindowType.WindowStaysOnTopHint
            | QtCore.Qt.WindowType.WindowTransparentForInput
        )
        super().__init__(parent, flags)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_QuitOnClose, False)

        # Directional gesture state
        self._points = []
        self._arrows_text = ""
        self._action_text = ""
        self._matched = False
        self._toast_text = ""

        # Multi-stroke text gesture state
        self._text_strokes = []
        self._current_text_stroke = []
        self._text_hint_title = ""
        self._text_hint_sub = ""

        # Fly-to-ball & burn-away animation state
        self._anim_mode = ""  # "", "fly", "burn"
        self._anim_start_ts = 0.0
        self._anim_duration = 0.28
        self._fly_strokes = []
        self._fly_origin = QtCore.QPointF()
        self._fly_target = QtCore.QPointF()
        self._fly_char = ""
        self._fly_action_label = ""
        self._fly_on_arrived = None
        self._burn_center = QtCore.QPointF()
        self._burn_char = ""
        self._burn_label = ""
        self._burn_particles = []

        self._show_trail = True
        self._show_label = True
        self._screen_geo = QtCore.QRect()
        self._canvas_dpr = 1.0
        self._glow_canvas = None
        self._core_canvas = None

        self._toast_timer = QtCore.QTimer(self)
        self._toast_timer.setSingleShot(True)
        self._toast_timer.setInterval(850)
        self._toast_timer.timeout.connect(self._clear_all)

        self._anim_timer = QtCore.QTimer(self)
        self._anim_timer.setInterval(16)
        self._anim_timer.timeout.connect(self._tick_animation)

    def set_display_options(self, *, show_trail, show_label):
        self._show_trail = bool(show_trail)
        self._show_label = bool(show_label)

    def _cover_screen_at(self, global_pt=None):
        pos = global_pt if global_pt is not None else QtGui.QCursor.pos()
        screen = QtGui.QGuiApplication.screenAt(pos) or QtGui.QGuiApplication.primaryScreen()
        geo = screen.geometry() if screen else QtCore.QRect(0, 0, 1920, 1080)
        if geo != self._screen_geo:
            self._screen_geo = geo
            self.setGeometry(geo)
        return pos

    def _cover_screens_for(self, pt_a, pt_b):
        sa = QtGui.QGuiApplication.screenAt(pt_a) or QtGui.QGuiApplication.primaryScreen()
        sb = QtGui.QGuiApplication.screenAt(pt_b) or sa
        ga = sa.geometry() if sa else QtCore.QRect(0, 0, 1920, 1080)
        gb = sb.geometry() if sb else ga
        geo = ga.united(gb)
        if geo != self._screen_geo:
            self._screen_geo = geo
            self.setGeometry(geo)

    def _ensure_topmost(self):
        self.raise_()
        if IS_WINDOWS:
            try:
                user32.SetWindowPos(
                    int(self.winId()), HWND_TOPMOST, 0, 0, 0, 0,
                    SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
                )
            except Exception:
                pass

    def _stop_animations(self):
        self._anim_timer.stop()
        self._anim_mode = ""
        self._fly_strokes = []
        self._fly_on_arrived = None
        self._burn_particles = []
        self._burn_char = ""
        self._burn_label = ""

    # ---- Directional stroke methods ----

    def _current_dpr(self):
        screen = QtGui.QGuiApplication.screenAt(self._screen_geo.center()) or QtGui.QGuiApplication.primaryScreen()
        dpr = float(screen.devicePixelRatio()) if screen is not None else float(self.devicePixelRatioF() or 1.0)
        return max(1.0, dpr)

    def _reset_trail_canvas(self):
        size = self._screen_geo.size()
        if size.width() <= 0 or size.height() <= 0:
            self._glow_canvas = None
            self._core_canvas = None
            return
        dpr = self._current_dpr()
        phys_size = QtCore.QSize(max(1, int(round(size.width() * dpr))), max(1, int(round(size.height() * dpr))))
        if (self._glow_canvas is None or self._core_canvas is None
                or self._glow_canvas.size() != phys_size or abs(self._canvas_dpr - dpr) > 1e-3):
            self._canvas_dpr = dpr
            self._glow_canvas = QtGui.QPixmap(phys_size)
            self._glow_canvas.setDevicePixelRatio(dpr)
            self._core_canvas = QtGui.QPixmap(phys_size)
            self._core_canvas.setDevicePixelRatio(dpr)
        self._glow_canvas.fill(QtCore.Qt.GlobalColor.transparent)
        self._core_canvas.fill(QtCore.Qt.GlobalColor.transparent)

    @staticmethod
    def _trail_style(*, matched=True, is_text=False):
        # Opaque layer colors; opacity is applied uniformly once per layer in paintEvent
        # so overlapping round caps never produce bright beads or seam artifacts.
        if is_text:
            return QtGui.QColor(56, 189, 248, 255), QtGui.QColor(186, 230, 253, 255), 9.5, 3.2, 0.28, 0.95
        if matched:
            return QtGui.QColor(56, 189, 248, 255), QtGui.QColor(125, 211, 252, 255), 10.0, 3.4, 0.27, 0.94
        return QtGui.QColor(148, 163, 184, 255), QtGui.QColor(226, 232, 240, 255), 10.0, 3.4, 0.22, 0.85

    @staticmethod
    def _build_smooth_path(pts):
        path = QtGui.QPainterPath()
        if len(pts) < 2:
            return path
        p0 = QtCore.QPointF(pts[0])
        path.moveTo(p0)
        if len(pts) == 2:
            path.lineTo(QtCore.QPointF(pts[1]))
            return path
        for i in range(1, len(pts) - 1):
            curr = QtCore.QPointF(pts[i])
            nxt = QtCore.QPointF(pts[i + 1])
            mid = QtCore.QPointF((curr.x() + nxt.x()) * 0.5, (curr.y() + nxt.y()) * 0.5)
            path.quadTo(curr, mid)
        path.lineTo(QtCore.QPointF(pts[-1]))
        return path

    def _paint_path_on_layers(self, path, *, matched=True, is_text=False):
        if self._glow_canvas is None or self._core_canvas is None:
            self._reset_trail_canvas()
        if self._glow_canvas is None or self._core_canvas is None:
            return
        glow_col, core_col, glow_w, core_w, _, _ = self._trail_style(matched=matched, is_text=is_text)
        for canvas, width, color in ((self._glow_canvas, glow_w, glow_col), (self._core_canvas, core_w, core_col)):
            painter = QtGui.QPainter(canvas)
            painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
            pen = QtGui.QPen(
                color, width,
                QtCore.Qt.PenStyle.SolidLine,
                QtCore.Qt.PenCapStyle.RoundCap,
                QtCore.Qt.PenJoinStyle.RoundJoin,
            )
            painter.setPen(pen)
            painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
            painter.drawPath(path)
            painter.end()

    def _paint_incremental_curve(self, pts, *, matched=True, is_text=False):
        """Paint only the newest smooth quadratic curve piece onto the two opaque DPR layers."""
        n = len(pts)
        if n < 2:
            return QtCore.QRect()
        path = QtGui.QPainterPath()
        if n == 2:
            a = QtCore.QPointF(pts[0])
            b = QtCore.QPointF(pts[1])
            mid = QtCore.QPointF((a.x() + b.x()) * 0.5, (a.y() + b.y()) * 0.5)
            path.moveTo(a)
            path.lineTo(mid)
            xs = (a.x(), mid.x())
            ys = (a.y(), mid.y())
        else:
            p0 = QtCore.QPointF(pts[-3])
            p1 = QtCore.QPointF(pts[-2])
            p2 = QtCore.QPointF(pts[-1])
            m1 = QtCore.QPointF((p0.x() + p1.x()) * 0.5, (p0.y() + p1.y()) * 0.5)
            m2 = QtCore.QPointF((p1.x() + p2.x()) * 0.5, (p1.y() + p2.y()) * 0.5)
            path.moveTo(m1)
            path.quadTo(p1, m2)
            xs = (m1.x(), p1.x(), m2.x())
            ys = (m1.y(), p1.y(), m2.y())
        self._paint_path_on_layers(path, matched=matched, is_text=is_text)
        pad = 16
        left = min(xs) - pad
        top = min(ys) - pad
        right = max(xs) + pad
        bottom = max(ys) + pad
        return QtCore.QRect(int(math.floor(left)), int(math.floor(top)), int(math.ceil(right - left)) + 1, int(math.ceil(bottom - top)) + 1)

    def _rebuild_directional_canvas(self):
        self._reset_trail_canvas()
        if self._glow_canvas is None or len(self._points) < 2:
            return
        path = self._build_smooth_path(self._points)
        self._paint_path_on_layers(path, matched=self._matched, is_text=False)

    def _hud_pill_dirty_rect(self):
        w = min(self.width(), 520)
        h = 120
        cx = self.width() // 2
        cy = int(self.height() * 0.44)
        return QtCore.QRect(cx - w // 2, cy - h // 2, w, h)

    def begin_stroke(self):
        self._toast_timer.stop()
        self._stop_animations()
        self._text_strokes = []
        self._current_text_stroke = []
        self._text_hint_title = ""
        self._text_hint_sub = ""
        self._toast_text = ""
        pos = self._cover_screen_at()
        self._reset_trail_canvas()
        self._points = [pos - self._screen_geo.topLeft()]
        self._arrows_text = ""
        self._action_text = ""
        self._matched = False
        if self._show_trail or self._show_label:
            if not self.isVisible():
                self.show()
            self._ensure_topmost()
            self.repaint()

    def append_stroke(self, arrows_text, action_text, matched):
        if not self._show_trail and not self._show_label:
            return
        if not self.isVisible():
            self.begin_stroke()
        pos = QtGui.QCursor.pos() - self._screen_geo.topLeft()
        matched_bool = bool(matched)
        matched_changed = matched_bool != self._matched
        hud_changed = (arrows_text != self._arrows_text) or (action_text != self._action_text) or matched_changed
        self._arrows_text = arrows_text
        self._action_text = action_text
        self._matched = matched_bool

        dirty = QtCore.QRect()
        if not self._points or (pos - self._points[-1]).manhattanLength() >= 4:
            self._points.append(pos)
            if len(self._points) > 600:
                self._points = self._points[::2]
                if self._points[-1] != pos:
                    self._points.append(pos)
            if self._show_trail and len(self._points) >= 2 and not matched_changed:
                dirty = self._paint_incremental_curve(self._points, matched=self._matched, is_text=False)

        if matched_changed:
            if self._show_trail:
                self._rebuild_directional_canvas()
            self.update()
            return

        if hud_changed and self._show_label:
            hud_rect = self._hud_pill_dirty_rect()
            dirty = dirty.united(hud_rect) if not dirty.isEmpty() else hud_rect

        if not dirty.isEmpty():
            self.update(dirty)

    # ---- Multi-stroke text gesture methods ----

    def start_text_stroke(self, *, reset_session=False, stroke_count=1):
        self._toast_timer.stop()
        self._stop_animations()
        self._points = []
        self._arrows_text = ""
        self._action_text = ""
        self._toast_text = ""
        pos = self._cover_screen_at()
        if reset_session:
            self._text_strokes = []
            self._reset_trail_canvas()
        elif self._glow_canvas is None:
            self._reset_trail_canvas()
        self._current_text_stroke = [pos - self._screen_geo.topLeft()]
        self._text_hint_title = f"文字手势 · 第 {stroke_count} 笔"
        self._text_hint_sub = "松开后可继续补画，按 Esc 取消"
        if not self.isVisible():
            self.show()
        self._ensure_topmost()
        self.repaint()

    def append_text_point(self):
        if not self.isVisible():
            return
        pos = QtGui.QCursor.pos() - self._screen_geo.topLeft()
        if not self._current_text_stroke or (pos - self._current_text_stroke[-1]).manhattanLength() >= 3:
            self._current_text_stroke.append(pos)
            if len(self._current_text_stroke) > 400:
                self._current_text_stroke = self._current_text_stroke[::2]
                if self._current_text_stroke[-1] != pos:
                    self._current_text_stroke.append(pos)
            if len(self._current_text_stroke) >= 2:
                dirty = self._paint_incremental_curve(self._current_text_stroke, is_text=True)
                if not dirty.isEmpty():
                    self.update(dirty)

    def finish_text_stroke(self, stroke_count, timeout_ms):
        dirty = self._hud_pill_dirty_rect()
        if len(self._current_text_stroke) >= 2:
            # Cap the final tail segment from last midpoint to actual pen-up point
            p_prev = QtCore.QPointF(self._current_text_stroke[-2])
            p_end = QtCore.QPointF(self._current_text_stroke[-1])
            mid = QtCore.QPointF((p_prev.x() + p_end.x()) * 0.5, (p_prev.y() + p_end.y()) * 0.5)
            tail = QtGui.QPainterPath()
            tail.moveTo(mid)
            tail.lineTo(p_end)
            self._paint_path_on_layers(tail, is_text=True)
            tail_rect = QtCore.QRect(
                int(min(mid.x(), p_end.x()) - 16), int(min(mid.y(), p_end.y()) - 16),
                int(abs(p_end.x() - mid.x()) + 33), int(abs(p_end.y() - mid.y()) + 33),
            )
            dirty = dirty.united(tail_rect)
            self._text_strokes.append(list(self._current_text_stroke))
        self._current_text_stroke = []
        self._text_hint_title = f"文字手势 · 已画 {stroke_count} 笔"
        self._text_hint_sub = f"右键可继续下一笔（{timeout_ms / 1000.0:.2f}s 后识别 · Esc 取消）"
        self.update(dirty)

    def play_fly_to_ball(self, target_global_pt, *, char_text="", action_label="", on_arrived=None):
        """Shrink all drawn text strokes and fly them smoothly to the floating ball."""
        self._toast_timer.stop()
        old_origin = self._screen_geo.topLeft()
        raw_strokes = [list(s) for s in self._text_strokes if len(s) >= 2]
        if len(self._current_text_stroke) >= 2:
            raw_strokes.append(list(self._current_text_stroke))
        self._text_strokes = []
        self._current_text_stroke = []
        self._text_hint_title = ""
        self._text_hint_sub = ""

        if not raw_strokes:
            if callable(on_arrived):
                on_arrived()
            if char_text:
                self.play_burn_effect(target_global_pt, char_text, action_label)
            else:
                self._clear_all()
            return

        # Convert strokes to global coords, expand overlay to cover both draw screen & ball screen
        global_strokes = [[pt + old_origin for pt in s] for s in raw_strokes]
        all_global = [pt for s in global_strokes for pt in s]
        gx = sum(pt.x() for pt in all_global) / len(all_global)
        gy = sum(pt.y() for pt in all_global) / len(all_global)
        self._cover_screens_for(QtCore.QPoint(int(gx), int(gy)), target_global_pt)

        new_origin = self._screen_geo.topLeft()
        strokes = [[QtCore.QPointF(pt - new_origin) for pt in s] for s in global_strokes]
        self._fly_strokes = strokes
        self._fly_origin = QtCore.QPointF(gx - new_origin.x(), gy - new_origin.y())
        self._fly_target = QtCore.QPointF(target_global_pt - new_origin)
        self._fly_char = char_text
        self._fly_action_label = action_label
        self._fly_on_arrived = on_arrived
        self._anim_mode = "fly"
        self._anim_duration = 0.38
        self._anim_start_ts = time.monotonic()
        if not self.isVisible():
            self.show()
        self._ensure_topmost()
        self._anim_timer.start()
        self.update()

    def play_burn_effect(self, target_global_pt, char_text, action_label=""):
        """Render the recognized character over the floating ball burning away into embers."""
        self._toast_timer.stop()
        self._cover_screen_at(target_global_pt)
        local_center = QtCore.QPointF(target_global_pt - self._screen_geo.topLeft())
        self._burn_center = QtCore.QPointF(local_center.x(), local_center.y())
        self._burn_char = char_text
        self._burn_label = action_label
        self._burn_particles = []
        rng = random.Random()
        for _ in range(52):
            self._burn_particles.append({
                "x": self._burn_center.x() + rng.uniform(-28.0, 28.0),
                "y": self._burn_center.y() + rng.uniform(-18.0, 24.0),
                "vx": rng.uniform(-26.0, 26.0),
                "vy": rng.uniform(-110.0, -38.0),
                "size": rng.uniform(2.2, 5.0),
                "delay": rng.uniform(0.0, 0.42),
                "life": rng.uniform(0.42, 0.85),
                "warm": rng.random(),
            })
        self._anim_mode = "burn"
        self._anim_duration = 0.95
        self._anim_start_ts = time.monotonic()
        if not self.isVisible():
            self.show()
        self._ensure_topmost()
        self._anim_timer.start()
        self.update()

    def _tick_animation(self):
        elapsed = time.monotonic() - self._anim_start_ts
        if self._anim_mode == "fly":
            if elapsed >= self._anim_duration:
                callback = self._fly_on_arrived
                char_text = self._fly_char
                action_label = self._fly_action_label
                target_global = QtCore.QPoint(
                    int(round(self._fly_target.x())) + self._screen_geo.left(),
                    int(round(self._fly_target.y())) + self._screen_geo.top(),
                )
                self._stop_animations()
                if callable(callback):
                    callback()
                if char_text:
                    self.play_burn_effect(target_global, char_text, action_label)
                else:
                    self._clear_all()
                return
            self.update()
        elif self._anim_mode == "burn":
            if elapsed >= self._anim_duration:
                self._stop_animations()
                self._clear_all()
                return
            self.update()
        else:
            self._anim_timer.stop()

    def show_toast(self, text):
        self._toast_timer.stop()
        self._stop_animations()
        self._points = []
        self._text_strokes = []
        self._current_text_stroke = []
        self._text_hint_title = ""
        self._text_hint_sub = ""
        self._arrows_text = ""
        self._action_text = ""
        if not text or not self._show_label:
            self._clear_all()
            return
        self._cover_screen_at()
        self._toast_text = text
        if not self.isVisible():
            self.show()
        self.raise_()
        self.repaint()
        self._toast_timer.start()

    def cancel(self):
        self._toast_timer.stop()
        self._stop_animations()
        self._clear_all()

    def _clear_all(self):
        self._points = []
        self._text_strokes = []
        self._current_text_stroke = []
        self._text_hint_title = ""
        self._text_hint_sub = ""
        self._arrows_text = ""
        self._action_text = ""
        self._toast_text = ""
        if self.isVisible():
            self.repaint()
            self.hide()

    def _draw_stroke_path(self, painter, pts, glow_color, core_color, glow_w=10.0, core_w=3.2):
        if len(pts) < 2:
            return
        path = self._build_smooth_path(pts)
        for width, color in ((glow_w, glow_color), (core_w, core_color)):
            pen = QtGui.QPen(
                color, width,
                QtCore.Qt.PenStyle.SolidLine,
                QtCore.Qt.PenCapStyle.RoundCap,
                QtCore.Qt.PenJoinStyle.RoundJoin,
            )
            painter.setPen(pen)
            painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
            painter.drawPath(path)

    def _blit_trail_layers(self, painter, clip, *, matched=True, is_text=False):
        if self._glow_canvas is None or self._core_canvas is None:
            return
        _, _, _, _, glow_op, core_op = self._trail_style(matched=matched, is_text=is_text)
        dpr = self._canvas_dpr
        src = QtCore.QRectF(clip.x() * dpr, clip.y() * dpr, clip.width() * dpr, clip.height() * dpr)
        dst = QtCore.QRectF(clip)
        painter.setRenderHint(QtGui.QPainter.RenderHint.SmoothPixmapTransform, True)
        painter.setOpacity(glow_op)
        painter.drawPixmap(dst, self._glow_canvas, src)
        painter.setOpacity(core_op)
        painter.drawPixmap(dst, self._core_canvas, src)
        painter.setOpacity(1.0)

    def _draw_hud_pill(self, painter, primary, secondary="", *, accent=True):
        cx = self.width() / 2.0
        cy = self.height() * 0.44
        font_main = QtGui.QFont("Segoe UI", 15, QtGui.QFont.Weight.DemiBold)
        font_sub = QtGui.QFont("Microsoft YaHei UI", 10, QtGui.QFont.Weight.Normal)
        fm_main = QtGui.QFontMetrics(font_main)
        fm_sub = QtGui.QFontMetrics(font_sub)

        text_w = max(fm_main.horizontalAdvance(primary), fm_sub.horizontalAdvance(secondary) if secondary else 0)
        pad_x = 24
        pad_y = 13
        pill_w = max(148, text_w + pad_x * 2)
        pill_h = fm_main.height() + (fm_sub.height() + 6 if secondary else 0) + pad_y * 2
        rect = QtCore.QRectF(cx - pill_w / 2.0, cy - pill_h / 2.0, pill_w, pill_h)

        painter.setPen(QtGui.QPen(QtGui.QColor(56, 189, 248, 185) if accent else QtGui.QColor(148, 163, 184, 130), 1.4))
        painter.setBrush(QtGui.QColor(15, 23, 42, 218))
        painter.drawRoundedRect(rect, 15, 15)

        painter.setFont(font_main)
        painter.setPen(QtGui.QColor(224, 242, 254) if accent else QtGui.QColor(203, 213, 225))
        if secondary:
            top_rect = QtCore.QRectF(rect.left(), rect.top() + pad_y - 2, rect.width(), fm_main.height())
            painter.drawText(top_rect, QtCore.Qt.AlignmentFlag.AlignCenter, primary)
            painter.setFont(font_sub)
            painter.setPen(QtGui.QColor(125, 211, 252) if accent else QtGui.QColor(148, 163, 184))
            bot_rect = QtCore.QRectF(rect.left(), top_rect.bottom() + 4, rect.width(), fm_sub.height())
            painter.drawText(bot_rect, QtCore.Qt.AlignmentFlag.AlignCenter, secondary)
        else:
            painter.drawText(rect, QtCore.Qt.AlignmentFlag.AlignCenter, primary)

    def paintEvent(self, _event):
        painter = QtGui.QPainter(self)
        painter.setCompositionMode(QtGui.QPainter.CompositionMode.CompositionMode_Source)
        painter.fillRect(_event.rect(), QtCore.Qt.GlobalColor.transparent)
        painter.setCompositionMode(QtGui.QPainter.CompositionMode.CompositionMode_SourceOver)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)

        # 1. Fly-to-ball shrink animation
        if self._anim_mode == "fly" and self._fly_strokes:
            raw_t = min(1.0, max(0.0, (time.monotonic() - self._anim_start_ts) / max(0.05, self._anim_duration)))
            ease = 1.0 - (1.0 - raw_t) ** 3  # OutCubic
            scale = max(0.08, 1.0 - 0.88 * ease)
            cur_cx = self._fly_origin.x() + (self._fly_target.x() - self._fly_origin.x()) * ease
            cur_cy = self._fly_origin.y() + (self._fly_target.y() - self._fly_origin.y()) * ease
            alpha = int(235 * (1.0 - 0.25 * ease))
            glow = QtGui.QColor(56, 189, 248, int(85 * (1.0 - 0.3 * ease)))
            core = QtGui.QColor(186, 230, 253, alpha)
            for stroke in self._fly_strokes:
                transformed = [
                    QtCore.QPointF(
                        cur_cx + (pt.x() - self._fly_origin.x()) * scale,
                        cur_cy + (pt.y() - self._fly_origin.y()) * scale,
                    )
                    for pt in stroke
                ]
                self._draw_stroke_path(painter, transformed, glow, core, glow_w=10.0 * scale + 2.5, core_w=3.2 * scale + 1.0)
            return

        # 2. Character burn-away ember dissipation animation over floating ball
        if self._anim_mode == "burn" and self._burn_char:
            elapsed = time.monotonic() - self._anim_start_ts
            t = min(1.0, max(0.0, elapsed / max(0.05, self._anim_duration)))
            cx = self._burn_center.x()
            cy = self._burn_center.y()

            # Soft radial warm glow pulse + expanding impact ring on floating ball
            pulse_alpha = int(175 * math.sin(min(1.0, t * 1.35) * math.pi))
            if pulse_alpha > 0:
                grad = QtGui.QRadialGradient(cx, cy, 68)
                grad.setColorAt(0.0, QtGui.QColor(255, 237, 213, pulse_alpha))
                grad.setColorAt(0.45, QtGui.QColor(251, 146, 60, int(pulse_alpha * 0.72)))
                grad.setColorAt(1.0, QtGui.QColor(234, 88, 12, 0))
                painter.setPen(QtCore.Qt.PenStyle.NoPen)
                painter.setBrush(grad)
                painter.drawEllipse(QtCore.QPointF(cx, cy), 68, 68)

            if t < 0.45:
                ring_t = t / 0.45
                ring_r = 28.0 + 44.0 * (1.0 - (1.0 - ring_t) ** 2)
                ring_a = int(210 * (1.0 - ring_t))
                painter.setPen(QtGui.QPen(QtGui.QColor(253, 186, 116, ring_a), 2.4))
                painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
                painter.drawEllipse(QtCore.QPointF(cx, cy), ring_r, ring_r)

            # Character dissolving bottom-to-top right over the floating ball
            burn_progress = min(1.0, max(0.0, (t - 0.10) / 0.65))
            char_box = QtCore.QRectF(cx - 58, cy - 42, 116, 80)
            if burn_progress < 1.0:
                remain_h = char_box.height() * (1.0 - burn_progress)
                clip_rect = QtCore.QRectF(char_box.left(), char_box.top(), char_box.width(), remain_h)
                painter.save()
                painter.setClipRect(clip_rect)
                font_char = QtGui.QFont("Microsoft YaHei UI", 36, QtGui.QFont.Weight.Bold)
                painter.setFont(font_char)
                # Outer warm glow
                painter.setPen(QtGui.QColor(249, 115, 22, int(225 * (1.0 - burn_progress * 0.35))))
                painter.drawText(char_box.adjusted(0, 2, 0, 2), QtCore.Qt.AlignmentFlag.AlignCenter, self._burn_char)
                # Bright white-gold core
                painter.setPen(QtGui.QColor(255, 251, 235, int(250 * (1.0 - burn_progress * 0.25))))
                painter.drawText(char_box, QtCore.Qt.AlignmentFlag.AlignCenter, self._burn_char)
                painter.restore()

                # Glowing ember line along the active burn edge
                edge_y = char_box.top() + remain_h
                edge_pen = QtGui.QPen(QtGui.QColor(254, 215, 170, int(235 * (1.0 - burn_progress))), 2.6)
                painter.setPen(edge_pen)
                painter.drawLine(QtCore.QPointF(cx - 28, edge_y), QtCore.QPointF(cx + 28, edge_y))

            # Rising ember particles
            painter.setPen(QtCore.Qt.PenStyle.NoPen)
            for p in self._burn_particles:
                dt = elapsed - p["delay"]
                if dt <= 0.0 or dt >= p["life"]:
                    continue
                pt_t = dt / p["life"]
                px = p["x"] + p["vx"] * dt + math.sin(dt * 9.0 + p["warm"] * 6.0) * 5.0
                py = p["y"] + p["vy"] * dt
                r = p["size"] * (1.0 - 0.65 * pt_t)
                a = int(250 * (1.0 - pt_t) ** 1.35)
                if pt_t < 0.35:
                    col = QtGui.QColor(255, 251, 235, a)
                elif pt_t < 0.72:
                    col = QtGui.QColor(251, 146, 60, a)
                else:
                    col = QtGui.QColor(220, 38, 38, int(a * 0.8))
                painter.setBrush(col)
                painter.drawEllipse(QtCore.QPointF(px, py), r, r)

            # Action feedback caption clamped inside screen bounds
            if self._burn_label:
                fade = 1.0 if t < 0.72 else max(0.0, (1.0 - t) / 0.28)
                font_lbl = QtGui.QFont("Microsoft YaHei UI", 10, QtGui.QFont.Weight.DemiBold)
                fm = QtGui.QFontMetrics(font_lbl)
                lw = fm.horizontalAdvance(self._burn_label) + 24
                lh = fm.height() + 10
                lx = max(10.0, min(float(self.width()) - lw - 10.0, cx - lw / 2.0))
                ly = cy + 48.0 if (cy + 48.0 + lh + 10.0) <= self.height() else max(10.0, cy - 48.0 - lh)
                lrect = QtCore.QRectF(lx, ly, lw, lh)
                painter.setPen(QtGui.QPen(QtGui.QColor(251, 146, 60, int(195 * fade)), 1.2))
                painter.setBrush(QtGui.QColor(15, 23, 42, int(220 * fade)))
                painter.drawRoundedRect(lrect, 10, 10)
                painter.setFont(font_lbl)
                painter.setPen(QtGui.QColor(255, 237, 213, int(245 * fade)))
                painter.drawText(lrect, QtCore.Qt.AlignmentFlag.AlignCenter, self._burn_label)
            return

        # 3. Live multi-stroke text gesture canvas (O(1) HiDPI dual-layer blit)
        if self._text_strokes or self._current_text_stroke:
            self._blit_trail_layers(painter, _event.rect(), is_text=True)
            if self._show_label and self._text_hint_title:
                self._draw_hud_pill(painter, self._text_hint_title, self._text_hint_sub, accent=True)
            return

        # 4. Directional gesture trail (O(1) HiDPI dual-layer blit) & HUD pill
        if self._show_trail and len(self._points) >= 2:
            self._blit_trail_layers(painter, _event.rect(), matched=self._matched, is_text=False)

        if self._show_label and (self._arrows_text or self._toast_text):
            if self._toast_text:
                self._draw_hud_pill(painter, self._toast_text, "", accent=True)
            else:
                self._draw_hud_pill(painter, self._arrows_text, self._action_text or "未绑定手势", accent=self._matched)


class MouseGestureController(QtCore.QObject):
    """Coordinates settings, 60Hz frame-paced directional & multi-stroke text gestures, HUD, and actions."""

    def __init__(self, workbench, settings=None, parent=None):
        super().__init__(parent)
        self.workbench = workbench
        self._settings = normalize_gesture_settings(settings)
        self._rule_map = {}
        self._paused = False
        self._tracker = None

        # Multi-stroke text gesture session state
        self._text_active = False
        self._text_drawing = False
        self._text_target_hwnd = 0
        self._text_raw_strokes = []
        self._text_current_raw = []
        self._candidate_menu = None

        self._overlay = GestureOverlay()
        self._frame_timer = QtCore.QTimer(self)
        self._frame_timer.setInterval(16)
        self._frame_timer.timeout.connect(self._on_frame_tick)

        self._text_timer = QtCore.QTimer(self)
        self._text_timer.setSingleShot(True)
        self._text_timer.timeout.connect(self._on_text_timeout)

        self._hook = MouseGestureHook(self)
        self._hook.gesture_started.connect(self._on_started)
        self._hook.gesture_finished.connect(self._on_finished)
        self._hook.gesture_cancelled.connect(self._on_cancelled)
        self._hook.text_stroke_started.connect(self._on_text_stroke_started)
        self._hook.text_stroke_finished.connect(self._on_text_stroke_finished)
        self.apply_settings(self._settings)

    def start(self):
        if IS_WINDOWS and self._settings["enabled"] and not self._paused:
            self._hook.start()

    def stop(self):
        self._frame_timer.stop()
        self._text_timer.stop()
        self._tracker = None
        self._reset_text_session()
        self._hook.stop()
        self._overlay.cancel()
        self._overlay.close()
        self._overlay.deleteLater()

    def apply_settings(self, raw_settings):
        self._settings = normalize_gesture_settings(raw_settings)
        self._rule_map = {
            row["gesture"]: row
            for row in self._settings["rules"]
            if row.get("enabled", True)
        }
        tg = self._settings["text_gestures"]
        self._overlay.set_display_options(
            show_trail=self._settings["show_trail"],
            show_label=self._settings["show_label"],
        )
        self._hook.configure(
            enabled=self._settings["enabled"],
            paused=self._paused,
            threshold=self._settings["threshold"],
            excluded_apps=self._settings["excluded_apps"],
            text_enabled=tg["enabled"],
            text_modifier=tg["trigger_modifier"],
        )
        if IS_WINDOWS:
            if self._settings["enabled"] and not self._paused:
                self._hook.start()
            else:
                self._frame_timer.stop()
                self._text_timer.stop()
                self._tracker = None
                self._reset_text_session()
                self._overlay.cancel()
                self._hook.stop()

    def is_enabled(self):
        return bool(self._settings["enabled"])

    def is_paused(self):
        return bool(self._paused)

    def toggle_paused(self):
        self._paused = not self._paused
        self.apply_settings(self._settings)
        return self._paused

    def _floating_ball_target(self):
        win = getattr(self.workbench, "window", None)
        if win is not None and win.isVisible():
            if getattr(win, "orbit", None) is not None:
                center = win.orbit.ball.center()
                return QtCore.QPoint(int(round(center.x())), int(round(center.y())))
            if getattr(win, "anchor", None) is not None:
                return QtCore.QPoint(win.anchor)
            return win.frameGeometry().center()
        return QtGui.QCursor.pos()

    def _reset_text_session(self):
        self._text_timer.stop()
        self._text_active = False
        self._text_drawing = False
        self._text_target_hwnd = 0
        self._text_raw_strokes = []
        self._text_current_raw = []
        self._hook.set_text_session_active(False)

    # ---- Directional gesture handlers ----

    def _on_started(self, start_x, start_y):
        if self._text_active:
            self._reset_text_session()
        self._tracker = GestureTracker(
            start_x,
            start_y,
            threshold=self._settings["threshold"],
            allow_diagonals=self._settings["allow_diagonals"],
        )
        self._tracker.activated = True
        self._overlay.begin_stroke()
        self._frame_timer.start()
        self._on_frame_tick()

    def _drain_into_tracker(self):
        if self._tracker is None:
            return False
        pts = self._hook.drain_points()
        if not pts:
            return False
        self._tracker.feed_batch(pts)
        return True

    def _on_frame_tick(self):
        if IS_WINDOWS and (user32.GetAsyncKeyState(0x1B) & 0x8000):
            self._hook.cancel_active_stroke()
            self._on_cancelled()
            return

        if self._text_active:
            if self._text_drawing:
                pts = self._hook.drain_points()
                if pts:
                    self._text_current_raw.extend(pts)
                    self._overlay.append_text_point()
            return

        if self._tracker is None:
            self._frame_timer.stop()
            return
        if not self._drain_into_tracker():
            return
        if self._tracker.invalidated:
            self._overlay.append_stroke("···", "无效手势（Esc 取消）", False)
            return
        code = self._tracker.code
        arrows = format_gesture_arrows(code)
        rule = self._rule_map.get(code)
        label = describe_rule(rule) if rule else ""
        self._overlay.append_stroke(arrows, label, bool(rule))

    def _on_cancelled(self):
        self._frame_timer.stop()
        self._tracker = None
        self._reset_text_session()
        self._hook.drain_points()
        self._overlay.cancel()

    def _on_finished(self, hwnd):
        self._frame_timer.stop()
        self._drain_into_tracker()
        tracker = self._tracker
        self._tracker = None
        if tracker is None or tracker.invalidated:
            self._overlay.cancel()
            return
        code = tracker.code
        rule = self._rule_map.get(code)
        if not rule:
            self._overlay.cancel()
            return
        feedback = execute_gesture_action(
            rule["action"],
            hwnd=hwnd,
            shortcut=rule.get("shortcut", ""),
            workbench=self.workbench,
        )
        if feedback:
            self._overlay.show_toast(feedback)
        else:
            self._overlay.cancel()

    # ---- Multi-stroke text gesture handlers ----

    def _dismiss_ball_candidates(self):
        win = getattr(self.workbench, "window", None)
        if win is not None and hasattr(win, "dismiss_gesture_candidates"):
            win.dismiss_gesture_candidates()

    def _on_text_stroke_started(self, start_x, start_y, hwnd):
        self._dismiss_ball_candidates()
        self._tracker = None
        self._text_timer.stop()
        is_new_session = not self._text_active
        if is_new_session:
            self._text_active = True
            self._text_target_hwnd = hwnd
            self._text_raw_strokes = []
            self._hook.set_text_session_active(True)
        self._text_drawing = True
        self._text_current_raw = [(start_x, start_y)]
        stroke_num = len(self._text_raw_strokes) + 1
        self._overlay.start_text_stroke(reset_session=is_new_session, stroke_count=stroke_num)
        self._frame_timer.start()

    def _on_text_stroke_finished(self):
        if not self._text_active:
            return
        pts = self._hook.drain_points()
        if pts:
            self._text_current_raw.extend(pts)
        if len(self._text_current_raw) >= 2:
            self._text_raw_strokes.append(list(self._text_current_raw))
        self._text_current_raw = []
        self._text_drawing = False
        timeout_ms = self._settings["text_gestures"]["stroke_timeout_ms"]
        self._overlay.finish_text_stroke(len(self._text_raw_strokes), timeout_ms)
        self._text_timer.start(timeout_ms)

    def _execute_text_template(self, tpl, hwnd):
        return execute_gesture_action(
            tpl["action"],
            hwnd=hwnd,
            shortcut=tpl.get("shortcut", ""),
            workbench=self.workbench,
        )

    def _show_candidate_menu(self, candidates, hwnd, target_pt):
        win = getattr(self.workbench, "window", None)
        if win is not None and win.isVisible() and hasattr(win, "show_gesture_candidates"):
            items = []
            for score, tpl in candidates:
                pct = int(round(score * 100))
                short_action = describe_rule(tpl)
                label = f"{tpl['name']}·{short_action} {pct}%"
                items.append((
                    label,
                    lambda t=tpl, h=hwnd: self._run_candidate(t, h, self._floating_ball_target()),
                ))
            win.show_gesture_candidates(items)
            return

        menu = QtWidgets.QMenu(None)
        menu.setWindowFlags(menu.windowFlags() | QtCore.Qt.WindowType.WindowStaysOnTopHint)
        header = menu.addAction("识别结果较接近，请选择操作：")
        header.setEnabled(False)
        for score, tpl in candidates:
            pct = int(round(score * 100))
            label = f"「{tpl['name']}」{describe_rule(tpl)}  ({pct}%)"
            menu.addAction(
                label,
                lambda _checked=False, t=tpl, h=hwnd, pt=target_pt: self._run_candidate(t, h, pt),
            )
        menu.addSeparator()
        menu.addAction("取消")
        self._candidate_menu = menu
        menu.popup(target_pt + QtCore.QPoint(18, 18))

    def _run_candidate(self, tpl, hwnd, target_pt):
        feedback = self._execute_text_template(tpl, hwnd)
        self._overlay.play_burn_effect(target_pt, tpl["name"], feedback or describe_rule(tpl))

    def _on_text_timeout(self):
        self._frame_timer.stop()
        strokes = list(self._text_raw_strokes)
        hwnd = self._text_target_hwnd
        self._reset_text_session()
        if not strokes:
            self._overlay.cancel()
            return

        templates = self._settings["text_gestures"]["templates"]
        matches = match_text_gesture(strokes, templates)
        if not matches or matches[0][0] < 0.45:
            self._overlay.show_toast("未识别到匹配的文字手势")
            return

        target_pt = self._floating_ball_target()
        top_score, top_tpl = matches[0]
        second_score = matches[1][0] if len(matches) > 1 else 0.0
        is_confident = top_score >= 0.72 and (len(matches) == 1 or (top_score - second_score) >= 0.08)

        if is_confident:
            action_label = describe_rule(top_tpl)
            self._overlay.play_fly_to_ball(
                target_pt,
                char_text=top_tpl["name"],
                action_label=action_label,
                on_arrived=lambda t=top_tpl, h=hwnd: self._execute_text_template(t, h),
            )
        else:
            candidates = [(s, t) for s, t in matches[:3] if s >= 0.45]
            self._overlay.play_fly_to_ball(
                target_pt,
                char_text="",
                on_arrived=lambda c=candidates, h=hwnd, pt=target_pt: self._show_candidate_menu(c, h, pt),
            )
