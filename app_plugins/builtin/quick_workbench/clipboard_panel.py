"""Compact hover dashboard, embedded in the existing floating window."""
from html import escape
from pathlib import Path

from qt_compat import QtCore, QtWidgets


def panel_placement(ball, area, item_count, has_tasks=False):
    width = min(294, max(100, area.width() - 18))
    height = min(55 + max(1, min(6, item_count)) * 35 + (39 if has_tasks else 0),
                 max(85, area.height() - 18))
    right = area.right() - ball.right()
    left = ball.left() - area.left()
    extend_right = right >= width + 14 or right >= left
    x = round(ball.right() + 14 if extend_right else ball.left() - 14 - width)
    y = round(ball.center().y() - min(height / 2, 49))
    x = max(area.left() + 4, min(x, area.right() - width - 3))
    y = max(area.top() + 4, min(y, area.bottom() - height - 3))
    rect = QtCore.QRect(x, y, width, height)
    start = ball.right() - 1 if extend_right else rect.right() - 1
    end = rect.left() + 2 if extend_right else ball.left() + 1
    bridge = QtCore.QRectF(min(start, end), ball.center().y() - 8, abs(end - start), 16)
    return rect, bridge


def clip_caption(item):
    if item.kind == "files":
        label = Path(item.value[0]).name
        return ("文件", f"{label} +{len(item.value)-1}" if len(item.value) > 1 else label)
    if item.kind == "image":
        return "图片", "剪贴板截图"
    return "文字", " ".join(item.value.replace("\x00", "").split())


class ClipboardPanel(QtWidgets.QFrame):
    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.confirm_key = None
        self.rows = {}
        self.setObjectName("clipDashboard")
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_StyledBackground)
        self.setStyleSheet("""
        #clipDashboard {
            background: rgba(20, 24, 33, 242);
            border: 1px solid rgba(255, 255, 255, 38);
            border-radius: 12px;
        }
        #clipTitle { color: #F8FAFC; font-size: 13px; font-weight: 600; }
        #clipDetail { color: #94A3B8; font-size: 11px; }
        #taskCaption {
            color: #7DD3FC; font-size: 12px; font-weight: 600;
            padding-top: 6px; border-top: 1px solid rgba(255, 255, 255, 18);
        }
        #taskDetail { color: #CBD5E1; font-size: 11px; }
        #clipRow {
            background: rgba(255, 255, 255, 13);
            border: 1px solid rgba(255, 255, 255, 16);
            border-radius: 7px;
        }
        #clipRow:hover { background: rgba(255, 255, 255, 22); }
        #clipCopy {
            color: #E2E8F0; text-align: left; border: none;
            padding: 3px 6px; border-radius: 4px; background: transparent;
        }
        #clipCopy:hover { color: #FFFFFF; background: rgba(125, 211, 252, 28); }
        #clipDelete, #clipLock {
            color: #94A3B8; border: none; padding: 2px 4px;
            border-radius: 5px; background: transparent;
        }
        #clipDelete:hover { color: #FDA4AF; background: rgba(244, 63, 94, 52); }
        #clipLock[locked="true"] { color: #FCD34D; }
        #clipLock:hover { color: #F8FAFC; background: rgba(255, 255, 255, 24); }
        """)
        self.shell = QtWidgets.QVBoxLayout(self)
        self.shell.setContentsMargins(11, 10, 11, 10)
        self.shell.setSpacing(6)
        self.title = self._label("clipTitle")
        self.detail = self._label("clipDetail")
        self.shell.addWidget(self.title)
        self.shell.addWidget(self.detail)
        self.scroll = QtWidgets.QScrollArea(self)
        self.scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setStyleSheet("""
        QScrollArea { background: transparent; border: none; }
        QScrollArea > QWidget > QWidget { background: transparent; }
        QScrollBar:vertical { background: transparent; width: 5px; margin: 2px 0; }
        QScrollBar::handle:vertical { background: rgba(148, 163, 184, 110); min-height: 20px; border-radius: 2px; }
        QScrollBar::handle:vertical:hover { background: rgba(148, 163, 184, 175); }
        QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; border: none; }
        QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
        """)
        self.shell.addWidget(self.scroll, 1)
        self.task_caption = self._label("taskCaption")
        self.task_detail = self._label("taskDetail")
        self.task_detail.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Fixed)
        for label in (self.task_caption, self.task_detail):
            self.shell.addWidget(label)
            label.hide()
        self.hide()

    def set_task_indicator(self, indicator):
        percent = f" · {indicator.percent}%" if indicator.percent is not None else ""
        self.task_caption.setText(indicator.caption + percent)
        description = " · ".join(" ".join(part.split()) for part in (indicator.title, indicator.stage) if part)
        self.task_detail.setText(description)
        self.task_detail.setToolTip(f"<qt>{escape(description)}</qt>" if description else "")
        self.task_caption.setVisible(indicator.active)
        self.task_detail.setVisible(indicator.active)

    def _label(self, name, parent=None):
        label = QtWidgets.QLabel(parent=self if parent is None else parent)
        label.setObjectName(name)
        label.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        return label

    def _button(self, parent, name, text, hint, action):
        btn = QtWidgets.QPushButton(text, parent)
        btn.setObjectName(name)
        btn.setToolTip(hint)
        btn.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        btn.clicked.connect(action)
        return btn

    def _delete(self, item):
        if item.locked and self.confirm_key != item.key:
            if self.confirm_key in self.rows:
                self.rows[self.confirm_key][0].setText("×")
            self.confirm_key = item.key
            self.rows[item.key][0].setText("确定")
            self.detail.setText("再点一次「确定」，删除这条锁定记录。")
            return
        self.window.plugin.clipboard_action("delete_confirmed" if item.locked else "delete", item.key)

    def rebuild(self, items):
        scroll = self.scroll.verticalScrollBar().value()
        self.confirm_key = None
        self.rows.clear()
        previous = self.scroll.takeWidget()
        if previous is not None:
            previous.hide()
            previous.deleteLater()
        contents = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(contents)
        layout.setContentsMargins(0, 1, 4, 1)
        layout.setSpacing(4)
        self.scroll.setWidget(contents)
        locked = [item for item in items if item.locked]
        self.title.setText(f"已锁定   /   {len(locked):02d}")
        retention = "锁定项自动加密保留"
        self.detail.setText(retention + ("   ·   左侧 × 删除" if locked else "   ·   锁定小球后显示在这里"))
        for item in locked:
            kind, content = clip_caption(item)
            row = QtWidgets.QFrame(contents)
            row.setObjectName("clipRow")
            row.setFixedHeight(31)
            line = QtWidgets.QHBoxLayout(row)
            line.setContentsMargins(4, 0, 4, 0)
            line.setSpacing(5)
            delete = self._button(row, "clipDelete", "×", "删除这条记录",
                                  lambda _=False, record=item: self._delete(record))
            delete.setFixedWidth(32)
            line.addWidget(delete)
            preview = content if len(content) <= 15 else content[:14] + "…"
            copy = self._button(row, "clipCopy", f"{kind}  {preview}", "放入剪贴板",
                                lambda _=False, key=item.key: self.window._copy_clip(key))
            line.addWidget(copy, 1)
            lock = self._button(row, "clipLock", "已锁" if item.locked else "锁定", "切换锁定状态",
                                lambda _=False, key=item.key: self.window.plugin.clipboard_action("lock", key))
            lock.setProperty("locked", item.locked)
            lock.setFixedWidth(36)
            line.addWidget(lock)
            layout.addWidget(row)
            self.rows[item.key] = (delete, copy, lock)
        layout.addStretch()
        self.scroll.verticalScrollBar().setValue(scroll)
