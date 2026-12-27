"""Unified Light / Dark theme system for the batch video workspace."""
import ctypes
from pathlib import Path
import sys
import tempfile
from app_paths import DATA_ROOT as APP_ROOT
from model.AppDataStorage import data_directory, data_file
from qt_compat import QtCore, QtGui, QtWidgets

THEME_FILENAME = "ui_theme.json"
VALID_THEMES = ("light", "dark")


def _hex_to_colorref(hex_color):
    s = str(hex_color or "#000000").lstrip("#")
    r, g, b = int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)
    return (b << 16) | (g << 8) | r


def _apply_windows_titlebar_theme(owner, dark):
    """Sync native Windows 10/11 title bar dark mode and caption color with the workspace theme."""
    if sys.platform != "win32" or owner is None:
        return
    try:
        hwnd = int(owner.winId())
        if not hwnd:
            return
        dwmapi = ctypes.windll.dwmapi
        flag = ctypes.c_int(1 if dark else 0)
        # DWMWA_USE_IMMERSIVE_DARK_MODE = 20 (Win10 20H1+/Win11), fallback 19 (older Win10)
        res = dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(flag), ctypes.sizeof(flag))
        if res != 0:
            dwmapi.DwmSetWindowAttribute(hwnd, 19, ctypes.byref(flag), ctypes.sizeof(flag))
        # Windows 11 exact caption background & text tint (silently ignored on Win10)
        caption_color = ctypes.c_int(_hex_to_colorref("#0f131b" if dark else "#f4f6fa"))
        text_color = ctypes.c_int(_hex_to_colorref("#f1f5f9" if dark else "#0f172a"))
        dwmapi.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(caption_color), ctypes.sizeof(caption_color))
        dwmapi.DwmSetWindowAttribute(hwnd, 36, ctypes.byref(text_color), ctypes.sizeof(text_color))
        # Trigger non-client frame repaint so live Light/Dark switching updates immediately
        user32 = ctypes.windll.user32
        SWP_FLAGS = 0x0001 | 0x0002 | 0x0004 | 0x0010 | 0x0020  # NOSIZE|NOMOVE|NOZORDER|NOACTIVATE|FRAMECHANGED
        user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, SWP_FLAGS)
    except Exception:
        pass


def load_saved_theme(directory=None, fallback="light"):
    base = Path(directory) if directory else (APP_ROOT / "BatchTextVideo")
    managed = data_file(base / THEME_FILENAME)
    if not managed.exists():
        return fallback if fallback in VALID_THEMES else "light"
    try:
        payload = managed.read_json()
        mode = str(payload.get("theme", "")).strip().lower() if isinstance(payload, dict) else ""
        if mode in VALID_THEMES:
            return mode
    except Exception:
        pass
    return fallback if fallback in VALID_THEMES else "light"


def save_theme_choice(directory, theme):
    mode = "dark" if str(theme).strip().lower() == "dark" else "light"
    base = Path(directory) if directory else (APP_ROOT / "BatchTextVideo")
    data_directory(base).ensure(parents=True, exist_ok=True)
    data_file(base / THEME_FILENAME).write_json({"version": 1, "theme": mode}, indent=2)
    return mode


def palette_for(dark):
    if dark:
        return {
            "dark": True,
            "canvas": "#131720",
            "surface": "#1a202c",
            "tint": "#212938",
            "border": "#334155",
            "text": "#f1f5f9",
            "muted": "#94a3b8",
            "selected": "#263854",
            "accent": "#3b82f6",
            "accent_text": "#60a5fa",
            "input_bg": "#111620",
            "viewport_bg": "#0e131b",
            "viewport_border": "#2d3a4f",
            "scroll_track": "#151b26",
            "scroll_handle": "#3b475e",
            "scroll_handle_hover": "#526380",
        }
    return {
        "dark": False,
        "canvas": "#eef2f7",
        "surface": "#ffffff",
        "tint": "#f4f7fb",
        "border": "#cbd5e1",
        "text": "#0f172a",
        "muted": "#475569",
        "selected": "#e2ecfc",
        "accent": "#2563eb",
        "accent_text": "#2563eb",
        "input_bg": "#ffffff",
        "viewport_bg": "#171e29",
        "viewport_border": "#94a3b8",
        "scroll_track": "#eef2f7",
        "scroll_handle": "#cbd5e1",
        "scroll_handle_hover": "#94a3b8",
    }


def _build_qpalette(p):
    pal = QtGui.QPalette()
    canvas = QtGui.QColor(p["canvas"])
    surface = QtGui.QColor(p["surface"])
    tint = QtGui.QColor(p["tint"])
    text = QtGui.QColor(p["text"])
    muted = QtGui.QColor(p["muted"])
    border = QtGui.QColor(p["border"])
    selected = QtGui.QColor(p["selected"])
    accent = QtGui.QColor(p["accent"])
    input_bg = QtGui.QColor(p["input_bg"])

    pal.setColor(QtGui.QPalette.ColorRole.Window, surface)
    pal.setColor(QtGui.QPalette.ColorRole.WindowText, text)
    pal.setColor(QtGui.QPalette.ColorRole.Base, input_bg)
    pal.setColor(QtGui.QPalette.ColorRole.AlternateBase, tint)
    pal.setColor(QtGui.QPalette.ColorRole.ToolTipBase, surface)
    pal.setColor(QtGui.QPalette.ColorRole.ToolTipText, text)
    pal.setColor(QtGui.QPalette.ColorRole.Text, text)
    pal.setColor(QtGui.QPalette.ColorRole.Button, tint)
    pal.setColor(QtGui.QPalette.ColorRole.ButtonText, text)
    pal.setColor(QtGui.QPalette.ColorRole.BrightText, QtGui.QColor("#ffffff"))
    pal.setColor(QtGui.QPalette.ColorRole.Highlight, accent)
    pal.setColor(QtGui.QPalette.ColorRole.HighlightedText, QtGui.QColor("#ffffff"))
    pal.setColor(QtGui.QPalette.ColorRole.Mid, muted)
    pal.setColor(QtGui.QPalette.ColorRole.Midlight, border)
    pal.setColor(QtGui.QPalette.ColorRole.Dark, border)
    pal.setColor(QtGui.QPalette.ColorRole.Light, canvas)
    if hasattr(QtGui.QPalette.ColorRole, "PlaceholderText"):
        pal.setColor(QtGui.QPalette.ColorRole.PlaceholderText, muted)

    for role in (
        QtGui.QPalette.ColorRole.WindowText,
        QtGui.QPalette.ColorRole.Text,
        QtGui.QPalette.ColorRole.ButtonText,
    ):
        pal.setColor(QtGui.QPalette.ColorGroup.Disabled, role, muted)
    pal.setColor(QtGui.QPalette.ColorGroup.Disabled, QtGui.QPalette.ColorRole.Highlight, selected)
    return pal


def _ensure_theme_icons(dark):
    """Generate tiny crisp anti-aliased UI icons in temp dir so dark/light arrows & checkmarks are always legible."""
    icon_dir = Path(tempfile.gettempdir()) / "batch_text_video_theme_icons"
    data_directory(icon_dir).ensure(parents=True, exist_ok=True)
    tag = "dark" if dark else "light"
    arrow_color = QtGui.QColor("#cbd5e1" if dark else "#334155")

    paths = {}

    # 1. White checkmark for checked QCheckBox
    check_path = icon_dir / "check_white_v1.png"
    if not check_path.exists():
        pix = QtGui.QPixmap(16, 16)
        pix.fill(QtCore.Qt.GlobalColor.transparent)
        painter = QtGui.QPainter(pix)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
        pen = QtGui.QPen(QtGui.QColor("#ffffff"), 2.2, QtCore.Qt.PenStyle.SolidLine, QtCore.Qt.PenCapStyle.RoundCap, QtCore.Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.drawPolyline(QtGui.QPolygonF([
            QtCore.QPointF(3.2, 8.2),
            QtCore.QPointF(6.6, 11.6),
            QtCore.QPointF(12.8, 4.6),
        ]))
        painter.end()
        pix.save(str(check_path), "PNG")
    paths["check"] = check_path.as_posix()

    # 2. Down chevron arrow
    down_path = icon_dir / f"arrow_down_{tag}_v1.png"
    if not down_path.exists():
        pix = QtGui.QPixmap(14, 14)
        pix.fill(QtCore.Qt.GlobalColor.transparent)
        painter = QtGui.QPainter(pix)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
        pen = QtGui.QPen(arrow_color, 1.8, QtCore.Qt.PenStyle.SolidLine, QtCore.Qt.PenCapStyle.RoundCap, QtCore.Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.drawPolyline(QtGui.QPolygonF([
            QtCore.QPointF(3.0, 5.0),
            QtCore.QPointF(7.0, 9.2),
            QtCore.QPointF(11.0, 5.0),
        ]))
        painter.end()
        pix.save(str(down_path), "PNG")
    paths["down"] = down_path.as_posix()

    # 3. Up chevron arrow
    up_path = icon_dir / f"arrow_up_{tag}_v1.png"
    if not up_path.exists():
        pix = QtGui.QPixmap(14, 14)
        pix.fill(QtCore.Qt.GlobalColor.transparent)
        painter = QtGui.QPainter(pix)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
        pen = QtGui.QPen(arrow_color, 1.8, QtCore.Qt.PenStyle.SolidLine, QtCore.Qt.PenCapStyle.RoundCap, QtCore.Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.drawPolyline(QtGui.QPolygonF([
            QtCore.QPointF(3.0, 9.0),
            QtCore.QPointF(7.0, 4.8),
            QtCore.QPointF(11.0, 9.0),
        ]))
        painter.end()
        pix.save(str(up_path), "PNG")
    paths["up"] = up_path.as_posix()

    return paths


def install_style(owner, theme=None):
    if theme in VALID_THEMES:
        dark = theme == "dark"
    else:
        store_dir = getattr(getattr(owner, "store", None), "directory", None)
        sys_default = "dark" if owner.palette().color(QtGui.QPalette.ColorRole.Window).lightnessF() < 0.5 else "light"
        dark = load_saved_theme(store_dir, fallback=sys_default) == "dark"

    owner._ui_theme = "dark" if dark else "light"
    p = palette_for(dark)
    canvas, surface, tint, border = p["canvas"], p["surface"], p["tint"], p["border"]
    text, muted, selected = p["text"], p["muted"], p["selected"]
    accent, accent_text = p["accent"], p["accent_text"]
    input_bg = p["input_bg"]
    scroll_track, scroll_handle, scroll_hover = p["scroll_track"], p["scroll_handle"], p["scroll_handle_hover"]
    icons = _ensure_theme_icons(dark)

    qpal = _build_qpalette(p)
    owner.setPalette(qpal)

    owner.setObjectName("batchVideoWorkspace")
    for tabs in (
        owner.tabs,
        owner.resources,
        owner.right_tabs,
        owner.project_tabs,
        owner.render_queue_panel.tabs,
    ):
        tabs.setProperty("workspacePane", True)
        tabs.tabBar().setProperty("workspaceTabs", "main")
        tabs.tabBar().setUsesScrollButtons(True)
    owner.task_text_panel.setObjectName("workspaceCopy")
    owner.layer_scroll.setObjectName("workspacePropertyArea")
    owner.layer_panel.setObjectName("workspacePropertyBody")
    owner.layer_panel.setAttribute(QtCore.Qt.WidgetAttribute.WA_StyledBackground)
    owner.layer_scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
    owner.preview_stack.setObjectName("workspaceViewport")
    owner.preview_stack.setContentsMargins(1, 1, 1, 1)
    owner.animation_timeline.setObjectName("workspaceTimeline")
    if owner.animation_timeline.property("compactTimeline"):
        owner.animation_timeline.setContentsMargins(0, 0, 0, 0)
    else:
        owner.animation_timeline.setContentsMargins(8, 5, 8, 6)
    owner.render_queue_panel.flat.search.setProperty("workspaceField", "search")
    for widget in (owner.pool_count_label, owner.duration_status):
        widget.setProperty("workspaceLabel", "muted")
    for widget in (owner.play_preview_button, owner.render_queue_panel.start_button):
        widget.setProperty("workspaceAction", "primary")
    for widget in (owner.render_queue_panel.table, owner.render_queue_panel.flat.table, owner.jobs):
        widget.setProperty("workspaceTable", True)
        widget.setShowGrid(False)

    # Ensure every scroll area viewport and its inner content widget pick up the theme palette
    # instead of painting Windows-default white under Dark Mode.
    for area in owner.findChildren(QtWidgets.QScrollArea):
        vp = area.viewport()
        if vp is not None:
            vp.setAutoFillBackground(True)
            vp.setPalette(qpal)
        inner = area.widget()
        if inner is not None:
            inner.setAutoFillBackground(True)
            inner.setPalette(qpal)
            inner.setAttribute(QtCore.Qt.WidgetAttribute.WA_StyledBackground, True)

    # Explicit base rules for both light and dark themes so no widget ever inherits mismatched text/background.
    owner.setStyleSheet(f"""
        QDialog#batchVideoWorkspace {{ background: {canvas}; color: {text}; }}
        QDialog#batchVideoWorkspace QWidget {{ color: {text}; }}
        QDialog#batchVideoWorkspace QStackedWidget {{ background: {surface}; }}
        QDialog#batchVideoWorkspace QScrollArea {{
            background: {surface}; border: none;
        }}
        QDialog#batchVideoWorkspace QScrollArea > QWidget > QWidget {{
            background: {surface};
        }}
        QDialog#batchVideoWorkspace QWidget#qt_scrollarea_viewport {{
            background: {surface};
        }}
        QDialog#batchVideoWorkspace QFrame#audioSourceCard,
        QDialog#batchVideoWorkspace QFrame#audioOriginalCard {{
            background: {tint};
        }}
        QDialog#batchVideoWorkspace QMenuBar,
        QDialog#batchVideoWorkspace QMenu {{
            background: {surface}; color: {text}; border-bottom: 1px solid {border};
        }}
        QDialog#batchVideoWorkspace QMenu {{
            border: 1px solid {border}; padding: 4px 0;
        }}
        QDialog#batchVideoWorkspace QMenuBar::item:selected,
        QDialog#batchVideoWorkspace QMenu::item:selected {{
            background: {selected}; color: {text};
        }}
        QDialog#batchVideoWorkspace QToolTip {{
            background: {surface}; color: {text}; border: 1px solid {border}; padding: 3px 6px;
        }}
        QDialog#batchVideoWorkspace QLabel,
        QDialog#batchVideoWorkspace QCheckBox,
        QDialog#batchVideoWorkspace QRadioButton {{
            color: {text}; background: transparent;
        }}
        QDialog#batchVideoWorkspace QCheckBox {{
            spacing: 6px;
        }}
        QDialog#batchVideoWorkspace QCheckBox::indicator {{
            width: 15px; height: 15px; border-radius: 3px;
            border: 1px solid {border}; background: {input_bg};
        }}
        QDialog#batchVideoWorkspace QCheckBox::indicator:hover {{
            border-color: {accent};
        }}
        QDialog#batchVideoWorkspace QCheckBox::indicator:checked {{
            background: {accent}; border-color: {accent};
            image: url("{icons["check"]}");
        }}
        QDialog#batchVideoWorkspace QCheckBox::indicator:disabled {{
            background: {tint}; border-color: {border};
        }}
        QDialog#batchVideoWorkspace QRadioButton::indicator {{
            width: 14px; height: 14px; border-radius: 7px;
            border: 1px solid {border}; background: {input_bg};
        }}
        QDialog#batchVideoWorkspace QRadioButton::indicator:checked {{
            border: 4px solid {accent}; background: #ffffff;
        }}
        QDialog#batchVideoWorkspace QGroupBox {{
            color: {text}; background: {surface}; border: 1px solid {border};
            border-radius: 6px; margin-top: 10px; padding: 6px;
        }}
        QDialog#batchVideoWorkspace QGroupBox::title {{
            subcontrol-origin: margin; subcontrol-position: top left;
            left: 8px; padding: 0 4px; color: {text}; font-weight: 600;
        }}
        QDialog#batchVideoWorkspace QLineEdit,
        QDialog#batchVideoWorkspace QPlainTextEdit,
        QDialog#batchVideoWorkspace QTextEdit,
        QDialog#batchVideoWorkspace QAbstractSpinBox {{
            background: {input_bg}; color: {text}; border: 1px solid {border};
            border-radius: 4px; padding: 2px 5px;
            selection-background-color: {selected}; selection-color: {text};
        }}
        QDialog#batchVideoWorkspace QAbstractSpinBox {{
            padding-right: 18px;
        }}
        QDialog#batchVideoWorkspace QAbstractSpinBox::up-button,
        QDialog#batchVideoWorkspace QAbstractSpinBox::down-button {{
            subcontrol-origin: border; width: 16px;
            background: transparent; border: none;
        }}
        QDialog#batchVideoWorkspace QAbstractSpinBox::up-button {{
            subcontrol-position: top right;
        }}
        QDialog#batchVideoWorkspace QAbstractSpinBox::down-button {{
            subcontrol-position: bottom right;
        }}
        QDialog#batchVideoWorkspace QAbstractSpinBox::up-button:hover,
        QDialog#batchVideoWorkspace QAbstractSpinBox::down-button:hover {{
            background: {selected};
        }}
        QDialog#batchVideoWorkspace QAbstractSpinBox::up-arrow {{
            image: url("{icons["up"]}"); width: 9px; height: 9px;
        }}
        QDialog#batchVideoWorkspace QAbstractSpinBox::down-arrow {{
            image: url("{icons["down"]}"); width: 9px; height: 9px;
        }}
        QDialog#batchVideoWorkspace QLineEdit:focus,
        QDialog#batchVideoWorkspace QPlainTextEdit:focus,
        QDialog#batchVideoWorkspace QAbstractSpinBox:focus {{
            border-color: {accent};
        }}
        QDialog#batchVideoWorkspace QLineEdit:disabled,
        QDialog#batchVideoWorkspace QPlainTextEdit:disabled,
        QDialog#batchVideoWorkspace QAbstractSpinBox:disabled {{
            color: {muted}; background: {tint};
        }}
        QDialog#batchVideoWorkspace QAbstractItemView {{
            background: {surface}; color: {text};
            alternate-background-color: {tint};
            selection-background-color: {selected}; selection-color: {text};
        }}
        QDialog#batchVideoWorkspace QSplitter::handle {{
            background: {border};
        }}
        QDialog#batchVideoWorkspace QScrollBar:vertical {{
            background: {scroll_track}; width: 10px; margin: 0; border-radius: 5px;
        }}
        QDialog#batchVideoWorkspace QScrollBar::handle:vertical {{
            background: {scroll_handle}; min-height: 24px; border-radius: 4px; margin: 1px;
        }}
        QDialog#batchVideoWorkspace QScrollBar::handle:vertical:hover {{
            background: {scroll_hover};
        }}
        QDialog#batchVideoWorkspace QScrollBar::add-line:vertical,
        QDialog#batchVideoWorkspace QScrollBar::sub-line:vertical,
        QDialog#batchVideoWorkspace QScrollBar::add-page:vertical,
        QDialog#batchVideoWorkspace QScrollBar::sub-page:vertical {{
            background: transparent; height: 0px;
        }}
        QDialog#batchVideoWorkspace QScrollBar:horizontal {{
            background: {scroll_track}; height: 10px; margin: 0; border-radius: 5px;
        }}
        QDialog#batchVideoWorkspace QScrollBar::handle:horizontal {{
            background: {scroll_handle}; min-width: 24px; border-radius: 4px; margin: 1px;
        }}
        QDialog#batchVideoWorkspace QScrollBar::handle:horizontal:hover {{
            background: {scroll_hover};
        }}
        QDialog#batchVideoWorkspace QScrollBar::add-line:horizontal,
        QDialog#batchVideoWorkspace QScrollBar::sub-line:horizontal,
        QDialog#batchVideoWorkspace QScrollBar::add-page:horizontal,
        QDialog#batchVideoWorkspace QScrollBar::sub-page:horizontal {{
            background: transparent; width: 0px;
        }}
        QToolButton#property_section_toggle {{ color: {text}; }}
        QDialog#batchVideoWorkspace QTabWidget::pane {{
            border: 1px solid {border}; border-radius: 4px; background: {surface};
        }}
        QDialog#batchVideoWorkspace QTabBar::tab {{
            color: {muted}; background: {tint}; border: 1px solid {border};
            border-bottom: 2px solid {border}; padding: 4px 8px; min-height: 16px;
        }}
        QDialog#batchVideoWorkspace QTabBar::tab:hover {{ color: {text}; background: {selected}; }}
        QDialog#batchVideoWorkspace QTabBar::tab:selected {{
            color: {accent_text}; background: {surface}; border-bottom: 2px solid {accent};
            font-weight: 600;
        }}
        QTabBar[workspaceTabs="compact"]::tab {{ padding: 4px 7px; }}
        QLabel[workspaceLabel="muted"] {{ color: {muted}; }}
        QLabel[workspaceLabel="strong"] {{ color: {text}; font-weight: 600; }}
        QScrollArea#workspacePropertyArea, QWidget#workspacePropertyBody, QWidget#workspaceInspectorPage {{
            background: {surface};
        }}
        QStackedWidget#workspaceViewport {{
            background: {p["viewport_bg"]}; border: 1px solid {p["viewport_border"]}; border-radius: 4px;
        }}
        QWidget#workspaceTimeline, QWidget#property_section_header {{
            border: 1px solid {border}; border-radius: 5px; background: {tint};
        }}
        QWidget#workspaceTimeline[compactTimeline="true"] {{
            border: none; border-radius: 0; background: transparent;
        }}
        QWidget#workspaceTimeline[compactTimeline="true"] QToolButton {{
            padding: 1px 6px; min-height: 15px; font-size: 11px;
        }}
        QGroupBox#workspaceCopy {{
            background: {surface}; border: 1px solid {border}; border-radius: 5px;
            margin-top: 10px; padding: 4px;
        }}
        QGroupBox#workspaceCopy::title {{ subcontrol-origin: margin; left: 8px; color: {text}; }}
        QLineEdit[workspaceField="search"] {{
            color: {text}; background: {input_bg}; border: 1px solid {border};
            border-radius: 5px; padding: 3px 6px; min-height: 17px;
            selection-color: {text}; selection-background-color: {selected};
        }}
        QLineEdit[workspaceField="search"]:focus {{ border-color: {accent}; }}
        QPushButton, QToolButton, QComboBox {{
            border: 1px solid {border}; border-radius: 5px; padding: 3px 7px;
            color: {text}; background: {surface}; min-height: 16px;
        }}
        QComboBox {{ padding-right: 20px; background: {input_bg}; }}
        QComboBox::drop-down {{
            subcontrol-origin: padding; subcontrol-position: top right; width: 18px;
            background: transparent; border: none;
        }}
        QComboBox::down-arrow, QToolButton::menu-arrow {{
            image: url("{icons["down"]}");
            width: 10px; height: 10px;
        }}
        QComboBox QAbstractItemView {{
            color: {text}; background: {surface}; border: 1px solid {border};
            selection-color: {text}; selection-background-color: {selected};
        }}
        QToolButton[popupMode="1"] {{ padding-right: 16px; }}
        QToolButton::menu-button {{
            subcontrol-origin: padding; subcontrol-position: top right; width: 14px;
            background: transparent; border: none;
        }}
        QTabBar QToolButton {{ padding: 0; min-height: 0; border-radius: 2px; }}
        QPushButton:hover:enabled, QToolButton:hover:enabled, QComboBox:hover:enabled {{
            background: {selected}; border-color: {accent};
        }}
        QPushButton:pressed, QToolButton:pressed, QComboBox:on {{ background: {selected}; }}
        QPushButton:focus, QToolButton:focus, QComboBox:focus {{ border-color: {accent}; }}
        QPushButton[workspaceAction="primary"] {{
            color: white; background: #2563eb; border-color: #2563eb; font-weight: 600;
        }}
        QPushButton[workspaceAction="primary"]:hover:enabled {{ background: #1d4ed8; }}
        QPushButton[workspaceAction="primary"]:focus {{ border-color: #93c5fd; }}
        QPushButton:disabled, QToolButton:disabled, QComboBox:disabled,
        QPushButton[workspaceAction="primary"]:disabled {{
            color: {muted}; background: {tint}; border-color: {border};
        }}
        QTableWidget[workspaceTable="true"] {{
            border: 1px solid {border}; border-radius: 4px; background: {surface}; color: {text};
        }}
        QTableWidget[workspaceTable="true"] QHeaderView::section {{
            background: {tint}; color: {text}; border: 0; border-bottom: 1px solid {border};
            padding: 4px 5px; min-height: 18px; font-weight: 600;
        }}
        QTableCornerButton::section {{
            background: {tint}; border: 0; border-bottom: 1px solid {border}; border-right: 1px solid {border};
        }}
        QProgressBar {{
            background: {input_bg}; color: {text}; border: 1px solid {border};
            border-radius: 5px; text-align: center; min-height: 16px; max-height: 18px;
            font-size: 11px; font-weight: 600;
        }}
        QProgressBar::chunk {{
            background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #2563eb, stop:1 #3b82f6);
            border-radius: 4px;
        }}
        QMenuBar {{
            background: {canvas}; color: {text}; border-bottom: 1px solid {border};
            padding: 2px 4px;
        }}
        QMenuBar::item {{
            background: transparent; color: {text}; padding: 4px 8px; border-radius: 4px;
        }}
        QMenuBar::item:selected {{ background: {selected}; color: {text}; }}
        QMenu {{
            background: {surface}; color: {text}; border: 1px solid {border};
            border-radius: 6px; padding: 4px;
        }}
        QMenu::item {{ padding: 5px 22px 5px 12px; border-radius: 4px; color: {text}; }}
        QMenu::item:selected {{ background: {selected}; color: {text}; }}
        QMenu::separator {{ height: 1px; background: {border}; margin: 4px 8px; }}
    """)

    # Sync native Windows title bar dark mode & caption color (now and after first show)
    _apply_windows_titlebar_theme(owner, dark)
    QtCore.QTimer.singleShot(0, lambda o=owner, d=dark: _apply_windows_titlebar_theme(o, d))

    # Synchronize custom painted audio timeline & Fairlight FX panels
    if hasattr(owner, "audio_timeline") and hasattr(owner.audio_timeline, "set_theme"):
        owner.audio_timeline.set_theme(dark)
    if hasattr(owner, "audio_inspector") and hasattr(owner.audio_inspector, "set_theme"):
        owner.audio_inspector.set_theme(dark)
    if hasattr(owner, "theme_toggle_btn"):
        owner.theme_toggle_btn.setText("☀️ 白天主题" if dark else "🌙 夜晚主题")
        owner.theme_toggle_btn.setToolTip("当前为夜晚主题，点击切换到白天主题" if dark else "当前为白天主题，点击切换到夜晚主题")
