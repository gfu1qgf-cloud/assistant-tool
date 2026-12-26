"""Configuration schema, WGestures-compatible 8-direction presets, and action catalog."""

VALID_ARROWS = frozenset({"↑", "↓", "←", "→", "↖", "↗", "↙", "↘"})

# Multi-character aliases (checked before single-letter U/D/L/R)
_MULTI_ALIASES = (
    ("NW", "↖"),
    ("NE", "↗"),
    ("SW", "↙"),
    ("SE", "↘"),
)

_SINGLE_ALIASES = {
    "U": "↑",
    "D": "↓",
    "L": "←",
    "R": "→",
    "7": "↖",
    "9": "↗",
    "1": "↙",
    "3": "↘",
}

# (action_id, display_name, category)
GESTURE_ACTIONS = (
    # Window management (WGestures full window action set)
    ("window_toggle_topmost", "窗口置顶 / 取消置顶", "窗口"),
    ("window_maximize_restore", "窗口最大化 / 还原", "窗口"),
    ("window_minimize", "最小化窗口", "窗口"),
    ("window_close", "关闭窗口", "窗口"),
    ("window_snap_left", "窗口贴靠左半屏", "窗口"),
    ("window_snap_right", "窗口贴靠右半屏", "窗口"),
    ("window_switch_prev", "切换上一个窗口 (Alt+Tab)", "窗口"),
    ("window_show_desktop", "显示桌面 (Win+D)", "窗口"),
    ("window_task_view", "任务视图 (Win+Tab)", "窗口"),
    ("window_opacity_toggle", "切换窗口半透明", "窗口"),
    # Browser & Tabs
    ("browser_back", "后退 (Alt+←)", "浏览与标签"),
    ("browser_forward", "前进 (Alt+→)", "浏览与标签"),
    ("tab_close", "关闭当前标签页 (Ctrl+W)", "浏览与标签"),
    ("tab_reopen", "恢复关闭的标签页 (Ctrl+Shift+T)", "浏览与标签"),
    ("tab_prev", "上一个标签页 (Ctrl+Shift+Tab)", "浏览与标签"),
    ("tab_next", "下一个标签页 (Ctrl+Tab)", "浏览与标签"),
    ("tab_new", "新建标签页 (Ctrl+T)", "浏览与标签"),
    ("page_refresh", "刷新页面 (F5)", "浏览与标签"),
    # Editing
    ("edit_copy", "复制 (Ctrl+C)", "编辑"),
    ("edit_paste", "粘贴 (Ctrl+V)", "编辑"),
    ("edit_undo", "撤销 (Ctrl+Z)", "编辑"),
    ("edit_redo", "重做 (Ctrl+Y)", "编辑"),
    # Media & Volume
    ("media_play_pause", "播放 / 暂停媒体", "媒体"),
    ("volume_mute", "静音 / 取消静音", "媒体"),
    ("volume_up", "音量增大", "媒体"),
    ("volume_down", "音量减小", "媒体"),
    # Workbench built-ins
    ("workbench_locate", "找回悬浮球", "悬浮球"),
    ("workbench_raise_main", "唤起 / 启动主程序", "悬浮球"),
    ("workbench_clipboard_qr", "剪贴板文字转二维码", "悬浮球"),
    # Custom shortcut
    ("custom_shortcut", "自定义快捷键…", "自定义"),
)

GESTURE_ACTION_LABELS = {action_id: label for action_id, label, _cat in GESTURE_ACTIONS}
VALID_ACTION_IDS = frozenset(GESTURE_ACTION_LABELS)

DEFAULT_EXCLUDED_APPS = (
    "Resolve.exe",
    "Photoshop.exe",
    "AfterFX.exe",
    "Adobe Premiere Pro.exe",
    "Blender.exe",
)

# Authentic WGestures default gesture bindings (8-direction including diagonals)
DEFAULT_GESTURE_RULES = (
    {"gesture": "↗", "action": "window_maximize_restore", "shortcut": "", "enabled": True},
    {"gesture": "↙", "action": "window_minimize", "shortcut": "", "enabled": True},
    {"gesture": "↘", "action": "window_show_desktop", "shortcut": "", "enabled": True},
    {"gesture": "↖", "action": "window_opacity_toggle", "shortcut": "", "enabled": True},
    {"gesture": "↑→↑", "action": "window_toggle_topmost", "shortcut": "", "enabled": True},
    {"gesture": "↓←", "action": "window_close", "shortcut": "", "enabled": True},
    {"gesture": "→↓→", "action": "window_switch_prev", "shortcut": "", "enabled": True},
    {"gesture": "↑", "action": "edit_copy", "shortcut": "", "enabled": True},
    {"gesture": "↓", "action": "edit_paste", "shortcut": "", "enabled": True},
    {"gesture": "←", "action": "browser_back", "shortcut": "", "enabled": True},
    {"gesture": "→", "action": "browser_forward", "shortcut": "", "enabled": True},
    {"gesture": "↓→", "action": "tab_close", "shortcut": "", "enabled": True},
    {"gesture": "→←", "action": "tab_reopen", "shortcut": "", "enabled": True},
    {"gesture": "↑←", "action": "tab_prev", "shortcut": "", "enabled": True},
    {"gesture": "↑→", "action": "tab_next", "shortcut": "", "enabled": True},
    {"gesture": "↓↑", "action": "page_refresh", "shortcut": "", "enabled": True},
)


def normalize_gesture_code(raw):
    """Normalize arrow symbols or text aliases (U/D/L/R/NW/NE/SW/SE/7/9/1/3) into canonical arrow string."""
    text = str(raw or "").strip().upper().replace(" ", "")
    for token, arrow in _MULTI_ALIASES:
        text = text.replace(token, arrow)
    out = []
    for ch in text:
        arrow = ch if ch in VALID_ARROWS else _SINGLE_ALIASES.get(ch)
        if arrow and (not out or out[-1] != arrow):
            out.append(arrow)
        if len(out) >= 4:
            break
    return "".join(out)


def format_gesture_arrows(code):
    normalized = normalize_gesture_code(code)
    return " ".join(normalized)


def describe_rule(rule):
    action_id = rule.get("action", "")
    if action_id == "custom_shortcut":
        sc = str(rule.get("shortcut") or "").strip()
        return f"快捷键 {sc}" if sc else "自定义快捷键"
    return GESTURE_ACTION_LABELS.get(action_id, action_id)


def default_gesture_settings():
    from .text_gesture import default_text_gesture_settings
    return {
        "enabled": True,
        "allow_diagonals": True,
        "threshold": 16,
        "show_trail": True,
        "show_label": True,
        "excluded_apps": list(DEFAULT_EXCLUDED_APPS),
        "rules": [dict(row) for row in DEFAULT_GESTURE_RULES],
        "text_gestures": default_text_gesture_settings(),
    }


def normalize_gesture_settings(raw):
    from .text_gesture import normalize_text_gesture_settings
    defaults = default_gesture_settings()
    if not isinstance(raw, dict):
        return defaults
    enabled = bool(raw.get("enabled", defaults["enabled"]))
    allow_diagonals = bool(raw.get("allow_diagonals", defaults["allow_diagonals"]))
    try:
        threshold = max(10, min(60, int(raw.get("threshold", defaults["threshold"]))))
    except (TypeError, ValueError):
        threshold = defaults["threshold"]
    show_trail = bool(raw.get("show_trail", defaults["show_trail"]))
    show_label = bool(raw.get("show_label", defaults["show_label"]))

    raw_excluded = raw.get("excluded_apps")
    if isinstance(raw_excluded, list):
        excluded = []
        seen = set()
        for entry in raw_excluded:
            name = str(entry or "").strip()
            if name and name.casefold() not in seen:
                seen.add(name.casefold())
                excluded.append(name)
    else:
        excluded = list(DEFAULT_EXCLUDED_APPS)

    raw_rules = raw.get("rules")
    if isinstance(raw_rules, list):
        rules = []
        seen_codes = set()
        for entry in raw_rules:
            if not isinstance(entry, dict):
                continue
            code = normalize_gesture_code(entry.get("gesture"))
            action = str(entry.get("action") or "").strip()
            if not code or action not in VALID_ACTION_IDS or code in seen_codes:
                continue
            seen_codes.add(code)
            rules.append({
                "gesture": code,
                "action": action,
                "shortcut": str(entry.get("shortcut") or "").strip()[:64],
                "enabled": bool(entry.get("enabled", True)),
            })
    else:
        rules = [dict(row) for row in DEFAULT_GESTURE_RULES]

    return {
        "enabled": enabled,
        "allow_diagonals": allow_diagonals,
        "threshold": threshold,
        "show_trail": show_trail,
        "show_label": show_label,
        "excluded_apps": excluded,
        "rules": rules,
        "text_gestures": normalize_text_gesture_settings(raw.get("text_gestures")),
    }
