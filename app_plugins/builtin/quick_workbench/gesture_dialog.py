"""Interactive visual gesture recorder dialogs for directional and multi-stroke text gestures."""
from qt_compat import QtCore, QtGui, QtWidgets
from .gesture_config import GESTURE_ACTIONS, format_gesture_arrows, normalize_gesture_code
from .gesture_engine import GestureTracker
from .text_gesture import normalize_strokes_for_storage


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


class TextGesturePadWidget(QtWidgets.QWidget):
    """Multi-stroke drawing canvas for recording custom text/character gesture templates."""

    strokes_changed = QtCore.Signal(int)

    def __init__(self, initial_strokes=None, parent=None):
        super().__init__(parent)
        self.setMinimumSize(280, 210)
        self.setCursor(QtCore.Qt.CursorShape.CrossCursor)
        self._drawing = False
        self._current = []
        self._strokes = []
        self._load_normalized(initial_strokes)

    def _load_normalized(self, strokes):
        if not strokes:
            return
        pad = 28.0
        size = 154.0
        ox = 63.0
        oy = pad
        self._strokes = [
            [QtCore.QPointF(ox + float(x) * size, oy + float(y) * size) for x, y in stroke]
            for stroke in strokes
            if len(stroke) >= 2
        ]

    def clear_strokes(self):
        self._drawing = False
        self._current = []
        self._strokes = []
        self.strokes_changed.emit(0)
        self.update()

    def undo_stroke(self):
        if self._strokes:
            self._strokes.pop()
            self.strokes_changed.emit(len(self._strokes))
            self.update()

    def normalized_strokes(self):
        raw = [[(pt.x(), pt.y()) for pt in stroke] for stroke in self._strokes if len(stroke) >= 2]
        return normalize_strokes_for_storage(raw)

    def stroke_count(self):
        return len(self._strokes)

    def mousePressEvent(self, event):
        if event.button() in (QtCore.Qt.MouseButton.LeftButton, QtCore.Qt.MouseButton.RightButton):
            self._drawing = True
            self._current = [event.position()]
            self.update()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drawing:
            pt = event.position()
            if not self._current or (pt - self._current[-1]).manhattanLength() >= 3.0:
                self._current.append(pt)
                self.update()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._drawing and event.button() in (QtCore.Qt.MouseButton.LeftButton, QtCore.Qt.MouseButton.RightButton):
            self._drawing = False
            if len(self._current) >= 2:
                self._strokes.append(self._current)
                self.strokes_changed.emit(len(self._strokes))
            self._current = []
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

        guide_pen = QtGui.QPen(QtGui.QColor(51, 65, 85, 110), 1.0, QtCore.Qt.PenStyle.DashLine)
        painter.setPen(guide_pen)
        painter.drawLine(QtCore.QPointF(rect.center().x(), rect.top() + 14), QtCore.QPointF(rect.center().x(), rect.bottom() - 14))
        painter.drawLine(QtCore.QPointF(rect.left() + 14, rect.center().y()), QtCore.QPointF(rect.right() - 14, rect.center().y()))

        all_strokes = list(self._strokes) + ([self._current] if len(self._current) >= 2 else [])
        if all_strokes:
            for stroke in all_strokes:
                path = QtGui.QPainterPath()
                path.moveTo(stroke[0])
                for pt in stroke[1:]:
                    path.lineTo(pt)
                for width, color in (
                    (8.5, QtGui.QColor(56, 189, 248, 68)),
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
        else:
            painter.setFont(QtGui.QFont("Microsoft YaHei UI", 10))
            painter.setPen(QtGui.QColor(148, 163, 184))
            painter.drawText(rect, QtCore.Qt.AlignmentFlag.AlignCenter, "按住左键分多笔写出文字或符号\n（如「丁」「X」「O」）")


class TextGestureDialog(QtWidgets.QDialog):
    """Dialog for recording or editing a multi-stroke text gesture template."""

    def __init__(self, *, template=None, existing_names=(), parent=None):
        super().__init__(parent)
        self.setWindowTitle("编辑文字手势" if template else "新增文字手势")
        self.setMinimumWidth(460)
        self._existing_names = set(existing_names)
        initial = dict(template or {"name": "", "action": "window_toggle_topmost", "shortcut": "", "enabled": True, "strokes": []})

        layout = QtWidgets.QVBoxLayout(self)
        hint = QtWidgets.QLabel("在画板中按住左键分多笔写出想要的文字或符号，然后命名并绑定动作：", self)
        hint.setWordWrap(True)
        layout.addWidget(hint)

        self.pad = TextGesturePadWidget(initial.get("strokes"), self)
        layout.addWidget(self.pad)

        pad_tools = QtWidgets.QHBoxLayout()
        self.stroke_info = QtWidgets.QLabel(f"当前笔画：{self.pad.stroke_count()} 笔", self)
        self.pad.strokes_changed.connect(lambda n: self.stroke_info.setText(f"当前笔画：{n} 笔"))
        undo_btn = QtWidgets.QPushButton("撤销上一笔", self)
        clear_btn = QtWidgets.QPushButton("清空重写", self)
        undo_btn.clicked.connect(self.pad.undo_stroke)
        clear_btn.clicked.connect(self.pad.clear_strokes)
        pad_tools.addWidget(self.stroke_info)
        pad_tools.addStretch()
        pad_tools.addWidget(undo_btn)
        pad_tools.addWidget(clear_btn)
        layout.addLayout(pad_tools)

        form = QtWidgets.QFormLayout()
        self.name_edit = QtWidgets.QLineEdit(self)
        self.name_edit.setMaxLength(12)
        self.name_edit.setPlaceholderText("例如：丁、X、O、十")
        self.name_edit.setText(str(initial.get("name") or ""))
        form.addRow("字符 / 名称：", self.name_edit)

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

        self.enabled_chk = QtWidgets.QCheckBox("启用此文字手势", self)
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
        self._result_template = None

    def _show_error(self, message):
        self.error_label.setText(message)
        self.error_label.show()

    def _on_accept(self):
        name = self.name_edit.text().strip()
        if not name:
            self._show_error("请填写文字手势名称（例如「丁」）。")
            return
        if name in self._existing_names:
            self._show_error(f"文字手势「{name}」已存在，请换一个名称或先编辑原条目。")
            return
        strokes = self.pad.normalized_strokes()
        if not strokes:
            self._show_error("请先在上方画板中写出该文字手势。")
            return
        action_id = self.action_combo.currentData()
        shortcut = self.shortcut_edit.text().strip()
        if action_id == "custom_shortcut" and not shortcut:
            self._show_error("选择了「自定义快捷键」，请填写按键组合。")
            return
        self._result_template = {
            "name": name,
            "action": action_id,
            "shortcut": shortcut,
            "enabled": self.enabled_chk.isChecked(),
            "strokes": strokes,
        }
        self.accept()

    def template(self):
        return self._result_template
