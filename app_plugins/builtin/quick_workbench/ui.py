"""Non-modal floating file drop target and a small format-aware action panel."""
import math
from pathlib import Path

from qt_compat import QtCore, QtGui, QtWidgets


class _MoveSurface(QtWidgets.QWidget):
    clicked = QtCore.pyqtSignal()

    def __init__(self, window):
        super().__init__(window)
        self.workbench = window
        self.origin = None
        self.moving = False
        self.setCursor(QtCore.Qt.CursorShape.OpenHandCursor)

    def mousePressEvent(self, event):
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            self.origin = event.globalPosition().toPoint()
            self.initial_pos = self.workbench.pos()
            self.moving = False
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self.origin is not None and event.buttons() & QtCore.Qt.MouseButton.LeftButton:
            delta = event.globalPosition().toPoint() - self.origin
            if self.moving or delta.manhattanLength() >= QtWidgets.QApplication.startDragDistance():
                self.moving = True
                self.workbench.move_on_screen(self.initial_pos + delta, event.globalPosition().toPoint())
                self.workbench.anchor = self.workbench.pos()
            event.accept()
        else:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self.origin is not None and event.button() == QtCore.Qt.MouseButton.LeftButton:
            self.origin = None
            if not self.moving:
                self.clicked.emit()
            event.accept()
        else:
            super().mouseReleaseEvent(event)


class _Ball(_MoveSurface):
    def paintEvent(self, _event):
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        p.setPen(QtGui.QPen(QtGui.QColor("#D7FFF4" if self.workbench.hot else "#659C93"), 2))
        p.setBrush(QtGui.QColor("#008F78" if self.workbench.hot else "#075E54"))
        p.drawEllipse(self.rect().adjusted(3, 3, -3, -3))
        p.setPen(QtGui.QColor("white"))
        font = p.font()
        font.setBold(True)
        font.setPointSizeF(17)
        p.setFont(font)
        p.drawText(self.rect(), QtCore.Qt.AlignmentFlag.AlignCenter, "快")
        p.end()

    def contextMenuEvent(self, event):
        menu = QtWidgets.QMenu(self)
        menu.addAction("打开快捷工作台", self.workbench.show_panel)
        menu.addAction("隐藏悬浮球", lambda: self.workbench.plugin.set_visible(False))
        menu.exec(event.globalPos())


class _CutAnimation(QtWidgets.QWidget):
    def __init__(self, parent):
        super().__init__(parent)
        self.setFixedHeight(75)
        self.setAccessibleName("图片切割示意动画")
        self.axis = "horizontal"
        self.progress = 0.0
        self.animation = QtCore.QVariantAnimation(self)
        self.animation.setStartValue(0.0)
        self.animation.setEndValue(1.0)
        self.animation.setDuration(670)
        self.animation.valueChanged.connect(self._frame)
        self.hide()

    def play(self, axis):
        self.axis = axis
        self.animation.stop()
        self.progress = 0.0
        self.show()
        self.animation.start()

    def _frame(self, value):
        self.progress = float(value)
        self.update()

    @staticmethod
    def _blade(painter, center, progress):
        angle = progress * math.tau * 2
        teeth = []
        for index in range(28):
            radius = 10 if index % 2 else 13
            phase = angle + index * math.tau / 28
            teeth.append(center + QtCore.QPointF(radius * math.cos(phase), radius * math.sin(phase)))
        painter.setBrush(QtGui.QColor("#D3DBE7"))
        painter.setPen(QtGui.QPen(QtGui.QColor("#40516A"), 1.5))
        painter.drawPolygon(QtGui.QPolygonF(teeth))
        painter.setBrush(QtGui.QColor("#506884"))
        painter.drawEllipse(center, 3, 3)

    def paintEvent(self, _event):
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        rect = QtCore.QRectF((self.width() - 118) / 2, 14, 118, 48)
        vertical_line = self.axis == "horizontal"
        shift = max(0, (self.progress - 0.72) / 0.28) * 6
        cx, cy = rect.center().x(), rect.center().y()
        if vertical_line:
            first = QtCore.QRectF(rect.left() - shift, rect.top(), rect.width() / 2, rect.height())
            second = QtCore.QRectF(cx + shift, rect.top(), rect.width() / 2, rect.height())
            blade = QtCore.QPointF(cx, rect.top() + rect.height() * min(1, self.progress / .75))
        else:
            first = QtCore.QRectF(rect.left(), rect.top() - shift, rect.width(), rect.height() / 2)
            second = QtCore.QRectF(rect.left(), cy + shift, rect.width(), rect.height() / 2)
            blade = QtCore.QPointF(rect.left() + rect.width() * min(1, self.progress / .75), cy)
        painter.setPen(QtGui.QPen(QtGui.QColor("#328779"), 1))
        painter.setBrush(QtGui.QColor("#8AD4C6"))
        painter.drawRoundedRect(first, 4, 4)
        painter.setBrush(QtGui.QColor("#A4E1D5"))
        painter.drawRoundedRect(second, 4, 4)
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(QtGui.QColor("#F5D767"))
        painter.drawEllipse(first.topLeft() + QtCore.QPointF(12, 9), 4, 4)
        for part in (first, second):
            x, y = part.left(), part.bottom()
            painter.setBrush(QtGui.QColor("#338D77"))
            painter.drawPolygon(QtGui.QPolygonF([
                QtCore.QPointF(x + 2, y - 3), QtCore.QPointF(x + part.width() * 0.35, y - part.height() * 0.48),
                QtCore.QPointF(x + part.width() * 0.58, y - part.height() * 0.23),
                QtCore.QPointF(part.right() - 2, y - 3),
            ]))
        if self.progress < .88:
            self._blade(painter, blade, self.progress)
        painter.end()


class WorkbenchWindow(QtWidgets.QWidget):
    BALL_SIZE = 57
    PANEL_WIDTH = 365

    def __init__(self, plugin):
        flags = (QtCore.Qt.WindowType.Tool | QtCore.Qt.WindowType.FramelessWindowHint
                 | QtCore.Qt.WindowType.WindowStaysOnTopHint)
        # No Qt owner window: the ball stays available while the main window
        # is minimized. The plugin explicitly hides and releases it on stop.
        super().__init__(None, flags)
        self.plugin = plugin
        self.setWindowTitle("快捷工作台")
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAcceptDrops(True)
        self.anchor = None
        self.hot = False
        self.files = ()
        self.paths = []
        self.busy = False
        self.expanded = False

        self.ball = _Ball(self)
        self.ball.setAccessibleName("快捷工作台悬浮球")
        self.ball.setToolTip("把文件拖到这里，或单击打开；可拖动位置，右键可隐藏。")
        self.ball.clicked.connect(self.show_panel)
        self.panel = QtWidgets.QFrame(self)
        self.panel.setObjectName("quickWorkbenchPanel")
        layout = QtWidgets.QVBoxLayout(self.panel)
        layout.setContentsMargins(12, 9, 12, 11)
        layout.setSpacing(6)

        header = QtWidgets.QHBoxLayout()
        grip = _MoveSurface(self)
        grip.setParent(self.panel)
        grip_layout = QtWidgets.QHBoxLayout(grip)
        grip_layout.setContentsMargins(0, 0, 0, 0)
        title = self._label("快捷工作台", grip)
        title.setAttribute(QtCore.Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        font = title.font()
        font.setBold(True)
        title.setFont(font)
        grip_layout.addWidget(title)
        header.addWidget(grip, 1)
        fold = QtWidgets.QToolButton(self.panel)
        fold.setText("折叠")
        fold.clicked.connect(self.show_ball)
        header.addWidget(fold)
        hide = QtWidgets.QToolButton(self.panel)
        hide.setText("隐藏")
        hide.clicked.connect(lambda: plugin.set_visible(False))
        header.addWidget(hide)
        layout.addLayout(header)

        inputs = QtWidgets.QHBoxLayout()
        self.selection = self._label("把文件拖到这里", self.panel)
        self.selection.setWordWrap(True)
        inputs.addWidget(self.selection, 1)
        browse = QtWidgets.QPushButton("选文件…", self.panel)
        browse.clicked.connect(self._browse)
        inputs.addWidget(browse)
        layout.addLayout(inputs)

        self.no_action = self._label("", self.panel)
        self.no_action.setWordWrap(True)
        layout.addWidget(self.no_action)
        self.controls = {}
        for operation in plugin.operations.values():
            card = QtWidgets.QGroupBox(operation.title, self.panel)
            body = QtWidgets.QVBoxLayout(card)
            hint = self._label(operation.description, card)
            hint.setWordWrap(True)
            body.addWidget(hint)
            row = QtWidgets.QHBoxLayout()
            choice = QtWidgets.QComboBox(card)
            for label, _options in operation.choices:
                choice.addItem(label)
            if operation.choices:
                row.addWidget(choice, 1)
            else:
                choice.hide()
            run = QtWidgets.QPushButton(operation.run_label, card)
            run.clicked.connect(lambda _=False, key=operation.key: self._run(key))
            row.addWidget(run)
            body.addLayout(row)
            layout.addWidget(card)
            self.controls[operation.key] = (card, choice, run)

        self.cut = _CutAnimation(self.panel)
        layout.addWidget(self.cut)
        self.status = self._label("", self.panel)
        self.status.setWordWrap(True)
        self.status.setMinimumHeight(27)
        layout.addWidget(self.status)
        self.open_output = QtWidgets.QPushButton("打开成品目录", self.panel)
        self.open_output.clicked.connect(self._open_output)
        self.open_output.hide()
        layout.addWidget(self.open_output)
        self.panel.hide()
        self._render_actions()
        self._set_hot(False)

    @staticmethod
    def _label(text, parent):
        label = QtWidgets.QLabel(text, parent)
        label.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        return label

    def move_on_screen(self, position, screen_point=None):
        screen = QtGui.QGuiApplication.screenAt(screen_point or position) or self.screen()
        if screen is not None:
            area = screen.availableGeometry()
            position = QtCore.QPoint(max(area.left(), min(position.x(), area.right() - self.width() + 1)),
                                     max(area.top(), min(position.y(), area.bottom() - self.height() + 1)))
        self.move(position)

    def _default_anchor(self):
        area = self.screen().availableGeometry()
        return area.bottomRight() - QtCore.QPoint(self.BALL_SIZE + 23, self.BALL_SIZE + 95)

    def show_ball(self):
        self.expanded = False
        self.panel.hide()
        self.ball.show()
        self.setFixedSize(self.BALL_SIZE, self.BALL_SIZE)
        if self.anchor is None:
            self.anchor = self._default_anchor()
        self.move_on_screen(self.anchor)
        self.show()
        self.raise_()

    def show_panel(self):
        if not self.expanded:
            self.anchor = self.pos()
        self.expanded = True
        self.ball.hide()
        self.panel.show()
        self._fit_panel()
        self.show()
        self.raise_()

    def _fit_panel(self):
        if self.expanded:
            self.panel.resize(self.PANEL_WIDTH, self.panel.height())
            self.panel.layout().activate()
            height = self.panel.layout().totalHeightForWidth(self.PANEL_WIDTH)
            if height < 0:
                height = self.panel.sizeHint().height()
            self.setFixedSize(self.PANEL_WIDTH, max(115, height))
            self.move_on_screen(self.pos())

    def resizeEvent(self, event):
        self.ball.setGeometry(self.rect())
        self.panel.setGeometry(self.rect())
        super().resizeEvent(event)

    def closeEvent(self, event):
        self.plugin.set_visible(False)
        event.ignore()

    @staticmethod
    def _local_urls(event):
        return [url.toLocalFile() for url in event.mimeData().urls() if url.isLocalFile() and url.toLocalFile()]

    def _set_hot(self, hot):
        self.hot = hot
        edge = "#11AE8C" if hot else "palette(mid)"
        self.panel.setStyleSheet(f"#quickWorkbenchPanel {{background: palette(window); border: 2px solid {edge}; border-radius: 11px;}}")
        self.ball.update()

    def dragEnterEvent(self, event):
        if event.possibleActions() & QtCore.Qt.DropAction.CopyAction and self._local_urls(event):
            self._set_hot(True)
            event.setDropAction(QtCore.Qt.DropAction.CopyAction)
            event.accept()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        if self.hot and event.possibleActions() & QtCore.Qt.DropAction.CopyAction:
            event.setDropAction(QtCore.Qt.DropAction.CopyAction)
            event.accept()
        else:
            event.ignore()

    def dragLeaveEvent(self, event):
        self._set_hot(False)
        event.accept()

    def dropEvent(self, event):
        self._set_hot(False)
        paths = self._local_urls(event)
        if paths and event.possibleActions() & QtCore.Qt.DropAction.CopyAction:
            self.set_files(paths)
            self.show_panel()
            event.setDropAction(QtCore.Qt.DropAction.CopyAction)
            event.accept()
        else:
            event.ignore()

    def _browse(self):
        paths, _ = QtWidgets.QFileDialog.getOpenFileNames(self, "选择要处理的文件",
                                                       str(Path(self.files[0]).parent) if self.files else "")
        if paths:
            self.set_files(paths)

    def set_files(self, paths):
        self.files = tuple(dict.fromkeys(str(Path(path)) for path in paths if Path(path).is_absolute()))
        if not self.busy:
            self.cut.animation.stop()
            self.cut.hide()
            self.set_status("")
        self._render_actions()
        self._fit_panel()

    def _render_actions(self):
        count = len(self.files)
        short_names = [Path(file).name for file in self.files[:2]]
        names = "、".join(name if len(name) <= 22 else name[:21] + "…" for name in short_names)
        self.selection.setText(f"{count} 个文件 · {names}" + (" 等" if count > 2 else "") if count else "把文件拖到这里")
        self.selection.setToolTip("\n".join(short_names))
        available = False
        for key, (card, _choice, run) in self.controls.items():
            compatible = sum(self.plugin.operations[key].matches(path) for path in self.files)
            card.setVisible(bool(compatible))
            run.setEnabled(not self.busy and bool(compatible))
            run.setText(self.plugin.operations[key].run_label + (f" · {compatible} 张" if key == "image_split" and compatible > 1 else ""))
            available |= bool(compatible)
        self.no_action.setVisible(not available)
        self.no_action.setText("这些文件暂时没有可用功能，原文件未修改。" if count else "支持拖入或选择文件，工作台会按文件类型列出功能。")

    def _run(self, key):
        _card, choice, _run = self.controls[key]
        selected = max(0, choice.currentIndex())
        if self.plugin.start_operation(key, self.files, selected) and key == "image_split" and self.plugin.settings["animate"]:
            self.cut.play(self.plugin.operations[key].choices[selected][1]["axis"])
            self._fit_panel()

    def set_busy(self, busy):
        self.busy = busy
        self._render_actions()

    def set_status(self, message):
        self.status.setText(message)
        self._fit_panel()

    def show_result(self, result):
        self.paths = result["paths"]
        failures = result["failures"]
        self.status.setToolTip("\n".join(failures))
        note = ("\n" + failures[0][:120]) if failures else ""
        self.open_output.setVisible(bool(self.paths))
        self.set_status(result["summary"] + note)

    def _open_output(self):
        if self.paths:
            QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(Path(self.paths[0]).parent)))
