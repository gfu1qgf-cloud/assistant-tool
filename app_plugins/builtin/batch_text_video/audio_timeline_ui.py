"""Interactive extensible multi-track audio timeline and track-focused inspector with Light/Dark theme support."""
import copy
from pathlib import Path
from qt_compat import QtCore, QtGui, QtWidgets
from PYUI.wrapped_hint import WrappedHint


AUDIO_EXTENSIONS = {".mp3", ".wav", ".flac", ".aac", ".m4a", ".ogg", ".opus", ".wma"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v", ".mts"}

CORE_TRACK_SPECS = (
    {
        "id": "voice",
        "code": "A1",
        "title": "人声轨",
        "color": "#2563eb",
        "fill_dark": "#1e3a5f",
        "fill_selected_dark": "#254b7d",
        "border_dark": "#60a5fa",
        "fill_light": "#dbeafe",
        "fill_selected_light": "#bfdbfe",
        "border_light": "#2563eb",
        "accept_video": True,
        "deletable": False,
        "drop_hint": "松开鼠标：设为 A1 人声来源",
    },
    {
        "id": "music",
        "code": "A2",
        "title": "背景音乐",
        "color": "#d97706",
        "fill_dark": "#4d3514",
        "fill_selected_dark": "#664618",
        "border_dark": "#fbbf24",
        "fill_light": "#fef3c7",
        "fill_selected_light": "#fde68a",
        "border_light": "#d97706",
        "accept_video": False,
        "deletable": False,
        "drop_hint": "松开鼠标：添加并设为 A2 背景音乐",
    },
    {
        "id": "original",
        "code": "A3",
        "title": "背景原声",
        "color": "#059669",
        "fill_dark": "#134336",
        "fill_selected_dark": "#175746",
        "border_dark": "#34d399",
        "fill_light": "#d1fae5",
        "fill_selected_light": "#a7f3d0",
        "border_light": "#059669",
        "accept_video": False,
        "deletable": False,
        "drop_hint": "松开鼠标：添加音频到 A2 背景音乐轨",
    },
)

EXTRA_TRACK_PALETTES = (
    ("#7c3aed", "#35215c", "#472c7d", "#a78bfa", "#ede9fe", "#ddd6fe", "#7c3aed"),
    ("#db2777", "#571b38", "#73234a", "#f472b6", "#fce7f3", "#fbcfe8", "#db2777"),
    ("#0891b2", "#133f4d", "#185466", "#22d3ee", "#cffafe", "#a5f3fc", "#0891b2"),
    ("#65a30d", "#2c4014", "#3b5719", "#a3e635", "#ecfccb", "#d9f99d", "#65a30d"),
    ("#ea580c", "#542510", "#703215", "#fb923c", "#ffedd5", "#fed7aa", "#ea580c"),
)


def extra_track_spec(track, order_index):
    color, fd, fsd, bd, fl, fsl, bl = EXTRA_TRACK_PALETTES[(order_index - 1) % len(EXTRA_TRACK_PALETTES)]
    code = f"A{3 + order_index}"
    name = str(track.get("name") or f"自定义音轨 {order_index}")
    return {
        "id": track["id"],
        "code": code,
        "title": name,
        "color": color,
        "fill_dark": fd,
        "fill_selected_dark": fsd,
        "border_dark": bd,
        "fill_light": fl,
        "fill_selected_light": fsl,
        "border_light": bl,
        "accept_video": False,
        "deletable": True,
        "drop_hint": f"松开鼠标：将音频设为 {code} {name}",
    }


def _format_time(seconds):
    total = max(0.0, float(seconds or 0.0))
    mins = int(total // 60)
    secs = total - mins * 60
    if mins > 0:
        return f"{mins:02d}:{secs:04.1f}"
    return f"{secs:0.1f}s"


def _extract_media_paths(mime_data, *, allow_video=False):
    if not mime_data or not mime_data.hasUrls():
        return []
    allowed = AUDIO_EXTENSIONS | VIDEO_EXTENSIONS if allow_video else AUDIO_EXTENSIONS
    paths = []
    for url in mime_data.urls():
        if not url.isLocalFile():
            continue
        local = url.toLocalFile()
        if Path(local).suffix.casefold() in allowed:
            paths.append(local)
    return paths


TIMELINE_MARGIN_X = 6.0


def _ratio_to_x(ratio, width):
    usable = max(1.0, float(width) - 2.0 * TIMELINE_MARGIN_X)
    clamped = max(0.0, min(1.0, float(ratio or 0.0)))
    return TIMELINE_MARGIN_X + clamped * usable


def _x_to_ratio(x, width):
    usable = max(1.0, float(width) - 2.0 * TIMELINE_MARGIN_X)
    return max(0.0, min(1.0, (float(x) - TIMELINE_MARGIN_X) / usable))


class TimeRuler(QtWidgets.QWidget):
    """Interactive horizontal time ruler with draggable playhead aligned with timeline clip lanes."""

    playheadScrubbed = QtCore.pyqtSignal(float)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._duration = 10.0
        self._playhead_ratio = 0.0
        self._scrubbing = False
        self._dark = False
        self.setFixedHeight(24)
        self.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        self.setToolTip("点击或拖动时间标尺游标，实时预览任意时刻画面")
        self.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Fixed)

    def set_theme(self, dark):
        self._dark = bool(dark)
        self.update()

    def set_duration(self, duration):
        val = max(0.5, float(duration or 0.0))
        if abs(val - self._duration) > 1e-3:
            self._duration = val
            self.update()

    def set_playhead_ratio(self, ratio):
        clamped = max(0.0, min(1.0, float(ratio or 0.0)))
        if abs(clamped - self._playhead_ratio) > 1e-5:
            self._playhead_ratio = clamped
            self.update()

    def _emit_scrub(self, x):
        ratio = _x_to_ratio(x, self.width())
        self._playhead_ratio = ratio
        self.update()
        self.playheadScrubbed.emit(ratio)

    def mousePressEvent(self, event):
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            self._scrubbing = True
            self.setCursor(QtCore.Qt.CursorShape.SizeHorCursor)
            self._emit_scrub(event.position().x())
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._scrubbing and (event.buttons() & QtCore.Qt.MouseButton.LeftButton):
            self._emit_scrub(event.position().x())
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._scrubbing and event.button() == QtCore.Qt.MouseButton.LeftButton:
            self._scrubbing = False
            self.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
            self._emit_scrub(event.position().x())
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, _event):
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, False)
        rect = self.rect()

        if self._dark:
            bg, line_c, tick_c, txt_c = "#141821", "#2c3445", "#475569", "#94a3b8"
        else:
            bg, line_c, tick_c, txt_c = "#f1f5f9", "#cbd5e1", "#94a3b8", "#475569"

        painter.fillRect(rect, QtGui.QColor(bg))
        painter.setPen(QtGui.QPen(QtGui.QColor(line_c), 1))
        painter.drawLine(0, rect.height() - 1, rect.width(), rect.height() - 1)

        width = max(1, rect.width() - int(2 * TIMELINE_MARGIN_X))
        duration = max(0.5, self._duration)
        ticks = max(4, min(10, width // 68))
        font = painter.font()
        font.setPointSize(8)
        painter.setFont(font)

        for i in range(ticks + 1):
            ratio = i / ticks
            x = int(_ratio_to_x(ratio, rect.width()))
            painter.setPen(QtGui.QPen(QtGui.QColor(tick_c), 1))
            painter.drawLine(x, rect.height() - 6, x, rect.height() - 1)
            label = _format_time(duration * ratio)
            painter.setPen(QtGui.QColor(txt_c))
            if i == ticks:
                painter.drawText(x - 42, 0, 42, rect.height() - 5,
                                 QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter, label)
            else:
                painter.drawText(x + 2, 0, 48, rect.height() - 5,
                                 QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter, label)

        # Playhead handle (red NLE pentagon cap + stem)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
        px = _ratio_to_x(self._playhead_ratio, rect.width())
        head = QtGui.QPolygonF([
            QtCore.QPointF(px - 6.0, 2.0),
            QtCore.QPointF(px + 6.0, 2.0),
            QtCore.QPointF(px + 6.0, 10.0),
            QtCore.QPointF(px, 17.0),
            QtCore.QPointF(px - 6.0, 10.0),
        ])
        painter.setBrush(QtGui.QColor("#ef4444"))
        painter.setPen(QtGui.QPen(QtGui.QColor("#b91c1c"), 1.0))
        painter.drawPolygon(head)
        painter.setPen(QtGui.QPen(QtGui.QColor("#ef4444"), 2.0))
        painter.drawLine(QtCore.QPointF(px, 16.0), QtCore.QPointF(px, float(rect.height())))

        if self._scrubbing:
            pill_text = _format_time(duration * self._playhead_ratio)
            fm = QtGui.QFontMetrics(font)
            pw = fm.horizontalAdvance(pill_text) + 10
            px_left = px + 9.0 if px + 9.0 + pw < rect.width() - 4 else max(2.0, px - 9.0 - pw)
            pill_rect = QtCore.QRectF(px_left, 3.0, pw, 16.0)
            painter.setBrush(QtGui.QColor("#ef4444"))
            painter.setPen(QtCore.Qt.PenStyle.NoPen)
            painter.drawRoundedRect(pill_rect, 4, 4)
            painter.setPen(QtGui.QColor("#ffffff"))
            painter.drawText(pill_rect, QtCore.Qt.AlignmentFlag.AlignCenter, pill_text)


class AudioTrackClipCanvas(QtWidgets.QWidget):
    """Visual timeline lane for a single audio track with waveform, fades, badges, playhead, and drag-drop."""

    clicked = QtCore.pyqtSignal()
    filesDropped = QtCore.pyqtSignal(list)
    playheadScrubbed = QtCore.pyqtSignal(float)

    def __init__(self, spec, parent=None):
        super().__init__(parent)
        self.spec = spec
        self._selected = False
        self._enabled = True
        self._suppressed = False
        self._title = ""
        self._badges = []
        self._fade_ratio = 0.0
        self._offset_ratio = 0.0
        self._playhead_ratio = 0.0
        self._scrubbing = False
        self._drag_hover = False
        self._dark = False
        self.setMinimumHeight(44)
        self.setMaximumHeight(50)
        self.setAcceptDrops(True)
        self.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Fixed)

    def set_spec(self, spec):
        self.spec = spec
        self.update()

    def set_theme(self, dark):
        self._dark = bool(dark)
        self.update()

    def update_visual(self, *, enabled, suppressed=False, title="", badges=(), fade_ratio=0.0, offset_ratio=0.0):
        self._enabled = bool(enabled)
        self._suppressed = bool(suppressed)
        self._title = str(title or "")
        self._badges = list(badges or ())
        self._fade_ratio = max(0.0, min(0.45, float(fade_ratio or 0.0)))
        self._offset_ratio = max(0.0, min(0.85, float(offset_ratio or 0.0)))
        self.update()

    def set_selected(self, selected):
        selected = bool(selected)
        if self._selected != selected:
            self._selected = selected
            self.update()

    def set_playhead_ratio(self, ratio):
        clamped = max(0.0, min(1.0, float(ratio or 0.0)))
        if abs(clamped - self._playhead_ratio) > 1e-5:
            self._playhead_ratio = clamped
            self.update()

    def mousePressEvent(self, event):
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            self.clicked.emit()
            self._scrubbing = True
            ratio = _x_to_ratio(event.position().x(), self.width())
            self._playhead_ratio = ratio
            self.update()
            self.playheadScrubbed.emit(ratio)
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._scrubbing and (event.buttons() & QtCore.Qt.MouseButton.LeftButton):
            ratio = _x_to_ratio(event.position().x(), self.width())
            self._playhead_ratio = ratio
            self.update()
            self.playheadScrubbed.emit(ratio)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._scrubbing and event.button() == QtCore.Qt.MouseButton.LeftButton:
            self._scrubbing = False
        super().mouseReleaseEvent(event)

    def dragEnterEvent(self, event):
        paths = _extract_media_paths(event.mimeData(), allow_video=self.spec["accept_video"])
        if paths:
            self._drag_hover = True
            self.update()
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragLeaveEvent(self, _event):
        if self._drag_hover:
            self._drag_hover = False
            self.update()

    def dropEvent(self, event):
        self._drag_hover = False
        self.update()
        paths = _extract_media_paths(event.mimeData(), allow_video=self.spec["accept_video"])
        if paths:
            self.clicked.emit()
            self.filesDropped.emit(paths)
            event.acceptProposedAction()
        else:
            event.ignore()

    def paintEvent(self, _event):
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
        rect = self.rect()

        if self._dark:
            lane_bg = "#1c2333" if self._selected else "#151a24"
            fill_on = self.spec["fill_selected_dark"] if self._selected else self.spec["fill_dark"]
            border_on = self.spec["border_dark"] if self._selected else self.spec["color"]
            fill_off, border_off = "#232834", ("#64748b" if self._selected else "#334155")
            title_on, title_off = "#f8fafc", "#94a3b8"
            badge_bg_on, badge_bg_off = QtGui.QColor(15, 23, 42, 175), QtGui.QColor(15, 23, 42, 110)
            badge_txt_on, badge_txt_off = "#f1f5f9", "#94a3b8"
            wave_alpha_on, wave_alpha_off = 64, 28
            hatch_color = QtGui.QColor(148, 163, 184, 34)
            drop_txt = "#f8fafc"
        else:
            lane_bg = "#e8f0fe" if self._selected else "#f8fafc"
            fill_on = self.spec["fill_selected_light"] if self._selected else self.spec["fill_light"]
            border_on = self.spec["border_light"]
            fill_off, border_off = "#e2e8f0", ("#64748b" if self._selected else "#cbd5e1")
            title_on, title_off = "#0f172a", "#475569"
            badge_bg_on, badge_bg_off = QtGui.QColor(255, 255, 255, 215), QtGui.QColor(255, 255, 255, 160)
            badge_txt_on, badge_txt_off = "#0f172a", "#64748b"
            wave_alpha_on, wave_alpha_off = 72, 36
            hatch_color = QtGui.QColor(100, 116, 139, 40)
            drop_txt = "#0f172a"

        painter.fillRect(rect, QtGui.QColor(lane_bg))

        avail_w = max(12.0, rect.width() - 2.0 * TIMELINE_MARGIN_X)
        offset_px = avail_w * self._offset_ratio
        clip_rect = QtCore.QRectF(TIMELINE_MARGIN_X + offset_px, 4.0, max(24.0, avail_w - offset_px), max(12.0, rect.height() - 8.0))

        if self._drag_hover:
            full_rect = QtCore.QRectF(TIMELINE_MARGIN_X, 4.0, avail_w, max(12.0, rect.height() - 8.0))
            painter.setBrush(QtGui.QColor(37, 99, 235, 36))
            painter.setPen(QtGui.QPen(QtGui.QColor(border_on), 2, QtCore.Qt.PenStyle.DashLine))
            painter.drawRoundedRect(full_rect, 7, 7)
            painter.setPen(QtGui.QColor(drop_txt))
            font = painter.font()
            font.setBold(True)
            painter.setFont(font)
            painter.drawText(full_rect, QtCore.Qt.AlignmentFlag.AlignCenter, self.spec["drop_hint"])
            return

        active = self._enabled and not self._suppressed
        painter.setBrush(QtGui.QColor(fill_on if active else fill_off))
        painter.setPen(QtGui.QPen(QtGui.QColor(border_on if active else border_off), 1.8 if self._selected else 1.0))
        painter.drawRoundedRect(clip_rect, 6, 6)

        painter.save()
        clip_path = QtGui.QPainterPath()
        clip_path.addRoundedRect(clip_rect.adjusted(1, 1, -1, -1), 5, 5)
        painter.setClipPath(clip_path)

        wave_color = QtGui.QColor(border_on if active else "#64748b")
        wave_color.setAlpha(wave_alpha_on if active else wave_alpha_off)
        painter.setBrush(wave_color)
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        bar_w, step = 3.0, 6.0
        base_y = clip_rect.bottom() - 2.0
        max_h = clip_rect.height() * 0.46
        seed_offset = sum(ord(ch) for ch in str(self.spec["id"])) % 23 + 3
        x = clip_rect.left() + 4.0
        idx = 0
        while x < clip_rect.right() - 4.0:
            h_norm = 0.22 + 0.78 * abs(((idx * 37 + seed_offset * 13) % 29) - 14) / 14.0
            if not active:
                h_norm *= 0.35
            h = max(3.0, max_h * h_norm)
            painter.drawRoundedRect(QtCore.QRectF(x, base_y - h, bar_w, h), 1.2, 1.2)
            x += step
            idx += 1

        if not active:
            painter.setPen(QtGui.QPen(hatch_color, 1.0))
            gx = -clip_rect.height()
            while gx < clip_rect.width() + clip_rect.height():
                painter.drawLine(
                    QtCore.QPointF(clip_rect.left() + gx, clip_rect.bottom()),
                    QtCore.QPointF(clip_rect.left() + gx + clip_rect.height(), clip_rect.top()),
                )
                gx += 14.0

        if active and self._fade_ratio > 0.005:
            fade_w = max(10.0, clip_rect.width() * self._fade_ratio)
            fade_c = QtGui.QColor(254, 240, 138, 190) if self._dark else QtGui.QColor(217, 119, 6, 175)
            painter.setPen(QtGui.QPen(fade_c, 1.4))
            painter.drawLine(
                QtCore.QPointF(clip_rect.left() + 1, clip_rect.bottom() - 1),
                QtCore.QPointF(clip_rect.left() + fade_w, clip_rect.top() + 2),
            )
            painter.drawLine(
                QtCore.QPointF(clip_rect.right() - fade_w, clip_rect.top() + 2),
                QtCore.QPointF(clip_rect.right() - 1, clip_rect.bottom() - 1),
            )

        painter.restore()

        text_left = clip_rect.left() + 10.0
        text_right = clip_rect.right() - 8.0
        font = painter.font()
        font.setPointSize(9)
        font.setBold(True)
        painter.setFont(font)

        badge_font = QtGui.QFont(font)
        badge_font.setPointSize(8)
        badge_font.setBold(False)
        fm_badge = QtGui.QFontMetrics(badge_font)
        cursor_r = text_right
        for text in reversed(self._badges):
            bw = fm_badge.horizontalAdvance(text) + 12
            if cursor_r - bw < text_left + 72:
                break
            brect = QtCore.QRectF(cursor_r - bw, clip_rect.top() + 7.0, bw, 18.0)
            painter.setBrush(badge_bg_on if active else badge_bg_off)
            painter.setPen(QtGui.QPen(QtGui.QColor(border_on if active else border_off), 0.8))
            painter.drawRoundedRect(brect, 9, 9)
            painter.setFont(badge_font)
            painter.setPen(QtGui.QColor(badge_txt_on if active else badge_txt_off))
            painter.drawText(brect, QtCore.Qt.AlignmentFlag.AlignCenter, text)
            cursor_r -= bw + 5.0

        painter.setFont(font)
        painter.setPen(QtGui.QColor(title_on if active else title_off))
        title_rect = QtCore.QRectF(text_left, clip_rect.top() + 3.0, max(20.0, cursor_r - text_left - 6.0), clip_rect.height() - 6.0)
        elided = QtGui.QFontMetrics(font).elidedText(self._title, QtCore.Qt.TextElideMode.ElideRight, int(title_rect.width()))
        painter.drawText(title_rect, QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter, elided)

        # Vertical playhead line across the track lane
        px = _ratio_to_x(self._playhead_ratio, rect.width())
        painter.setPen(QtGui.QPen(QtGui.QColor(239, 68, 68, 55), 4.0))
        painter.drawLine(QtCore.QPointF(px, 0.0), QtCore.QPointF(px, float(rect.height())))
        painter.setPen(QtGui.QPen(QtGui.QColor("#ef4444"), 1.6))
        painter.drawLine(QtCore.QPointF(px, 0.0), QtCore.QPointF(px, float(rect.height())))


class AudioTrackRow(QtWidgets.QFrame):
    """One track row: header (code + title + add + mute + optional delete) + timeline clip lane."""

    selected = QtCore.pyqtSignal(str)
    toggled = QtCore.pyqtSignal(str, bool)
    addRequested = QtCore.pyqtSignal(str)
    deleteRequested = QtCore.pyqtSignal(str)
    filesDropped = QtCore.pyqtSignal(str, list)
    playheadScrubbed = QtCore.pyqtSignal(float)

    def __init__(self, spec, parent=None):
        super().__init__(parent)
        self.spec = spec
        self.track_id = spec["id"]
        self._selected = False
        self._enabled = True
        self._dark = False
        self.setObjectName("audioTrackRow")
        self.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)

        layout = QtWidgets.QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.header = QtWidgets.QFrame(self)
        self.header.setFixedWidth(182)
        self.header.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        self.header.installEventFilter(self)
        h_layout = QtWidgets.QHBoxLayout(self.header)
        h_layout.setContentsMargins(6, 4, 6, 4)
        h_layout.setSpacing(4)

        self.badge = QtWidgets.QLabel(spec["code"], self.header)
        self.badge.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.badge.setFixedSize(26, 20)
        h_layout.addWidget(self.badge)

        self.title_label = QtWidgets.QLabel(spec["title"], self.header)
        h_layout.addWidget(self.title_label, 1)

        if self.track_id != "original":
            self.add_btn = QtWidgets.QToolButton(self.header)
            self.add_btn.setText("+")
            self.add_btn.setFixedSize(20, 22)
            self.add_btn.setToolTip(f"选择音频文件添加到 {spec['code']} {spec['title']}")
            self.add_btn.clicked.connect(lambda: self.addRequested.emit(self.track_id))
            h_layout.addWidget(self.add_btn)
        else:
            self.add_btn = None

        self.mute_btn = QtWidgets.QToolButton(self.header)
        self.mute_btn.setCheckable(True)
        self.mute_btn.setChecked(True)
        self.mute_btn.setFixedSize(34, 22)
        self.mute_btn.setToolTip("点击启用或静音该音频轨道")
        self.mute_btn.toggled.connect(self._on_mute_toggled)
        h_layout.addWidget(self.mute_btn)

        if spec.get("deletable"):
            self.del_btn = QtWidgets.QToolButton(self.header)
            self.del_btn.setText("×")
            self.del_btn.setFixedSize(20, 22)
            self.del_btn.setToolTip(f"删除自定义音轨 {spec['code']}")
            self.del_btn.clicked.connect(lambda: self.deleteRequested.emit(self.track_id))
            h_layout.addWidget(self.del_btn)
        else:
            self.del_btn = None

        layout.addWidget(self.header)

        self.canvas = AudioTrackClipCanvas(spec, self)
        self.canvas.clicked.connect(lambda: self.selected.emit(self.track_id))
        self.canvas.filesDropped.connect(lambda paths: self.filesDropped.emit(self.track_id, paths))
        self.canvas.playheadScrubbed.connect(self.playheadScrubbed.emit)
        layout.addWidget(self.canvas, 1)

        self.set_theme(False)

    def set_playhead_ratio(self, ratio):
        self.canvas.set_playhead_ratio(ratio)

    def update_spec(self, spec):
        self.spec = spec
        self.badge.setText(spec["code"])
        self.title_label.setText(spec["title"])
        self.canvas.set_spec(spec)
        self._apply_styles()

    def set_theme(self, dark):
        self._dark = bool(dark)
        self.canvas.set_theme(self._dark)
        self._apply_styles()

    def eventFilter(self, obj, event):
        if obj is self.header and event.type() == QtCore.QEvent.Type.MouseButtonPress:
            if event.button() == QtCore.Qt.MouseButton.LeftButton:
                self.selected.emit(self.track_id)
        return super().eventFilter(obj, event)

    def _on_mute_toggled(self, checked):
        self._enabled = bool(checked)
        self._apply_mute_style()
        self.toggled.emit(self.track_id, checked)

    def _apply_mute_style(self):
        if self._enabled:
            self.mute_btn.setText("开")
            if self._dark:
                self.mute_btn.setStyleSheet(
                    "QToolButton { background: #14532d; color: #bbf7d0; border: 1px solid #22c55e; "
                    "border-radius: 4px; font-size: 11px; font-weight: 600; padding: 0; } "
                    "QToolButton:hover { background: #166534; }"
                )
            else:
                self.mute_btn.setStyleSheet(
                    "QToolButton { background: #dcfce7; color: #166534; border: 1px solid #22c55e; "
                    "border-radius: 4px; font-size: 11px; font-weight: 600; padding: 0; } "
                    "QToolButton:hover { background: #bbf7d0; }"
                )
        else:
            self.mute_btn.setText("静音")
            if self._dark:
                self.mute_btn.setStyleSheet(
                    "QToolButton { background: #3f1d24; color: #fda4af; border: 1px solid #e11d48; "
                    "border-radius: 4px; font-size: 10px; font-weight: 600; padding: 0; } "
                    "QToolButton:hover { background: #4c1d24; }"
                )
            else:
                self.mute_btn.setStyleSheet(
                    "QToolButton { background: #ffe4e6; color: #be123c; border: 1px solid #fb7185; "
                    "border-radius: 4px; font-size: 10px; font-weight: 600; padding: 0; } "
                    "QToolButton:hover { background: #fecdd3; }"
                )

    def _apply_styles(self):
        self.badge.setStyleSheet(
            f"background: {self.spec['color']}; color: #ffffff; font-weight: 700; "
            f"font-size: 10px; border-radius: 4px;"
        )
        if self._dark:
            bg = "#1e293b" if self._selected else "#141821"
            border_r, border_b = "#2c3445", "#232a38"
            txt = "#f1f5f9"
            btn_css = (
                "QToolButton { background: #263044; color: #cbd5e1; border: 1px solid #384661; "
                "border-radius: 4px; font-weight: 700; padding: 0; } "
                "QToolButton:hover { background: #334155; color: #ffffff; }"
            )
            del_css = (
                "QToolButton { background: #311d24; color: #fda4af; border: 1px solid #7f1d1d; "
                "border-radius: 4px; font-weight: 700; padding: 0; } "
                "QToolButton:hover { background: #7f1d1d; color: #ffffff; }"
            )
        else:
            bg = "#e8f0fe" if self._selected else "#ffffff"
            border_r, border_b = "#cbd5e1", "#e2e8f0"
            txt = "#0f172a"
            btn_css = (
                "QToolButton { background: #f1f5f9; color: #334155; border: 1px solid #cbd5e1; "
                "border-radius: 4px; font-weight: 700; padding: 0; } "
                "QToolButton:hover { background: #e2e8f0; color: #0f172a; }"
            )
            del_css = (
                "QToolButton { background: #fff1f2; color: #be123c; border: 1px solid #fecdd3; "
                "border-radius: 4px; font-weight: 700; padding: 0; } "
                "QToolButton:hover { background: #ffe4e6; color: #9f1239; }"
            )

        border_left = self.spec["color"] if self._selected else "transparent"
        self.header.setStyleSheet(
            f"QFrame {{ background: {bg}; border-left: 3px solid {border_left}; "
            f"border-right: 1px solid {border_r}; border-bottom: 1px solid {border_b}; }}"
        )
        self.title_label.setStyleSheet(f"font-weight: 600; font-size: 12px; color: {txt}; background: transparent;")
        if self.add_btn is not None:
            self.add_btn.setStyleSheet(btn_css)
        if self.del_btn is not None:
            self.del_btn.setStyleSheet(del_css)
        self._apply_mute_style()

    def set_selected(self, selected):
        self._selected = bool(selected)
        self._apply_styles()
        self.canvas.set_selected(self._selected)

    def set_enabled_state(self, enabled):
        self._enabled = bool(enabled)
        blocker = QtCore.QSignalBlocker(self.mute_btn)
        self.mute_btn.setChecked(self._enabled)
        del blocker
        self._apply_mute_style()


class AudioTimelinePanel(QtWidgets.QFrame):
    """Unified preview playhead + collapsible, extensible multi-track audio timeline."""

    trackSelected = QtCore.pyqtSignal(str)
    trackToggled = QtCore.pyqtSignal(str, bool)
    addFileRequested = QtCore.pyqtSignal(str)
    filesDropped = QtCore.pyqtSignal(str, list)
    addTrackRequested = QtCore.pyqtSignal()
    deleteTrackRequested = QtCore.pyqtSignal(str)
    playheadScrubbed = QtCore.pyqtSignal(float)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("audioTimelinePanel")
        self._selected_track = "voice"
        self._collapsed = False
        self._dark = False
        self._extra_track_ids = []
        self._playhead_ratio = 0.0
        self._duration = 10.0
        self._attached_timeline = None

        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.top_bar = QtWidgets.QFrame(self)
        top_layout = QtWidgets.QHBoxLayout(self.top_bar)
        top_layout.setContentsMargins(10, 4, 8, 4)
        top_layout.setSpacing(8)
        self._top_layout = top_layout

        self.title_label = QtWidgets.QLabel("预览与音频时间线", self.top_bar)
        top_layout.addWidget(self.title_label)

        self.duration_badge = QtWidgets.QLabel("时长 --", self.top_bar)
        top_layout.addWidget(self.duration_badge)

        self.transport_slot = QtWidgets.QHBoxLayout()
        self.transport_slot.setContentsMargins(0, 0, 0, 0)
        self.transport_slot.setSpacing(4)
        top_layout.addLayout(self.transport_slot)

        self.hint_label = QtWidgets.QLabel("拖动游标预览 · 拖入音频即添加", self.top_bar)
        top_layout.addWidget(self.hint_label, 1)

        self.add_track_btn = QtWidgets.QToolButton(self.top_bar)
        self.add_track_btn.setText("+ 新增音轨")
        self.add_track_btn.setToolTip("新增一条独立音频轨（A4、A5...，支持独立音量、偏移、压缩器与均衡器）")
        self.add_track_btn.clicked.connect(self.addTrackRequested.emit)
        top_layout.addWidget(self.add_track_btn)

        self.collapse_btn = QtWidgets.QToolButton(self.top_bar)
        self.collapse_btn.setText("收起")
        self.collapse_btn.clicked.connect(self.toggle_collapsed)
        top_layout.addWidget(self.collapse_btn)
        root.addWidget(self.top_bar)

        self.body = QtWidgets.QWidget(self)
        body_layout = QtWidgets.QVBoxLayout(self.body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(0)

        ruler_row = QtWidgets.QHBoxLayout()
        ruler_row.setContentsMargins(0, 0, 0, 0)
        ruler_row.setSpacing(0)
        self.corner_label = QtWidgets.QLabel("轨道 / 开关", self.body)
        self.corner_label.setFixedSize(182, 24)
        self.corner_label.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.ruler = TimeRuler(self.body)
        self.ruler.playheadScrubbed.connect(self._on_playhead_scrubbed)
        ruler_row.addWidget(self.corner_label)
        ruler_row.addWidget(self.ruler, 1)
        body_layout.addLayout(ruler_row)

        # Scrollable track list so adding many extra tracks never squeezes the video preview
        self.scroll = QtWidgets.QScrollArea(self.body)
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.tracks_host = QtWidgets.QWidget(self.scroll)
        self.tracks_layout = QtWidgets.QVBoxLayout(self.tracks_host)
        self.tracks_layout.setContentsMargins(0, 0, 0, 0)
        self.tracks_layout.setSpacing(0)
        self.scroll.setWidget(self.tracks_host)
        body_layout.addWidget(self.scroll, 1)

        self.tracks = {}
        for spec in CORE_TRACK_SPECS:
            self._append_track_row(spec)
        self.tracks_layout.addStretch(1)

        root.addWidget(self.body, 1)
        self.set_theme(False)
        self.select_track("voice", emit=False)

    def attach_animation_timeline(self, timeline_widget):
        """Fuse the editor preview transport (start/mid/end + timecode) into the timeline top bar."""
        if timeline_widget is None or timeline_widget is self._attached_timeline:
            return
        self._attached_timeline = timeline_widget
        if hasattr(timeline_widget, "set_compact"):
            timeline_widget.set_compact(True)
        self.transport_slot.addWidget(timeline_widget)
        self.duration_badge.hide()

    def _on_playhead_scrubbed(self, ratio):
        self.set_playhead_ratio(ratio)
        self.playheadScrubbed.emit(self._playhead_ratio)

    def set_playhead_ratio(self, ratio):
        clamped = max(0.0, min(1.0, float(ratio or 0.0)))
        self._playhead_ratio = clamped
        self.ruler.set_playhead_ratio(clamped)
        for row in self.tracks.values():
            row.set_playhead_ratio(clamped)

    def set_playhead_time(self, seconds, duration=None):
        dur = float(duration) if duration is not None and duration > 0 else self._duration
        if dur > 0:
            self.set_playhead_ratio(float(seconds or 0.0) / dur)

    def _append_track_row(self, spec):
        row = AudioTrackRow(spec, self.tracks_host)
        row.set_theme(self._dark)
        row.set_playhead_ratio(self._playhead_ratio)
        row.selected.connect(self._handle_track_selected)
        row.toggled.connect(self.trackToggled.emit)
        row.addRequested.connect(self.addFileRequested.emit)
        row.deleteRequested.connect(self.deleteTrackRequested.emit)
        row.filesDropped.connect(self.filesDropped.emit)
        row.playheadScrubbed.connect(self._on_playhead_scrubbed)
        self.tracks[spec["id"]] = row
        # Insert before trailing stretch if present
        count = self.tracks_layout.count()
        if count > 0 and self.tracks_layout.itemAt(count - 1).spacerItem() is not None:
            self.tracks_layout.insertWidget(count - 1, row)
        else:
            self.tracks_layout.addWidget(row)
        return row

    def set_theme(self, dark):
        self._dark = bool(dark)
        if self._dark:
            panel_bg, panel_b = "#11151d", "#293244"
            top_bg = "#161c28"
            title_c, hint_c = "#f1f5f9", "#94a3b8"
            dur_bg, dur_c, dur_b = "#1e293b", "#93c5fd", "#334155"
            corner_bg, corner_c, corner_b = "#141821", "#94a3b8", "#2c3445"
            add_css = (
                "QToolButton { background: #1e3a5f; color: #dbeafe; border: 1px solid #3b82f6; "
                "border-radius: 4px; padding: 2px 8px; font-size: 11px; font-weight: 600; } "
                "QToolButton:hover { background: #2563eb; color: #ffffff; }"
            )
            col_css = (
                "QToolButton { background: transparent; color: #94a3b8; border: 1px solid #334155; "
                "border-radius: 4px; padding: 1px 7px; font-size: 11px; } "
                "QToolButton:hover { color: #f8fafc; border-color: #64748b; }"
            )
        else:
            panel_bg, panel_b = "#ffffff", "#cbd5e1"
            top_bg = "#f1f5f9"
            title_c, hint_c = "#0f172a", "#475569"
            dur_bg, dur_c, dur_b = "#e0f2fe", "#0369a1", "#bae6fd"
            corner_bg, corner_c, corner_b = "#f1f5f9", "#475569", "#cbd5e1"
            add_css = (
                "QToolButton { background: #dbeafe; color: #1d4ed8; border: 1px solid #60a5fa; "
                "border-radius: 4px; padding: 2px 8px; font-size: 11px; font-weight: 600; } "
                "QToolButton:hover { background: #2563eb; color: #ffffff; }"
            )
            col_css = (
                "QToolButton { background: #ffffff; color: #475569; border: 1px solid #cbd5e1; "
                "border-radius: 4px; padding: 1px 7px; font-size: 11px; } "
                "QToolButton:hover { color: #0f172a; border-color: #94a3b8; }"
            )

        self.setStyleSheet(
            f"QFrame#audioTimelinePanel {{ background: {panel_bg}; border: 1px solid {panel_b}; border-radius: 8px; }}"
        )
        self.top_bar.setStyleSheet(
            f"QFrame {{ background: {top_bg}; border-bottom: 1px solid {panel_b}; "
            f"border-top-left-radius: 8px; border-top-right-radius: 8px; }}"
        )
        self.title_label.setStyleSheet(f"font-weight: 700; font-size: 12px; color: {title_c}; background: transparent;")
        self.duration_badge.setStyleSheet(
            f"background: {dur_bg}; color: {dur_c}; border: 1px solid {dur_b}; "
            f"border-radius: 9px; padding: 1px 8px; font-size: 11px; font-weight: 600;"
        )
        self.hint_label.setStyleSheet(f"color: {hint_c}; font-size: 11px; background: transparent;")
        self.add_track_btn.setStyleSheet(add_css)
        self.collapse_btn.setStyleSheet(col_css)
        self.corner_label.setStyleSheet(
            f"background: {corner_bg}; color: {corner_c}; font-size: 10px; "
            f"border-right: 1px solid {corner_b}; border-bottom: 1px solid {corner_b};"
        )
        self.tracks_host.setStyleSheet(f"background: {panel_bg};")
        self.ruler.set_theme(self._dark)
        for row in self.tracks.values():
            row.set_theme(self._dark)

    def toggle_collapsed(self):
        self._collapsed = not self._collapsed
        self.body.setVisible(not self._collapsed)
        self.collapse_btn.setText("展开" if self._collapsed else "收起")
        if self._collapsed:
            self.setMaximumHeight(34)
        else:
            self.setMaximumHeight(320)

    def _handle_track_selected(self, track_id):
        self.select_track(track_id, emit=True)

    def select_track(self, track_id, *, emit=False):
        if track_id not in self.tracks:
            track_id = "voice"
        self._selected_track = track_id
        for key, row in self.tracks.items():
            row.set_selected(key == track_id)
        if emit:
            self.trackSelected.emit(track_id)

    def _sync_extra_track_rows(self, extra_tracks):
        desired_ids = [trk["id"] for trk in extra_tracks]
        # Remove deleted rows
        for old_id in list(self._extra_track_ids):
            if old_id not in desired_ids:
                row = self.tracks.pop(old_id, None)
                if row is not None:
                    self.tracks_layout.removeWidget(row)
                    row.deleteLater()
        # Ensure rows exist and match current order/code/title
        for order_idx, trk in enumerate(extra_tracks, 1):
            spec = extra_track_spec(trk, order_idx)
            tid = trk["id"]
            if tid not in self.tracks:
                self._append_track_row(spec)
            else:
                self.tracks[tid].update_spec(spec)
        self._extra_track_ids = desired_ids
        if self._selected_track not in self.tracks:
            self.select_track("voice", emit=False)
        else:
            self.select_track(self._selected_track, emit=False)

    def refresh(self, *, duration, settings, voice_label="", music_label="", voice_fx_name=""):
        from .audio_track_fx import fx_active_flags, normalize_extra_tracks, track_fx_active_flags
        dur = max(0.0, float(duration or 0.0))
        self._duration = dur if dur > 0 else 10.0
        self.ruler.set_duration(self._duration)
        self.duration_badge.setText(f"时长 {_format_time(dur)}" if dur > 0 else "时长 --")

        # A1 Voice
        use_voice = bool(settings.get("use_voice"))
        voice_mode = settings.get("voice_pool_mode", "task")
        voice_active = use_voice and voice_mode != "none"
        v_comp, v_eq = track_fx_active_flags(settings, "voice")
        v_badges = []
        if voice_active:
            v_badges.append(f"音量 {int(settings.get('voice_volume', 100))}%")
            if v_eq:
                v_badges.append("EQ")
            if v_comp:
                v_badges.append("COMP")
            if voice_fx_name:
                v_badges.append(f"空间:{voice_fx_name}")
            v_title = voice_label or "任务人声"
        elif not use_voice:
            v_title = "已静音（点击左侧开关启用人声）"
        else:
            v_title = "当前模式：不使用人声"
        self.tracks["voice"].set_enabled_state(use_voice)
        self.tracks["voice"].canvas.update_visual(enabled=voice_active, title=v_title, badges=v_badges)

        # A2 Music
        use_music = bool(settings.get("music_enabled"))
        m_comp, m_eq = track_fx_active_flags(settings, "music")
        m_badges = []
        fade_ratio = 0.0
        if use_music:
            vol = int(settings.get("voice_music_volume", 30)) if voice_active else int(settings.get("music_volume", 100))
            m_badges.append(f"音量 {vol}%")
            if m_eq:
                m_badges.append("EQ")
            if m_comp:
                m_badges.append("COMP")
            if voice_active and settings.get("voice_duck"):
                m_badges.append("自动闪避")
            if voice_active and settings.get("voice_eq"):
                m_badges.append("人声避让EQ")
            fade_s = float(settings.get("fade_seconds", 0.0) or 0.0)
            if fade_s > 0:
                m_badges.append(f"淡入淡出 {fade_s:g}s")
                if dur > 0:
                    fade_ratio = min(0.35, fade_s / dur)
            m_title = music_label or "默认音乐池"
        else:
            m_title = "已静音（拖入音频文件或点左侧开关启用）"
        self.tracks["music"].set_enabled_state(use_music)
        self.tracks["music"].canvas.update_visual(
            enabled=use_music, title=m_title, badges=m_badges, fade_ratio=fade_ratio
        )

        # A3 Original background audio
        keep_audio = bool(settings.get("keep_audio"))
        suppressed = keep_audio and voice_active
        o_comp, o_eq = track_fx_active_flags(settings, "original")
        o_badges = []
        if not keep_audio:
            o_title = "已静音（不保留底层背景视频原声）"
        elif suppressed:
            o_title = "已启用 · A1 人声开启时自动避让静音"
            o_badges.append("人声优先")
        else:
            o_title = "保留底层背景视频原声（减速时自动变速适配）"
            if o_eq:
                o_badges.append("EQ")
            if o_comp:
                o_badges.append("COMP")
            o_badges.append("原声输出")
        self.tracks["original"].set_enabled_state(keep_audio)
        self.tracks["original"].canvas.update_visual(
            enabled=keep_audio, suppressed=suppressed, title=o_title, badges=o_badges
        )

        # A4+ Extensible custom tracks
        extra_tracks = normalize_extra_tracks(settings.get("extra_audio_tracks"))
        self._sync_extra_track_rows(extra_tracks)
        for trk in extra_tracks:
            tid = trk["id"]
            row = self.tracks[tid]
            enabled = bool(trk.get("enabled", True))
            path = str(trk.get("path") or "").strip()
            has_file = bool(path)
            e_comp, e_eq = fx_active_flags(trk.get("fx"))
            badges = []
            e_fade_ratio = 0.0
            e_offset_ratio = 0.0
            if enabled and has_file:
                badges.append(f"音量 {int(trk.get('volume', 100))}%")
                if e_eq:
                    badges.append("EQ")
                if e_comp:
                    badges.append("COMP")
                start_s = float(trk.get("start_seconds", 0.0) or 0.0)
                if start_s > 0.01:
                    badges.append(f"+{start_s:g}s")
                    if dur > 0:
                        e_offset_ratio = min(0.8, start_s / dur)
                if trk.get("loop", True):
                    badges.append("循环")
                fade_s = float(trk.get("fade_seconds", 0.0) or 0.0)
                if fade_s > 0 and dur > 0:
                    e_fade_ratio = min(0.35, fade_s / dur)
                title = Path(path).name
            elif not enabled:
                title = f"已静音 · {Path(path).name}" if has_file else "已静音（拖入音频文件或点 + 选择）"
            else:
                title = "空轨道（拖入音频文件或点左侧 + 选择）"
            row.set_enabled_state(enabled)
            row.canvas.update_visual(
                enabled=enabled and has_file,
                title=title,
                badges=badges,
                fade_ratio=e_fade_ratio,
                offset_ratio=e_offset_ratio,
            )


class AudioInspectorPanel(QtWidgets.QWidget):
    """Right-side audio inspector synchronized with core (A1-A3) and extensible custom (A4+) tracks."""

    trackFocusChanged = QtCore.pyqtSignal(str)
    trackFxChanged = QtCore.pyqtSignal()
    extraTracksChanged = QtCore.pyqtSignal()
    addTrackRequested = QtCore.pyqtSignal()
    deleteTrackRequested = QtCore.pyqtSignal(str)

    def __init__(self, voice_card, music_card, mix_widget, keep_audio_checkbox, *, preset_store=None, initial_fx=None, initial_extra_tracks=None, parent=None):
        super().__init__(parent)
        from .audio_track_fx import AudioTrackPresetStore, normalize_extra_tracks, normalized as normalize_track_fx_all
        from .audio_track_fx_ui import TrackProcessorPanel

        self.voice_card = voice_card
        self.music_card = music_card
        self.mix_widget = mix_widget
        self.keep_audio_checkbox = keep_audio_checkbox
        self.preset_store = preset_store or AudioTrackPresetStore()
        self._dark = False
        self._extra_tracks = normalize_extra_tracks(initial_extra_tracks)
        self._active_track_id = "voice"
        self._syncing_extra = False

        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(8)

        # Segmented track switcher
        bar = QtWidgets.QHBoxLayout()
        bar.setSpacing(4)
        self._buttons = {}
        self._btn_meta = (
            ("voice", "A1 人声", "#2563eb"),
            ("music", "A2 音乐", "#d97706"),
            ("original", "A3 原声", "#059669"),
            ("all", "全部", "#64748b"),
        )
        self._btn_group = QtWidgets.QButtonGroup(self)
        self._btn_group.setExclusive(True)
        for key, label, _accent in self._btn_meta:
            btn = QtWidgets.QToolButton(self)
            btn.setText(label)
            btn.setCheckable(True)
            btn.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Fixed)
            btn.clicked.connect(lambda _c=False, k=key: self.show_track(k, emit=True))
            self._btn_group.addButton(btn)
            self._buttons[key] = btn
            bar.addWidget(btn)
        root.addLayout(bar)

        self.track_processors = {
            "voice": TrackProcessorPanel("voice", "A1 人声轨", "#2563eb", preset_store=self.preset_store, parent=self),
            "music": TrackProcessorPanel("music", "A2 背景音乐", "#d97706", preset_store=self.preset_store, parent=self),
            "original": TrackProcessorPanel("original", "A3 背景原声", "#059669", preset_store=self.preset_store, parent=self),
        }
        for track_id, proc in self.track_processors.items():
            proc.changed.connect(self.trackFxChanged.emit)
            proc.presetsUpdated.connect(lambda tid=track_id: self._sync_all_preset_lists(tid))

        # Voice section
        self.voice_section = QtWidgets.QWidget(self)
        v_layout = QtWidgets.QVBoxLayout(self.voice_section)
        v_layout.setContentsMargins(0, 0, 0, 0)
        v_layout.setSpacing(8)
        v_layout.addWidget(voice_card)
        v_layout.addWidget(self.track_processors["voice"])
        root.addWidget(self.voice_section)

        # Music section
        self.music_section = QtWidgets.QWidget(self)
        m_layout = QtWidgets.QVBoxLayout(self.music_section)
        m_layout.setContentsMargins(0, 0, 0, 0)
        m_layout.setSpacing(8)
        m_layout.addWidget(music_card)
        m_layout.addWidget(self.track_processors["music"])

        self.mix_box = QtWidgets.QGroupBox("音乐混音、闪避与人声避让", self.music_section)
        mix_box_layout = QtWidgets.QVBoxLayout(self.mix_box)
        mix_box_layout.setContentsMargins(8, 8, 8, 8)
        mix_widget.setVisible(True)
        mix_box_layout.addWidget(mix_widget)
        m_layout.addWidget(self.mix_box)
        root.addWidget(self.music_section)

        # Original background audio section
        self.original_section = QtWidgets.QWidget(self)
        o_root = QtWidgets.QVBoxLayout(self.original_section)
        o_root.setContentsMargins(0, 0, 0, 0)
        o_root.setSpacing(8)

        orig_card = QtWidgets.QFrame(self.original_section)
        orig_card.setObjectName("audioOriginalCard")
        orig_card.setStyleSheet("QFrame#audioOriginalCard { border: 1px solid #059669; border-radius: 7px; }")
        o_layout = QtWidgets.QVBoxLayout(orig_card)
        o_layout.setContentsMargins(10, 8, 10, 8)
        o_layout.setSpacing(6)
        o_title = QtWidgets.QLabel("A3 背景原声轨", orig_card)
        o_title.setStyleSheet("font-weight: 600;")
        o_layout.addWidget(o_title)
        o_layout.addWidget(keep_audio_checkbox)
        self.original_note = WrappedHint(
            "当 A1 人声轨关闭时，启用此轨可保留底层背景视频自带的原声（减速适配时自动同步变速）。"
            "当 A1 人声轨启用时，为避免人声打架，背景原声会自动避让静音。",
            orig_card,
        )
        self.original_note.setWordWrap(True)
        o_layout.addWidget(self.original_note)
        o_root.addWidget(orig_card)
        o_root.addWidget(self.track_processors["original"])
        root.addWidget(self.original_section)

        # Extensible custom track section (A4, A5, A6...)
        self.extra_section = QtWidgets.QWidget(self)
        e_root = QtWidgets.QVBoxLayout(self.extra_section)
        e_root.setContentsMargins(0, 0, 0, 0)
        e_root.setSpacing(8)

        self.extra_card = QtWidgets.QGroupBox("自定义扩展音轨", self.extra_section)
        e_form = QtWidgets.QFormLayout(self.extra_card)
        e_form.setContentsMargins(8, 10, 8, 8)
        e_form.setSpacing(6)

        hdr_row = QtWidgets.QHBoxLayout()
        self.extra_enable = QtWidgets.QCheckBox("启用此音轨", self.extra_card)
        self.extra_enable.toggled.connect(self._on_extra_fields_changed)
        hdr_row.addWidget(self.extra_enable)
        hdr_row.addStretch(1)
        self.extra_delete_btn = QtWidgets.QToolButton(self.extra_card)
        self.extra_delete_btn.setText("删除此轨")
        self.extra_delete_btn.clicked.connect(self._delete_current_extra_track)
        hdr_row.addWidget(self.extra_delete_btn)
        e_form.addRow(hdr_row)

        self.extra_name = QtWidgets.QLineEdit(self.extra_card)
        self.extra_name.setPlaceholderText("例如：雨声氛围 / 转场音效 / 副轨音乐")
        self.extra_name.editingFinished.connect(self._on_extra_fields_changed)
        e_form.addRow("轨道名称", self.extra_name)

        file_row = QtWidgets.QHBoxLayout()
        self.extra_path = QtWidgets.QLineEdit(self.extra_card)
        self.extra_path.setReadOnly(True)
        self.extra_path.setPlaceholderText("未选择音频（可直接拖到下方时间线轨道）")
        file_row.addWidget(self.extra_path, 1)
        self.extra_choose_btn = QtWidgets.QToolButton(self.extra_card)
        self.extra_choose_btn.setText("选择…")
        self.extra_choose_btn.clicked.connect(self._choose_extra_file)
        file_row.addWidget(self.extra_choose_btn)
        self.extra_clear_btn = QtWidgets.QToolButton(self.extra_card)
        self.extra_clear_btn.setText("清空")
        self.extra_clear_btn.clicked.connect(self._clear_extra_file)
        file_row.addWidget(self.extra_clear_btn)
        e_form.addRow("音频文件", file_row)

        self.extra_volume = QtWidgets.QSpinBox(self.extra_card)
        self.extra_volume.setRange(0, 200)
        self.extra_volume.setSuffix(" %")
        self.extra_volume.valueChanged.connect(self._on_extra_fields_changed)
        e_form.addRow("音量", self.extra_volume)

        self.extra_start = QtWidgets.QDoubleSpinBox(self.extra_card)
        self.extra_start.setRange(0.0, 3600.0)
        self.extra_start.setDecimals(2)
        self.extra_start.setSingleStep(0.5)
        self.extra_start.setSuffix(" 秒")
        self.extra_start.valueChanged.connect(self._on_extra_fields_changed)
        e_form.addRow("进场偏移", self.extra_start)

        self.extra_fade = QtWidgets.QDoubleSpinBox(self.extra_card)
        self.extra_fade.setRange(0.0, 5.0)
        self.extra_fade.setDecimals(2)
        self.extra_fade.setSingleStep(0.1)
        self.extra_fade.setSuffix(" 秒")
        self.extra_fade.valueChanged.connect(self._on_extra_fields_changed)
        e_form.addRow("淡入淡出", self.extra_fade)

        self.extra_loop = QtWidgets.QCheckBox("音频短于视频时自动循环铺满", self.extra_card)
        self.extra_loop.toggled.connect(self._on_extra_fields_changed)
        e_form.addRow(self.extra_loop)

        e_root.addWidget(self.extra_card)

        self.extra_processor = TrackProcessorPanel("extra", "自定义音轨", "#7c3aed", preset_store=self.preset_store, parent=self.extra_section)
        self.extra_processor.changed.connect(self._on_extra_fx_changed)
        self.extra_processor.presetsUpdated.connect(lambda: self._sync_all_preset_lists("extra"))
        e_root.addWidget(self.extra_processor)
        root.addWidget(self.extra_section)

        root.addStretch(1)
        self.set_track_fx_values(normalize_track_fx_all({"audio_track_fx": initial_fx})["audio_track_fx"])
        self.set_theme(False)
        self.show_track("voice", emit=False)

    def set_theme(self, dark):
        self._dark = bool(dark)
        if self._dark:
            btn_bg, btn_txt, btn_b, hover_bg = "#181e2a", "#cbd5e1", "#334155", "#232c3d"
        else:
            btn_bg, btn_txt, btn_b, hover_bg = "#f1f5f9", "#334155", "#cbd5e1", "#e2e8f0"
        for key, _label, accent in self._btn_meta:
            btn = self._buttons[key]
            btn.setStyleSheet(
                f"QToolButton {{ padding: 4px 6px; border-radius: 6px; border: 1px solid {btn_b}; "
                f"background: {btn_bg}; color: {btn_txt}; font-size: 11px; font-weight: 600; }} "
                f"QToolButton:checked {{ background: {accent}; color: #ffffff; border-color: {accent}; }} "
                f"QToolButton:hover:!checked {{ background: {hover_bg}; }}"
            )
        for proc in self.track_processors.values():
            proc.set_theme(self._dark)
        self.extra_processor.set_theme(self._dark)

    def _sync_all_preset_lists(self, source_key):
        for tid, proc in self.track_processors.items():
            if tid != source_key:
                proc.reload_presets()
        if source_key != "extra":
            self.extra_processor.reload_presets()

    def track_fx_values(self):
        return {tid: proc.value() for tid, proc in self.track_processors.items()}

    def set_track_fx_values(self, raw_all):
        from .audio_track_fx import normalized as normalize_track_fx_all
        resolved = normalize_track_fx_all({"audio_track_fx": raw_all})["audio_track_fx"]
        for tid, proc in self.track_processors.items():
            proc.set_value(resolved[tid])

    def extra_tracks_values(self):
        return copy.deepcopy(self._extra_tracks)

    def set_extra_tracks_values(self, raw_list):
        from .audio_track_fx import normalize_extra_tracks
        self._extra_tracks = normalize_extra_tracks(raw_list)
        if self._active_track_id not in ("voice", "music", "original", "all"):
            if self._find_extra_track(self._active_track_id) is None:
                self.show_track("voice", emit=False)
            else:
                self._load_extra_track_into_ui(self._active_track_id)

    def _find_extra_track(self, track_id):
        for idx, trk in enumerate(self._extra_tracks, 1):
            if trk["id"] == track_id:
                return idx, trk
        return None

    def _load_extra_track_into_ui(self, track_id):
        found = self._find_extra_track(track_id)
        if found is None:
            return False
        order_idx, trk = found
        spec = extra_track_spec(trk, order_idx)
        self._syncing_extra = True
        try:
            self.extra_card.setTitle(f"{spec['code']} {trk['name']}")
            self.extra_enable.setChecked(bool(trk.get("enabled", True)))
            self.extra_name.setText(str(trk.get("name", "")))
            self.extra_path.setText(str(trk.get("path", "")))
            self.extra_path.setToolTip(str(trk.get("path", "")))
            self.extra_volume.setValue(int(trk.get("volume", 100)))
            self.extra_start.setValue(float(trk.get("start_seconds", 0.0)))
            self.extra_fade.setValue(float(trk.get("fade_seconds", 0.2)))
            self.extra_loop.setChecked(bool(trk.get("loop", True)))
            self.extra_processor.set_header(f"{spec['code']} {trk['name']}", spec["color"])
            self.extra_processor.set_value(trk.get("fx"))
        finally:
            self._syncing_extra = False
        return True

    def _on_extra_fields_changed(self, *_args):
        if self._syncing_extra:
            return
        found = self._find_extra_track(self._active_track_id)
        if found is None:
            return
        order_idx, trk = found
        trk["enabled"] = self.extra_enable.isChecked()
        new_name = self.extra_name.text().strip() or f"自定义音轨 {order_idx}"
        trk["name"] = new_name
        trk["path"] = self.extra_path.text().strip()
        trk["volume"] = int(self.extra_volume.value())
        trk["start_seconds"] = round(float(self.extra_start.value()), 3)
        trk["fade_seconds"] = round(float(self.extra_fade.value()), 3)
        trk["loop"] = self.extra_loop.isChecked()
        spec = extra_track_spec(trk, order_idx)
        self.extra_card.setTitle(f"{spec['code']} {new_name}")
        self.extra_processor.set_header(f"{spec['code']} {new_name}", spec["color"])
        self.extraTracksChanged.emit()

    def _on_extra_fx_changed(self):
        if self._syncing_extra:
            return
        found = self._find_extra_track(self._active_track_id)
        if found is None:
            return
        _order_idx, trk = found
        trk["fx"] = self.extra_processor.value()
        self.extraTracksChanged.emit()

    def _choose_extra_file(self):
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self,
            "选择音频文件",
            "",
            "音频文件 (*.mp3 *.wav *.flac *.aac *.m4a *.ogg *.opus *.wma);;所有文件 (*.*)",
        )
        if not path:
            return
        self.set_extra_track_file(self._active_track_id, path)

    def _clear_extra_file(self):
        self.set_extra_track_file(self._active_track_id, "")

    def set_extra_track_file(self, track_id, path):
        found = self._find_extra_track(track_id)
        if found is None:
            return False
        _idx, trk = found
        trk["path"] = str(path or "").strip()
        if trk["path"]:
            trk["enabled"] = True
        if self._active_track_id == track_id:
            self._load_extra_track_into_ui(track_id)
        self.extraTracksChanged.emit()
        return True

    def set_extra_track_enabled(self, track_id, enabled):
        found = self._find_extra_track(track_id)
        if found is None:
            return False
        _idx, trk = found
        trk["enabled"] = bool(enabled)
        if self._active_track_id == track_id:
            self._load_extra_track_into_ui(track_id)
        self.extraTracksChanged.emit()
        return True

    def add_extra_track(self, path=""):
        from .audio_track_fx import new_extra_track
        idx = len(self._extra_tracks) + 1
        name = Path(path).stem if path else f"自定义音轨 {idx}"
        trk = new_extra_track(index=idx, name=name, path=path)
        self._extra_tracks.append(trk)
        self.show_track(trk["id"], emit=True)
        self.extraTracksChanged.emit()
        return trk

    def remove_extra_track(self, track_id):
        before = len(self._extra_tracks)
        self._extra_tracks = [t for t in self._extra_tracks if t["id"] != track_id]
        if len(self._extra_tracks) == before:
            return False
        if self._active_track_id == track_id:
            self.show_track("voice", emit=True)
        self.extraTracksChanged.emit()
        return True

    def _delete_current_extra_track(self):
        if self._active_track_id not in ("voice", "music", "original", "all"):
            self.deleteTrackRequested.emit(self._active_track_id)

    def show_track(self, key, *, emit=False):
        if key in self._buttons:
            self._active_track_id = key
            self._buttons[key].setChecked(True)
            show_all = key == "all"
            self.voice_section.setVisible(show_all or key == "voice")
            self.music_section.setVisible(show_all or key == "music")
            self.original_section.setVisible(show_all or key == "original")
            self.extra_section.setVisible(False)
            if emit and key in ("voice", "music", "original"):
                self.trackFocusChanged.emit(key)
            return

        # Extensible custom track (A4+)
        if self._load_extra_track_into_ui(key):
            self._active_track_id = key
            self._btn_group.setExclusive(False)
            for btn in self._buttons.values():
                btn.setChecked(False)
            self._btn_group.setExclusive(True)
            self.voice_section.setVisible(False)
            self.music_section.setVisible(False)
            self.original_section.setVisible(False)
            self.extra_section.setVisible(True)
            if emit:
                self.trackFocusChanged.emit(key)
            return

        self.show_track("voice", emit=emit)
