"""Fairlight-style per-track Compressor & 4-Band Parametric EQ widgets with Light/Dark theme support and cross-project presets."""
import copy
import math
from qt_compat import QtCore, QtGui, QtWidgets

from .audio_track_fx import (
    BAND_TYPES,
    AudioTrackPresetStore,
    biquad_response_db,
    compressor_transfer_db,
    default_track_fx,
    normalize_track_fx,
)

BAND_COLORS = ("#0284c7", "#0d9488", "#d97706", "#9333ea")
BAND_COLORS_DARK = ("#38bdf8", "#2dd4bf", "#fbbf24", "#c084fc")
BAND_LABELS = ("B1 低切", "B2 中低", "B3 中高", "B4 高频")


class _NoWheelCombo(QtWidgets.QComboBox):
    def wheelEvent(self, event):
        event.ignore()


class _NoWheelDoubleSpin(QtWidgets.QDoubleSpinBox):
    def wheelEvent(self, event):
        event.ignore()


class CompressorCurveWidget(QtWidgets.QWidget):
    """Real-time Fairlight-style compressor transfer curve (-60 dB to 0 dB) with Light/Dark themes."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._comp = default_track_fx()["comp"]
        self._dark = False
        self.setFixedHeight(96)
        self.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Fixed)

    def set_theme(self, dark):
        self._dark = bool(dark)
        self.update()

    def set_comp(self, comp):
        self._comp = dict(comp)
        self.update()

    def paintEvent(self, _event):
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
        rect = self.rect()

        if self._dark:
            bg, border, grid, ref_c, axis_c = "#0f141e", "#293347", "#1e293b", "#334155", "#94a3b8"
            curve_on, curve_off, thresh_on, status_on, status_off = "#38bdf8", "#64748b", "#f59e0b", "#e2e8f0", "#94a3b8"
            dot_ring = "#0f172a"
        else:
            bg, border, grid, ref_c, axis_c = "#f8fafc", "#cbd5e1", "#e2e8f0", "#cbd5e1", "#475569"
            curve_on, curve_off, thresh_on, status_on, status_off = "#0284c7", "#94a3b8", "#d97706", "#0f172a", "#64748b"
            dot_ring = "#ffffff"

        painter.fillRect(rect, QtGui.QColor(bg))
        painter.setPen(QtGui.QPen(QtGui.QColor(border), 1))
        painter.drawRoundedRect(rect.adjusted(0, 0, -1, -1), 6, 6)

        plot = QtCore.QRectF(28.0, 8.0, max(20.0, rect.width() - 36.0), max(20.0, rect.height() - 22.0))
        min_db, max_db = -60.0, 0.0

        def map_pt(in_db, out_db):
            x = plot.left() + (in_db - min_db) / (max_db - min_db) * plot.width()
            clamped_out = max(min_db, min(max_db, out_db))
            y = plot.bottom() - (clamped_out - min_db) / (max_db - min_db) * plot.height()
            return QtCore.QPointF(x, y)

        grid_pen = QtGui.QPen(QtGui.QColor(grid), 1)
        font = painter.font()
        font.setPointSize(7)
        painter.setFont(font)
        for db in (-48, -36, -24, -12, 0):
            p = map_pt(db, db)
            painter.setPen(grid_pen)
            painter.drawLine(QtCore.QPointF(plot.left(), p.y()), QtCore.QPointF(plot.right(), p.y()))
            painter.drawLine(QtCore.QPointF(p.x(), plot.top()), QtCore.QPointF(p.x(), plot.bottom()))
            if db in (-48, -24, 0):
                painter.setPen(QtGui.QColor(axis_c))
                painter.drawText(2, int(p.y()) - 6, 24, 12, QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter, str(db))

        painter.setPen(QtGui.QPen(QtGui.QColor(ref_c), 1.0, QtCore.Qt.PenStyle.DashLine))
        painter.drawLine(map_pt(min_db, min_db), map_pt(max_db, max_db))

        enabled = bool(self._comp.get("enabled"))
        thresh = float(self._comp.get("threshold_db", -18.0))
        ratio = float(self._comp.get("ratio", 3.0))
        makeup = float(self._comp.get("makeup_db", 0.0))

        tp = map_pt(thresh, thresh)
        painter.setPen(QtGui.QPen(QtGui.QColor(thresh_on if enabled else curve_off), 1.0, QtCore.Qt.PenStyle.DotLine))
        painter.drawLine(QtCore.QPointF(tp.x(), plot.top()), QtCore.QPointF(tp.x(), plot.bottom()))

        comp_no_makeup = dict(self._comp, makeup_db=0.0)
        path_final = QtGui.QPainterPath()
        path_raw = QtGui.QPainterPath()
        steps = 60
        for i in range(steps + 1):
            in_db = min_db + (max_db - min_db) * (i / steps)
            pt_raw = map_pt(in_db, compressor_transfer_db(in_db, comp_no_makeup))
            pt_final = map_pt(in_db, compressor_transfer_db(in_db, self._comp))
            if i == 0:
                path_raw.moveTo(pt_raw)
                path_final.moveTo(pt_final)
            else:
                path_raw.lineTo(pt_raw)
                path_final.lineTo(pt_final)

        if enabled and makeup > 0.05:
            raw_c = QtGui.QColor(curve_on)
            raw_c.setAlpha(110)
            painter.setPen(QtGui.QPen(raw_c, 1.2, QtCore.Qt.PenStyle.DashLine))
            painter.drawPath(path_raw)

        painter.setPen(QtGui.QPen(QtGui.QColor(curve_on if enabled else curve_off), 2.0))
        painter.drawPath(path_final)

        dot_pt = map_pt(thresh, compressor_transfer_db(thresh, self._comp))
        painter.setBrush(QtGui.QColor(thresh_on if enabled else curve_off))
        painter.setPen(QtGui.QPen(QtGui.QColor(dot_ring), 1.5))
        painter.drawEllipse(dot_pt, 4.0, 4.0)

        painter.setPen(QtGui.QColor(status_on if enabled else status_off))
        status = f"阈值 {thresh:.0f}dB · {ratio:.1f}:1 · 补偿 +{makeup:.1f}dB" if enabled else "压缩器已旁通（点击上方启用）"
        painter.drawText(
            QtCore.QRectF(plot.left() + 4, plot.top() + 1, plot.width() - 8, 14),
            QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter,
            status,
        )


class EqualizerCurveWidget(QtWidgets.QWidget):
    """Interactive Fairlight-style 4-band log-frequency EQ curve (drag nodes for freq/gain, wheel for Q)."""

    bandSelected = QtCore.pyqtSignal(int)
    bandEdited = QtCore.pyqtSignal(int, float, float, float)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._eq = default_track_fx()["eq"]
        self._selected_band = 0
        self._dragging_band = -1
        self._dark = False
        self.setFixedHeight(124)
        self.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Fixed)
        self.setCursor(QtCore.Qt.CursorShape.CrossCursor)
        self.setToolTip("拖动圆点调整频段频率与增益，滚轮调整当前频段 Q 值")

    def set_theme(self, dark):
        self._dark = bool(dark)
        self.update()

    def set_eq(self, eq, selected_band=None):
        self._eq = copy.deepcopy(eq)
        if selected_band is not None:
            self._selected_band = max(0, min(3, int(selected_band)))
        self.update()

    def _plot_rect(self):
        return QtCore.QRectF(28.0, 8.0, max(20.0, self.width() - 36.0), max(20.0, self.height() - 24.0))

    def _freq_to_x(self, freq, plot):
        f_min, f_max = 20.0, 20000.0
        clamped = max(f_min, min(f_max, float(freq)))
        ratio = math.log10(clamped / f_min) / math.log10(f_max / f_min)
        return plot.left() + ratio * plot.width()

    def _x_to_freq(self, x, plot):
        f_min, f_max = 20.0, 20000.0
        ratio = max(0.0, min(1.0, (x - plot.left()) / max(1.0, plot.width())))
        return f_min * math.pow(f_max / f_min, ratio)

    def _db_to_y(self, db, plot):
        clamped = max(-18.0, min(18.0, float(db)))
        return plot.top() + (18.0 - clamped) / 36.0 * plot.height()

    def _y_to_db(self, y, plot):
        ratio = max(0.0, min(1.0, (y - plot.top()) / max(1.0, plot.height())))
        return 18.0 - ratio * 36.0

    def _node_pos(self, band, plot):
        x = self._freq_to_x(band["freq"], plot)
        y_db = 0.0 if band["type"] in ("highpass", "lowpass") else band["gain"]
        y = self._db_to_y(y_db, plot)
        return QtCore.QPointF(x, y)

    def mousePressEvent(self, event):
        if event.button() != QtCore.Qt.MouseButton.LeftButton:
            return super().mousePressEvent(event)
        plot = self._plot_rect()
        pos = event.position()
        best_idx = -1
        best_dist = 16.0
        for idx, band in enumerate(self._eq["bands"]):
            pt = self._node_pos(band, plot)
            dist = math.hypot(pos.x() - pt.x(), pos.y() - pt.y())
            if dist < best_dist:
                best_dist = dist
                best_idx = idx
        if best_idx >= 0:
            self._selected_band = best_idx
            self._dragging_band = best_idx
            self.bandSelected.emit(best_idx)
            self.update()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._dragging_band < 0:
            return super().mouseMoveEvent(event)
        plot = self._plot_rect()
        pos = event.position()
        idx = self._dragging_band
        band = self._eq["bands"][idx]
        freq = round(self._x_to_freq(pos.x(), plot), 1)
        gain = band["gain"] if band["type"] in ("highpass", "lowpass") else round(self._y_to_db(pos.y(), plot), 1)
        band["freq"] = freq
        band["gain"] = gain
        self.bandEdited.emit(idx, freq, gain, band["q"])
        self.update()
        event.accept()

    def mouseReleaseEvent(self, event):
        if self._dragging_band >= 0:
            self._dragging_band = -1
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def wheelEvent(self, event):
        delta = event.angleDelta().y()
        if delta == 0:
            return
        idx = self._selected_band
        band = self._eq["bands"][idx]
        step = 0.1 if delta > 0 else -0.1
        new_q = round(max(0.3, min(8.0, float(band["q"]) + step)), 2)
        if abs(new_q - band["q"]) > 1e-4:
            band["q"] = new_q
            self.bandEdited.emit(idx, band["freq"], band["gain"], new_q)
            self.update()
        event.accept()

    def paintEvent(self, _event):
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
        rect = self.rect()

        if self._dark:
            bg, border, grid, zero_c, axis_c = "#0f141e", "#293347", "#1c2434", "#3b475e", "#94a3b8"
            curve_on, curve_off, fill_rgb = "#38bdf8", "#64748b", (56, 189, 248)
            node_colors = BAND_COLORS_DARK
            node_inactive, sel_ring, unsel_ring, txt_active, txt_inactive = "#475569", "#ffffff", "#0f172a", "#0f172a", "#e2e8f0"
        else:
            bg, border, grid, zero_c, axis_c = "#f8fafc", "#cbd5e1", "#e2e8f0", "#94a3b8", "#475569"
            curve_on, curve_off, fill_rgb = "#0284c7", "#94a3b8", (2, 132, 199)
            node_colors = BAND_COLORS
            node_inactive, sel_ring, unsel_ring, txt_active, txt_inactive = "#94a3b8", "#0f172a", "#ffffff", "#ffffff", "#ffffff"

        painter.fillRect(rect, QtGui.QColor(bg))
        painter.setPen(QtGui.QPen(QtGui.QColor(border), 1))
        painter.drawRoundedRect(rect.adjusted(0, 0, -1, -1), 6, 6)

        plot = self._plot_rect()
        font = painter.font()
        font.setPointSize(7)
        painter.setFont(font)

        for db in (12, 6, 0, -6, -12):
            y = self._db_to_y(db, plot)
            painter.setPen(QtGui.QPen(QtGui.QColor(zero_c if db == 0 else grid), 1.0))
            painter.drawLine(QtCore.QPointF(plot.left(), y), QtCore.QPointF(plot.right(), y))
            painter.setPen(QtGui.QColor(axis_c))
            painter.drawText(2, int(y) - 6, 23, 12, QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter, f"{db:+d}" if db else "0")

        for freq, label in ((50, "50"), (100, "100"), (250, "250"), (500, "500"), (1000, "1k"), (2000, "2k"), (5000, "5k"), (10000, "10k")):
            x = self._freq_to_x(freq, plot)
            painter.setPen(QtGui.QPen(QtGui.QColor(grid), 1.0))
            painter.drawLine(QtCore.QPointF(x, plot.top()), QtCore.QPointF(x, plot.bottom()))
            painter.setPen(QtGui.QColor(axis_c))
            painter.drawText(int(x) - 14, int(plot.bottom()) + 2, 28, 13, QtCore.Qt.AlignmentFlag.AlignCenter, label)

        enabled = bool(self._eq.get("enabled"))
        samples = 110
        freqs = [20.0 * math.pow(1000.0, i / samples) for i in range(samples + 1)]
        dbs = biquad_response_db(self._eq["bands"], freqs)

        curve_path = QtGui.QPainterPath()
        fill_path = QtGui.QPainterPath()
        zero_y = self._db_to_y(0.0, plot)
        for i, (f, db) in enumerate(zip(freqs, dbs)):
            pt = QtCore.QPointF(self._freq_to_x(f, plot), self._db_to_y(db, plot))
            if i == 0:
                curve_path.moveTo(pt)
                fill_path.moveTo(QtCore.QPointF(pt.x(), zero_y))
                fill_path.lineTo(pt)
            else:
                curve_path.lineTo(pt)
                fill_path.lineTo(pt)
        fill_path.lineTo(QtCore.QPointF(plot.right(), zero_y))
        fill_path.closeSubpath()

        painter.save()
        painter.setClipRect(plot)
        painter.fillPath(fill_path, QtGui.QColor(fill_rgb[0], fill_rgb[1], fill_rgb[2], 42 if enabled else 16))
        painter.setPen(QtGui.QPen(QtGui.QColor(curve_on if enabled else curve_off), 2.0))
        painter.drawPath(curve_path)
        painter.restore()

        node_font = QtGui.QFont(font)
        node_font.setBold(True)
        node_font.setPointSize(7)
        painter.setFont(node_font)
        for idx, band in enumerate(self._eq["bands"]):
            pt = self._node_pos(band, plot)
            is_sel = idx == self._selected_band
            active = enabled and bool(band.get("enabled"))
            color = QtGui.QColor(node_colors[idx] if active else node_inactive)
            radius = 7.5 if is_sel else 6.0
            painter.setBrush(color)
            painter.setPen(QtGui.QPen(QtGui.QColor(sel_ring if is_sel else unsel_ring), 1.6 if is_sel else 1.1))
            painter.drawEllipse(pt, radius, radius)
            painter.setPen(QtGui.QColor(txt_active if active else txt_inactive))
            painter.drawText(
                QtCore.QRectF(pt.x() - radius, pt.y() - radius, radius * 2, radius * 2),
                QtCore.Qt.AlignmentFlag.AlignCenter,
                str(idx + 1),
            )


class TrackProcessorPanel(QtWidgets.QFrame):
    """Per-track Fairlight-style Compressor + 4-Band EQ + Cross-Project Shared Presets."""

    changed = QtCore.pyqtSignal()
    presetsUpdated = QtCore.pyqtSignal()

    def __init__(self, track_id, title, accent, preset_store=None, parent=None):
        super().__init__(parent)
        self.track_id = track_id
        self.accent = accent
        self.preset_store = preset_store or AudioTrackPresetStore()
        self._fx = default_track_fx()
        self._selected_band = 0
        self._syncing = False
        self._dark = False

        self.setObjectName("trackProcessorPanel")

        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(7)

        hdr = QtWidgets.QHBoxLayout()
        hdr.setSpacing(6)
        self.header_label = QtWidgets.QLabel(f"{title} · 压缩器与均衡器", self)
        hdr.addWidget(self.header_label, 1)
        root.addLayout(hdr)

        preset_row = QtWidgets.QHBoxLayout()
        preset_row.setSpacing(4)
        self.preset_combo = _NoWheelCombo(self)
        self.preset_combo.setToolTip("跨项目共享预设：选择后立即应用到当前音轨")
        self.preset_combo.currentIndexChanged.connect(self._on_preset_selected)
        preset_row.addWidget(self.preset_combo, 1)

        self.save_preset_btn = QtWidgets.QToolButton(self)
        self.save_preset_btn.setText("存预设")
        self.save_preset_btn.setToolTip("保存当前音轨的压缩器与均衡器为跨项目共享预设")
        self.save_preset_btn.clicked.connect(self._save_preset_clicked)
        preset_row.addWidget(self.save_preset_btn)

        self.delete_preset_btn = QtWidgets.QToolButton(self)
        self.delete_preset_btn.setText("删")
        self.delete_preset_btn.setToolTip("删除当前选中的自定义跨项目预设")
        self.delete_preset_btn.clicked.connect(self._delete_preset_clicked)
        preset_row.addWidget(self.delete_preset_btn)

        self.reset_btn = QtWidgets.QToolButton(self)
        self.reset_btn.setText("重置")
        self.reset_btn.setToolTip("关闭并归零当前音轨的压缩器与均衡器")
        self.reset_btn.clicked.connect(self._reset_clicked)
        preset_row.addWidget(self.reset_btn)
        root.addLayout(preset_row)

        # ---------------- Compressor Section ----------------
        self.comp_box = QtWidgets.QGroupBox("动态压缩器 (Dynamics)", self)
        comp_layout = QtWidgets.QVBoxLayout(self.comp_box)
        comp_layout.setContentsMargins(7, 8, 7, 7)
        comp_layout.setSpacing(5)

        self.comp_enable = QtWidgets.QCheckBox("启用压缩器", self.comp_box)
        self.comp_enable.toggled.connect(self._on_comp_ui_changed)
        comp_layout.addWidget(self.comp_enable)

        self.comp_curve = CompressorCurveWidget(self.comp_box)
        comp_layout.addWidget(self.comp_curve)

        comp_grid = QtWidgets.QGridLayout()
        comp_grid.setHorizontalSpacing(6)
        comp_grid.setVerticalSpacing(4)
        self.comp_spins = {}
        self._field_labels = []
        comp_fields = (
            ("threshold_db", "阈值 dB", -60.0, 0.0, 1.0, 1, 0, 0),
            ("ratio", "压缩比 :1", 1.0, 20.0, 0.2, 1, 0, 2),
            ("attack_ms", "启动 ms", 0.5, 200.0, 1.0, 1, 1, 0),
            ("release_ms", "释放 ms", 10.0, 2000.0, 10.0, 0, 1, 2),
            ("knee_db", "拐点 dB", 0.0, 8.0, 0.5, 1, 2, 0),
            ("makeup_db", "增益 +dB", 0.0, 24.0, 0.5, 1, 2, 2),
        )
        for key, text, low, high, step, decimals, r, c in comp_fields:
            label = QtWidgets.QLabel(text, self.comp_box)
            self._field_labels.append(label)
            spin = _NoWheelDoubleSpin(self.comp_box)
            spin.setRange(low, high)
            spin.setSingleStep(step)
            spin.setDecimals(decimals)
            spin.valueChanged.connect(self._on_comp_ui_changed)
            comp_grid.addWidget(label, r, c)
            comp_grid.addWidget(spin, r, c + 1)
            self.comp_spins[key] = spin
        comp_layout.addLayout(comp_grid)
        root.addWidget(self.comp_box)

        # ---------------- 4-Band Parametric EQ Section ----------------
        self.eq_box = QtWidgets.QGroupBox("参数均衡器 (4-Band EQ)", self)
        eq_layout = QtWidgets.QVBoxLayout(self.eq_box)
        eq_layout.setContentsMargins(7, 8, 7, 7)
        eq_layout.setSpacing(5)

        self.eq_enable = QtWidgets.QCheckBox("启用参数均衡器", self.eq_box)
        self.eq_enable.toggled.connect(self._on_eq_master_toggled)
        eq_layout.addWidget(self.eq_enable)

        self.eq_curve = EqualizerCurveWidget(self.eq_box)
        self.eq_curve.bandSelected.connect(self._select_band)
        self.eq_curve.bandEdited.connect(self._on_curve_band_edited)
        eq_layout.addWidget(self.eq_curve)

        band_bar = QtWidgets.QHBoxLayout()
        band_bar.setSpacing(4)
        self._band_buttons = []
        self._band_group = QtWidgets.QButtonGroup(self)
        self._band_group.setExclusive(True)
        for idx, blabel in enumerate(BAND_LABELS):
            btn = QtWidgets.QToolButton(self.eq_box)
            btn.setText(blabel)
            btn.setCheckable(True)
            btn.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Fixed)
            btn.clicked.connect(lambda _c=False, i=idx: self._select_band(i))
            self._band_group.addButton(btn)
            self._band_buttons.append(btn)
            band_bar.addWidget(btn)
        eq_layout.addLayout(band_bar)

        band_grid = QtWidgets.QGridLayout()
        band_grid.setHorizontalSpacing(6)
        band_grid.setVerticalSpacing(4)

        self.band_enable = QtWidgets.QCheckBox("启用此段", self.eq_box)
        self.band_enable.toggled.connect(self._on_band_ui_changed)
        band_grid.addWidget(self.band_enable, 0, 0, 1, 2)

        type_lbl = QtWidgets.QLabel("类型", self.eq_box)
        self._field_labels.append(type_lbl)
        self.band_type = _NoWheelCombo(self.eq_box)
        for key, label in BAND_TYPES:
            self.band_type.addItem(label, key)
        self.band_type.currentIndexChanged.connect(self._on_band_ui_changed)
        band_grid.addWidget(type_lbl, 0, 2)
        band_grid.addWidget(self.band_type, 0, 3)

        freq_lbl = QtWidgets.QLabel("频率 Hz", self.eq_box)
        self._field_labels.append(freq_lbl)
        self.band_freq = _NoWheelDoubleSpin(self.eq_box)
        self.band_freq.setRange(20.0, 20000.0)
        self.band_freq.setDecimals(1)
        self.band_freq.setSingleStep(10.0)
        self.band_freq.valueChanged.connect(self._on_band_ui_changed)
        band_grid.addWidget(freq_lbl, 1, 0)
        band_grid.addWidget(self.band_freq, 1, 1)

        gain_lbl = QtWidgets.QLabel("增益 dB", self.eq_box)
        self._field_labels.append(gain_lbl)
        self.band_gain = _NoWheelDoubleSpin(self.eq_box)
        self.band_gain.setRange(-18.0, 18.0)
        self.band_gain.setDecimals(1)
        self.band_gain.setSingleStep(0.5)
        self.band_gain.valueChanged.connect(self._on_band_ui_changed)
        band_grid.addWidget(gain_lbl, 1, 2)
        band_grid.addWidget(self.band_gain, 1, 3)

        q_lbl = QtWidgets.QLabel("Q 宽度", self.eq_box)
        self._field_labels.append(q_lbl)
        self.band_q = _NoWheelDoubleSpin(self.eq_box)
        self.band_q.setRange(0.3, 8.0)
        self.band_q.setDecimals(2)
        self.band_q.setSingleStep(0.1)
        self.band_q.valueChanged.connect(self._on_band_ui_changed)
        band_grid.addWidget(q_lbl, 2, 0)
        band_grid.addWidget(self.band_q, 2, 1)

        self.band_hint = QtWidgets.QLabel("可在上方曲线直接拖点调参", self.eq_box)
        band_grid.addWidget(self.band_hint, 2, 2, 1, 2)

        eq_layout.addLayout(band_grid)
        root.addWidget(self.eq_box)

        self._presets = []
        self.reload_presets()
        self.set_value(default_track_fx())
        self.set_theme(False)

    def set_header(self, title, accent):
        self.accent = accent
        self.header_label.setText(f"{title} · 压缩器与均衡器")
        self.header_label.setStyleSheet(f"font-weight: 700; font-size: 12px; color: {self.accent}; background: transparent;")

    def set_theme(self, dark):
        self._dark = bool(dark)
        if self._dark:
            panel_bg, panel_border = "#161c28", "#2e394e"
            box_bg, box_border = "#1b2332", "#334155"
            text_c, muted_c = "#f1f5f9", "#94a3b8"
            btn_bg, btn_txt, btn_border = "#1e293b", "#cbd5e1", "#3b475e"
            colors = BAND_COLORS_DARK
            checked_txt = "#0f172a"
        else:
            panel_bg, panel_border = "#ffffff", "#cbd5e1"
            box_bg, box_border = "#f8fafc", "#cbd5e1"
            text_c, muted_c = "#0f172a", "#475569"
            btn_bg, btn_txt, btn_border = "#f1f5f9", "#334155", "#cbd5e1"
            colors = BAND_COLORS
            checked_txt = "#ffffff"

        self.setStyleSheet(f"""
            QFrame#trackProcessorPanel {{
                border: 1px solid {panel_border}; border-radius: 7px; background: {panel_bg};
            }}
            QFrame#trackProcessorPanel QGroupBox {{
                color: {text_c}; background: {box_bg}; border: 1px solid {box_border};
                border-radius: 6px; margin-top: 10px; padding-top: 6px; font-weight: 600;
            }}
            QFrame#trackProcessorPanel QGroupBox::title {{
                subcontrol-origin: margin; subcontrol-position: top left;
                left: 8px; padding: 0 4px; color: {text_c};
            }}
            QFrame#trackProcessorPanel QCheckBox {{
                color: {text_c}; background: transparent; font-weight: 500;
            }}
        """)
        self.header_label.setStyleSheet(f"font-weight: 700; font-size: 12px; color: {self.accent}; background: transparent;")
        for lbl in self._field_labels:
            lbl.setStyleSheet(f"font-size: 11px; color: {text_c}; background: transparent;")
        self.band_hint.setStyleSheet(f"font-size: 10px; color: {muted_c}; background: transparent;")

        for idx, btn in enumerate(self._band_buttons):
            bcolor = colors[idx]
            btn.setStyleSheet(
                f"QToolButton {{ padding: 3px 4px; border-radius: 5px; border: 1px solid {btn_border}; "
                f"background: {btn_bg}; color: {btn_txt}; font-size: 11px; font-weight: 600; }} "
                f"QToolButton:checked {{ background: {bcolor}; color: {checked_txt}; border-color: {bcolor}; }}"
            )

        self.comp_curve.set_theme(self._dark)
        self.eq_curve.set_theme(self._dark)

    def reload_presets(self, select_id=None):
        self._syncing = True
        try:
            current_id = select_id if select_id is not None else self.preset_combo.currentData()
            self._presets = self.preset_store.list_presets()
            self.preset_combo.clear()
            self.preset_combo.addItem("选择跨项目共享预设…", "")
            for item in self._presets:
                prefix = "★ " if not item.get("builtin") else ""
                self.preset_combo.addItem(f"{prefix}{item['name']}", item["id"])
            idx = self.preset_combo.findData(current_id) if current_id else 0
            self.preset_combo.setCurrentIndex(max(0, idx))
            self._update_delete_button()
        finally:
            self._syncing = False

    def _update_delete_button(self):
        pid = self.preset_combo.currentData()
        item = next((p for p in self._presets if p["id"] == pid), None)
        self.delete_preset_btn.setEnabled(bool(item and not item.get("builtin")))

    def _on_preset_selected(self, _index):
        self._update_delete_button()
        if self._syncing:
            return
        pid = self.preset_combo.currentData()
        if not pid:
            return
        item = next((p for p in self._presets if p["id"] == pid), None)
        if item is None:
            return
        self.set_value(item["fx"])
        self.changed.emit()

    def _save_preset_clicked(self):
        current_id = self.preset_combo.currentData()
        current_item = next((p for p in self._presets if p["id"] == current_id and not p.get("builtin")), None)
        default_name = current_item["name"] if current_item else ""
        name, ok = QtWidgets.QInputDialog.getText(
            self,
            "保存跨项目音频预设",
            "输入预设名称（所有项目、所有音轨共享；同名将更新覆盖）：",
            QtWidgets.QLineEdit.EchoMode.Normal,
            default_name,
        )
        if not ok or not name.strip():
            return
        try:
            saved = self.preset_store.save_preset(name.strip(), self.value())
        except Exception as error:
            QtWidgets.QMessageBox.warning(self, "保存预设失败", str(error))
            return
        self.reload_presets(select_id=saved["id"])
        self.presetsUpdated.emit()

    def _delete_preset_clicked(self):
        pid = self.preset_combo.currentData()
        item = next((p for p in self._presets if p["id"] == pid and not p.get("builtin")), None)
        if item is None:
            return
        reply = QtWidgets.QMessageBox.question(
            self,
            "删除共享预设",
            f"确定删除跨项目预设“{item['name']}”吗？\n不会影响已经应用该参数的现有项目。",
        )
        if reply != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        try:
            deleted = self.preset_store.delete_preset(pid)
        except Exception as error:
            QtWidgets.QMessageBox.warning(self, "删除预设失败", str(error))
            return
        if deleted:
            self.reload_presets(select_id="")
            self.presetsUpdated.emit()

    def _reset_clicked(self):
        self.set_value(default_track_fx())
        self._syncing = True
        self.preset_combo.setCurrentIndex(0)
        self._syncing = False
        self._update_delete_button()
        self.changed.emit()

    def value(self):
        return copy.deepcopy(self._fx)

    def set_value(self, raw_fx):
        self._fx = normalize_track_fx(raw_fx)
        self._syncing = True
        try:
            comp = self._fx["comp"]
            self.comp_enable.setChecked(bool(comp["enabled"]))
            for key, spin in self.comp_spins.items():
                spin.setValue(float(comp[key]))
            self.comp_curve.set_comp(comp)

            eq = self._fx["eq"]
            self.eq_enable.setChecked(bool(eq["enabled"]))
            self._band_buttons[self._selected_band].setChecked(True)
            self._load_band_into_controls(self._selected_band)
            self.eq_curve.set_eq(eq, self._selected_band)
        finally:
            self._syncing = False

    def _select_band(self, index):
        self._selected_band = max(0, min(3, int(index)))
        self._syncing = True
        try:
            self._band_buttons[self._selected_band].setChecked(True)
            self._load_band_into_controls(self._selected_band)
            self.eq_curve.set_eq(self._fx["eq"], self._selected_band)
        finally:
            self._syncing = False

    def _load_band_into_controls(self, index):
        band = self._fx["eq"]["bands"][index]
        self.band_enable.setChecked(bool(band["enabled"]))
        idx = self.band_type.findData(band["type"])
        self.band_type.setCurrentIndex(max(0, idx))
        self.band_freq.setValue(float(band["freq"]))
        self.band_gain.setValue(float(band["gain"]))
        self.band_q.setValue(float(band["q"]))
        self.band_gain.setEnabled(band["type"] not in ("highpass", "lowpass"))

    def _on_comp_ui_changed(self, *_args):
        if self._syncing:
            return
        comp = self._fx["comp"]
        comp["enabled"] = self.comp_enable.isChecked()
        for key, spin in self.comp_spins.items():
            comp[key] = float(spin.value())
        self.comp_curve.set_comp(comp)
        self.changed.emit()

    def _on_eq_master_toggled(self, checked):
        if self._syncing:
            return
        self._fx["eq"]["enabled"] = bool(checked)
        self.eq_curve.set_eq(self._fx["eq"], self._selected_band)
        self.changed.emit()

    def _on_band_ui_changed(self, *_args):
        if self._syncing:
            return
        band = self._fx["eq"]["bands"][self._selected_band]
        band["enabled"] = self.band_enable.isChecked()
        btype = self.band_type.currentData() or "peaking"
        band["type"] = btype
        band["freq"] = float(self.band_freq.value())
        band["gain"] = float(self.band_gain.value())
        band["q"] = float(self.band_q.value())
        self.band_gain.setEnabled(btype not in ("highpass", "lowpass"))
        self.eq_curve.set_eq(self._fx["eq"], self._selected_band)
        self.changed.emit()

    def _on_curve_band_edited(self, idx, freq, gain, q):
        if self._syncing:
            return
        self._selected_band = idx
        band = self._fx["eq"]["bands"][idx]
        band["freq"] = float(freq)
        band["gain"] = float(gain)
        band["q"] = float(q)
        if not self._fx["eq"]["enabled"]:
            self._fx["eq"]["enabled"] = True
        self._syncing = True
        try:
            self.eq_enable.setChecked(True)
            self._band_buttons[idx].setChecked(True)
            self._load_band_into_controls(idx)
        finally:
            self._syncing = False
        self.eq_curve.set_eq(self._fx["eq"], idx)
        self.changed.emit()
