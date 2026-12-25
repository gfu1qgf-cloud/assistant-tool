"""Interactive visual gesture recorder dialog for Quick Workbench mouse gesture settings."""
from qt_compat import QtCore, QtGui, QtWidgets
from .gesture_config import GESTURE_ACTIONS, format_gesture_arrows, normalize_gesture_code
from .gesture_engine import GestureTracker


class GesturePadWidget(QtWidgets.QWidget):
    """Mini dark drawing canvas that records a mouse gesture using the real RDP recognizer."""

    gesture_recorded = QtCore.Signal(str)

    def __init__(self, *, allow_diagonals=True, threshold=16, parent=None):
        super().__init__(parent)
        self.setMinimumSize(250, 175)
        self.setCursor(QtCore.Qt.CursorShape.CrossCursor)
        self._allow_diagonals = bool(allow_diagonals)
        self._threshold = max(10, int(threshold))
        self._drawing = False
        self._tracker = None
        self._points = []
        self._preview_code = ""

    def clear_pad(self):
        self._drawing = False
        self._tracker = None
        self._points = []
        self._preview_code = ""
        self.update()

    def mousePressEvent(self, event):
        if event.button() in (QtCore.Qt.MouseButton.LeftButton, QtCore.Qt.MouseButton.RightButton):
            pt = event.position().toPoint()
            self._drawing = True
            self._points = [pt]
            self._preview_code = ""
            self._tracker = GestureTracker(
                pt.x(), pt.y(),
                threshold=self._threshold,
                allow_diagonals=self._allow_diagonals,
            )
            self.update()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drawing and self._tracker is not None:
            pt = event.position().toPoint()
            if not self._points or (pt - self._points[-1]).manhattanLength() >= 3:
                self._points.append(pt)
            activated, _changed = self._tracker.feed(pt.x(), pt.y())
            if activated and self._tracker.code:
                self._preview_code = self._tracker.code
            self.update()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._drawing and event.button() in (QtCore.Qt.MouseButton.LeftButton, QtCore.Qt.MouseButton.RightButton):
            self._drawing = False
            code = self._tracker.code if self._tracker is not None else ""
            self._tracker = None
            if code:
                self._preview_code = code
                self.gesture_recorded.emit(code)
            self.update()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, _event):
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        rect = QtCore.QRectF(self.rect()).adjusted(1.5, 1.5, -1.5, -1.5)

        border = QtGui.QColor(56, 189, 248, 210) if self._drawing else QtGui.QColor(71, 85, 105, 190)
        painter.setPen(QtGui.QPen(border, 1.6))
        painter.setBrush(QtGui.QColor(15, 23, 42))
        painter.drawRoundedRect(rect, 12, 12)

        if len(self._points) >= 2:
            path = QtGui.QPainterPath()
            path.moveTo(QtCore.QPointF(self._points[0]))
            for pt in self._points[1:]:
                path.lineTo(QtCore.QPointF(pt))
            for width, color in (
                (9.0, QtGui.QColor(56, 189, 248, 70)),
                (3.0, QtGui.QColor(125, 211, 252, 235)),
            ):
                pen = QtGui.QPen(
                    color, width,
                    QtCore.Qt.PenStyle.SolidLine,
                    QtCore.Qt.PenCapStyle.RoundCap,
                    QtCore.Qt.PenJoinStyle.RoundJoin,
                )
                painter.setPen(pen)
                painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
                painter.drawPath(path)

        if self._preview_code:
            painter.setFont(QtGui.QFont("Segoe UI", 16, QtGui.QFont.Weight.DemiBold))
            painter.setPen(QtGui.QColor(224, 242, 254, 230))
            painter.drawText(rect.adjusted(0, 8, 0, -8), QtCore.Qt.AlignmentFlag.AlignTop | QtCore.Qt.AlignmentFlag.AlignHCenter, format_gesture_arrows(self._preview_code))
        else:
            painter.setFont(QtGui.QFont("Microsoft YaHei UI", 10))
            painter.setPen(QtGui.QColor(148, 163, 184))
            painter.drawText(rect, QtCore.Qt.AlignmentFlag.AlignCenter, "在此按住鼠标左键\n直接画出想要的手势")


class GestureRuleDialog(QtWidgets.QDialog):
    """Dialog for adding or editing a mouse gesture rule by drawing or clicking arrows."""

    def __init__(self, *, rule=None, existing_codes=(), allow_diagonals=True, threshold=16, parent=None):
        super().__init__(parent)
        self.setWindowTitle("编辑手势规则" if rule else "新增手势规则")
        self.setMinimumWidth(480)
        self._existing_codes = set(existing_codes)
        self._allow_diagonals = bool(allow_diagonals)
        initial = dict(rule or {"gesture": "", "action": "window_toggle_topmost", "shortcut": "", "enabled": True})

        layout = QtWidgets.QVBoxLayout(self)

        hint = QtWidgets.QLabel("在左侧画板按住左键直接画出手势，或点击右侧 8 方向按钮组合（最多 4 段）：", self)
        hint.setWordWrap(True)
        layout.addWidget(hint)

        record_row = QtWidgets.QHBoxLayout()
        self.pad = GesturePadWidget(allow_diagonals=allow_diagonals, threshold=threshold, parent=self)
        self.pad.gesture_recorded.connect(self._set_gesture_code)
        record_row.addWidget(self.pad, 1)

        keypad_box = QtWidgets.QVBoxLayout()
        grid = QtWidgets.QGridLayout()
        grid.setSpacing(4)
        arrow_grid = (
            ("↖", 0, 0), ("↑", 0, 1), ("↗", 0, 2),
            ("←", 1, 0), ("清空", 1, 1), ("→", 1, 2),
            ("↙", 2, 0), ("↓", 2, 1), ("↘", 2, 2),
        )
        for text, r, c in arrow_grid:
            btn = QtWidgets.QPushButton(text, self)
            btn.setFixedSize(44, 38)
            if text == "清空":
                btn.clicked.connect(self._clear_gesture)
            else:
                if not allow_diagonals and text in {"↖", "↗", "↙", "↘"}:
                    btn.setEnabled(False)
                btn.clicked.connect(lambda _checked=False, arrow=text: self._append_arrow(arrow))
            grid.addWidget(btn, r, c)
        keypad_box.addLayout(grid)

        back_btn = QtWidgets.QPushButton("退格删除最后一段", self)
        back_btn.clicked.connect(self._backspace_arrow)
        keypad_box.addWidget(back_btn)
        keypad_box.addStretch()
        record_row.addLayout(keypad_box)
        layout.addLayout(record_row)

        form = QtWidgets.QFormLayout()
        self.gesture_edit = QtWidgets.QLineEdit(self)
        self.gesture_edit.setPlaceholderText("请先在上方画板绘制或点击方向按钮（也可输入 ↑↓←→↖↗↙↘）")
        self.gesture_edit.setText(format_gesture_arrows(initial.get("gesture", "")))
        form.addRow("当前手势：", self.gesture_edit)

        self.action_combo = QtWidgets.QComboBox(self)
        for action_id, label, category in GESTURE_ACTIONS:
            self.action_combo.addItem(f"[{category}] {label}", action_id)
        idx = self.action_combo.findData(initial.get("action", "window_toggle_topmost"))
        if idx >= 0:
            self.action_combo.setCurrentIndex(idx)
        form.addRow("执行动作：", self.action_combo)

        self.shortcut_edit = QtWidgets.QLineEdit(self)
        self.shortcut_edit.setPlaceholderText("仅「自定义快捷键」时填写，例如 Ctrl+Shift+S")
        self.shortcut_edit.setText(str(initial.get("shortcut") or ""))
        self.shortcut_edit.setEnabled(self.action_combo.currentData() == "custom_shortcut")
        self.action_combo.currentIndexChanged.connect(
            lambda _i: self.shortcut_edit.setEnabled(self.action_combo.currentData() == "custom_shortcut")
        )
        form.addRow("自定义快捷键：", self.shortcut_edit)

        self.enabled_chk = QtWidgets.QCheckBox("启用此手势规则", self)
        self.enabled_chk.setChecked(bool(initial.get("enabled", True)))
        form.addRow("", self.enabled_chk)
        layout.addLayout(form)

        self.error_label = QtWidgets.QLabel("", self)
        self.error_label.setStyleSheet("color: #dc2626;")
        self.error_label.setWordWrap(True)
        self.error_label.hide()
        layout.addWidget(self.error_label)

        buttons = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.StandardButton.Ok | QtWidgets.QDialogButtonBox.StandardButton.Cancel,
            self,
        )
        buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Ok).setText("确定")
        buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self._result_rule = None

    def _set_gesture_code(self, code):
        self.gesture_edit.setText(format_gesture_arrows(code))
        self.error_label.hide()

    def _append_arrow(self, arrow):
        current = normalize_gesture_code(self.gesture_edit.text())
        updated = normalize_gesture_code(current + arrow)
        self.gesture_edit.setText(format_gesture_arrows(updated))
        self.error_label.hide()

    def _backspace_arrow(self):
        current = normalize_gesture_code(self.gesture_edit.text())
        self.gesture_edit.setText(format_gesture_arrows(current[:-1]))
        self.error_label.hide()

    def _clear_gesture(self):
        self.gesture_edit.clear()
        self.pad.clear_pad()
        self.error_label.hide()

    def _show_error(self, message):
        self.error_label.setText(message)
        self.error_label.show()

    def _on_accept(self):
        code = normalize_gesture_code(self.gesture_edit.text())
        if not code:
            self._show_error("请先在画板中画出手势，或点击右侧方向按钮设置手势方向。")
            return
        if code in self._existing_codes:
            self._show_error(f"手势 {format_gesture_arrows(code)} 已存在，请换一个方向组合或先修改原规则。")
            return
        action_id = self.action_combo.currentData()
        shortcut = self.shortcut_edit.text().strip()
        if action_id == "custom_shortcut" and not shortcut:
            self._show_error("选择了「自定义快捷键」，请填写按键组合（例如 Ctrl+Shift+S）。")
            return
        self._result_rule = {
            "gesture": code,
            "action": action_id,
            "shortcut": shortcut,
            "enabled": self.enabled_chk.isChecked(),
        }
        self.accept()

    def rule(self):
        return self._result_rule
