"""Local Win32 global mouse gesture engine and HUD overlay for the Quick Workbench companion.

Strictly local and transparent: uses Windows native WH_MOUSE_LL + SendInput via ctypes
and a click-through Qt HUD overlay. Zero network access, zero third-party binaries.
"""
import ctypes
from ctypes import wintypes
import math
import os
from pathlib import Path
import threading

from qt_compat import QtCore, QtGui, QtWidgets
from .gesture_config import (
    describe_rule,
    format_gesture_arrows,
    normalize_gesture_settings,
)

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


class MouseGestureHook(QtCore.QObject):
    """Ultra-lightweight Win32 WH_MOUSE_LL listener (O(1) per mouse-move, zero hook lag)."""

    gesture_started = QtCore.Signal(int, int)
    gesture_finished = QtCore.Signal(int)
    gesture_cancelled = QtCore.Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._own_pid = os.getpid()
        self._lock = threading.Lock()
        self._enabled = True
        self._paused = False
        self._threshold = 16
        self._excluded = frozenset()
        self._pending_points = []

        self._thread = None
        self._thread_id = None
        self._hook_handle = None
        self._hook_proc = None
        self._running = False

        # Hook-thread-only tracking state (tiny integer ops only)
        self._tracking = False
        self._activated = False
        self._swallow_next_rup = False
        self._start_x = 0
        self._start_y = 0
        self._last_x = 0
        self._last_y = 0
        self._active_threshold_sq = 256
        self._target_hwnd = 0

    def configure(self, *, enabled, paused, threshold, excluded_apps):
        with self._lock:
            self._enabled = bool(enabled)
            self._paused = bool(paused)
            self._threshold = max(10, min(60, int(threshold)))
            self._excluded = frozenset(str(app).casefold() for app in excluded_apps if app)

    def cancel_active_stroke(self):
        """Cancel an in-progress gesture from the UI thread (e.g. when Esc is pressed)."""
        self._tracking = False
        self._activated = False
        self._swallow_next_rup = True
        self._target_hwnd = 0
        with self._lock:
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
            if not active:
                return user32.CallNextHookEx(self._hook_handle, n_code, w_param, l_param)

            hwnd = target_root_window_at(x, y)
            if hwnd and window_pid(hwnd) == self._own_pid:
                return user32.CallNextHookEx(self._hook_handle, n_code, w_param, l_param)

            if hwnd and excluded:
                proc = process_name_for_hwnd(hwnd).casefold()
                if proc and proc in excluded:
                    return user32.CallNextHookEx(self._hook_handle, n_code, w_param, l_param)

            self._tracking = True
            self._activated = False
            self._start_x = self._last_x = x
            self._start_y = self._last_y = y
            self._active_threshold_sq = threshold * threshold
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
                        self.gesture_started.emit(self._start_x, self._start_y)
                else:
                    dx = x - self._last_x
                    dy = y - self._last_y
                    if dx * dx + dy * dy >= 64:
                        self._last_x, self._last_y = x, y
                        with self._lock:
                            if len(self._pending_points) < 256:
                                self._pending_points.append((x, y))
                return user32.CallNextHookEx(self._hook_handle, n_code, w_param, l_param)

            if w_param == WM_LBUTTONDOWN:
                was_active = self._activated
                self._reset_tracking()
                self._swallow_next_rup = True
                with self._lock:
                    self._pending_points = []
                if was_active:
                    self.gesture_cancelled.emit()
                return user32.CallNextHookEx(self._hook_handle, n_code, w_param, l_param)

            if w_param == WM_RBUTTONUP:
                was_active = self._activated
                hwnd = self._target_hwnd
                self._reset_tracking()
                if was_active:
                    if user32.GetAsyncKeyState(0x1B) & 0x8000:
                        self.gesture_cancelled.emit()
                        return 1
                    with self._lock:
                        self._pending_points.append((x, y))
                    self.gesture_finished.emit(hwnd)
                    return 1
                threading.Thread(target=_send_right_click, daemon=True).start()
                return 1

        return user32.CallNextHookEx(self._hook_handle, n_code, w_param, l_param)


class GestureOverlay(QtWidgets.QWidget):
    """Click-through translucent HUD rendering glowing gesture trails and action badges."""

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

        self._points = []
        self._arrows_text = ""
        self._action_text = ""
        self._matched = False
        self._toast_text = ""
        self._show_trail = True
        self._show_label = True
        self._screen_geo = QtCore.QRect()

        self._toast_timer = QtCore.QTimer(self)
        self._toast_timer.setSingleShot(True)
        self._toast_timer.setInterval(850)
        self._toast_timer.timeout.connect(self._clear_all)

    def set_display_options(self, *, show_trail, show_label):
        self._show_trail = bool(show_trail)
        self._show_label = bool(show_label)

    def _cover_cursor_screen(self):
        pos = QtGui.QCursor.pos()
        screen = QtGui.QGuiApplication.screenAt(pos) or QtGui.QGuiApplication.primaryScreen()
        geo = screen.geometry() if screen else QtCore.QRect(0, 0, 1920, 1080)
        if geo != self._screen_geo:
            self._screen_geo = geo
            self.setGeometry(geo)
        return pos

    def begin_stroke(self):
        self._toast_timer.stop()
        self._toast_text = ""
        pos = self._cover_cursor_screen()
        self._points = [pos - self._screen_geo.topLeft()]
        self._arrows_text = ""
        self._action_text = ""
        self._matched = False
        if self._show_trail or self._show_label:
            if not self.isVisible():
                self.show()
            self.raise_()
            self.repaint()

    def append_stroke(self, arrows_text, action_text, matched):
        if not self._show_trail and not self._show_label:
            return
        if not self.isVisible():
            self.begin_stroke()
        pos = QtGui.QCursor.pos() - self._screen_geo.topLeft()
        if not self._points or (pos - self._points[-1]).manhattanLength() >= 4:
            self._points.append(pos)
            if len(self._points) > 160:
                self._points = self._points[-160:]
        self._arrows_text = arrows_text
        self._action_text = action_text
        self._matched = bool(matched)
        self.update()

    def show_toast(self, text):
        self._toast_timer.stop()
        self._points = []
        self._arrows_text = ""
        self._action_text = ""
        if not text or not self._show_label:
            self._clear_all()
            return
        self._cover_cursor_screen()
        self._toast_text = text
        if not self.isVisible():
            self.show()
        self.raise_()
        self.repaint()
        self._toast_timer.start()

    def cancel(self):
        self._toast_timer.stop()
        self._clear_all()

    def _clear_all(self):
        self._points = []
        self._arrows_text = ""
        self._action_text = ""
        self._toast_text = ""
        if self.isVisible():
            # Flush a clean transparent frame into Windows DWM backing store before hiding
            self.repaint()
            self.hide()

    def paintEvent(self, _event):
        painter = QtGui.QPainter(self)
        painter.setCompositionMode(QtGui.QPainter.CompositionMode.CompositionMode_Source)
        painter.fillRect(self.rect(), QtCore.Qt.GlobalColor.transparent)
        painter.setCompositionMode(QtGui.QPainter.CompositionMode.CompositionMode_SourceOver)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)

        # Glowing neon cyan trail (matches floating ball aesthetic)
        if self._show_trail and len(self._points) >= 2:
            path = QtGui.QPainterPath()
            path.moveTo(QtCore.QPointF(self._points[0]))
            for pt in self._points[1:]:
                path.lineTo(QtCore.QPointF(pt))
            glow_color = QtGui.QColor(56, 189, 248, 70) if self._matched else QtGui.QColor(148, 163, 184, 55)
            core_color = QtGui.QColor(125, 211, 252, 235) if self._matched else QtGui.QColor(226, 232, 240, 210)
            for width, color in ((11.0, glow_color), (3.4, core_color)):
                pen = QtGui.QPen(color, width, QtCore.Qt.PenStyle.SolidLine, QtCore.Qt.PenCapStyle.RoundCap, QtCore.Qt.PenJoinStyle.RoundJoin)
                painter.setPen(pen)
                painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
                painter.drawPath(path)

        # Center HUD pill (live gesture preview or post-action toast)
        if self._show_label and (self._arrows_text or self._toast_text):
            cx = self.width() / 2.0
            cy = self.height() * 0.44
            if self._toast_text:
                primary = self._toast_text
                secondary = ""
            else:
                primary = self._arrows_text
                secondary = self._action_text or "未绑定手势"

            font_main = QtGui.QFont("Segoe UI", 16, QtGui.QFont.Weight.DemiBold)
            font_sub = QtGui.QFont("Microsoft YaHei UI", 11, QtGui.QFont.Weight.Normal)
            fm_main = QtGui.QFontMetrics(font_main)
            fm_sub = QtGui.QFontMetrics(font_sub)

            text_w = max(fm_main.horizontalAdvance(primary), fm_sub.horizontalAdvance(secondary) if secondary else 0)
            pad_x = 26
            pad_y = 14
            pill_w = max(140, text_w + pad_x * 2)
            pill_h = fm_main.height() + (fm_sub.height() + 6 if secondary else 0) + pad_y * 2
            rect = QtCore.QRectF(cx - pill_w / 2.0, cy - pill_h / 2.0, pill_w, pill_h)

            painter.setPen(QtGui.QPen(QtGui.QColor(56, 189, 248, 185) if (self._matched or self._toast_text) else QtGui.QColor(148, 163, 184, 130), 1.4))
            painter.setBrush(QtGui.QColor(15, 23, 42, 218))
            painter.drawRoundedRect(rect, 16, 16)

            painter.setFont(font_main)
            painter.setPen(QtGui.QColor(224, 242, 254) if (self._matched or self._toast_text) else QtGui.QColor(203, 213, 225))
            if secondary:
                top_rect = QtCore.QRectF(rect.left(), rect.top() + pad_y - 2, rect.width(), fm_main.height())
                painter.drawText(top_rect, QtCore.Qt.AlignmentFlag.AlignCenter, primary)
                painter.setFont(font_sub)
                painter.setPen(QtGui.QColor(125, 211, 252) if self._matched else QtGui.QColor(148, 163, 184))
                bot_rect = QtCore.QRectF(rect.left(), top_rect.bottom() + 4, rect.width(), fm_sub.height())
                painter.drawText(bot_rect, QtCore.Qt.AlignmentFlag.AlignCenter, secondary)
            else:
                painter.drawText(rect, QtCore.Qt.AlignmentFlag.AlignCenter, primary)


class MouseGestureController(QtCore.QObject):
    """Coordinates settings, 60Hz frame-paced recognition, Win32 hook, HUD overlay, and actions."""

    def __init__(self, workbench, settings=None, parent=None):
        super().__init__(parent)
        self.workbench = workbench
        self._settings = normalize_gesture_settings(settings)
        self._rule_map = {}
        self._paused = False
        self._tracker = None
        self._overlay = GestureOverlay()
        self._frame_timer = QtCore.QTimer(self)
        self._frame_timer.setInterval(16)
        self._frame_timer.timeout.connect(self._on_frame_tick)
        self._hook = MouseGestureHook(self)
        self._hook.gesture_started.connect(self._on_started)
        self._hook.gesture_finished.connect(self._on_finished)
        self._hook.gesture_cancelled.connect(self._on_cancelled)
        self.apply_settings(self._settings)

    def start(self):
        if IS_WINDOWS and self._settings["enabled"] and not self._paused:
            self._hook.start()

    def stop(self):
        self._frame_timer.stop()
        self._tracker = None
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
        self._overlay.set_display_options(
            show_trail=self._settings["show_trail"],
            show_label=self._settings["show_label"],
        )
        self._hook.configure(
            enabled=self._settings["enabled"],
            paused=self._paused,
            threshold=self._settings["threshold"],
            excluded_apps=self._settings["excluded_apps"],
        )
        if IS_WINDOWS:
            if self._settings["enabled"] and not self._paused:
                self._hook.start()
            else:
                self._frame_timer.stop()
                self._tracker = None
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

    def _on_started(self, start_x, start_y):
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
        for x, y in pts:
            self._tracker.feed(x, y)
        return True

    def _on_frame_tick(self):
        if self._tracker is None:
            self._frame_timer.stop()
            return
        if IS_WINDOWS and (user32.GetAsyncKeyState(0x1B) & 0x8000):
            self._hook.cancel_active_stroke()
            self._on_cancelled()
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
