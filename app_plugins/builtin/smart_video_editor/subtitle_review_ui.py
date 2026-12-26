"""Inspector for quick subtitle comparison and review navigation."""
from qt_compat import QtCore, QtGui, QtWidgets
from PYUI.wrapped_hint import WrappedHint


class SubtitleReviewPanel(QtWidgets.QWidget):
    def __init__(self, review):
        super().__init__(review)
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        navigation = QtWidgets.QHBoxLayout()
        self.previous = self._button("上一处", "上一个字幕差异（Shift+F9）", lambda: review.jump_subtitle_difference(-1))
        self.following = self._button("下一处", "下一个字幕差异（F9）", lambda: review.jump_subtitle_difference(1))
        self.listen = self._button("试听本段", "播放本段字幕附近的原声（F10）", review.listen_to_subtitle)
        for button in (self.previous, self.following, self.listen):
            navigation.addWidget(button)
        layout.addLayout(navigation)
        self.pending = QtWidgets.QCheckBox("只跳转未核对", self)
        self.pending.setChecked(True)
        self.pending.toggled.connect(review._update_subtitle_navigation)
        layout.addWidget(self.pending)
        self.count = self._label()
        layout.addWidget(self.count)
        self.summary = self._label()
        layout.addWidget(self.summary)
        self.task_text, self.task_button = self._card(layout, "任务原文", "用任务原文",
                                                      lambda: review._change_subtitle_choice(use_task=True))
        self.model_text, self.model_button = self._card(layout, "模型识别", "用模型识别",
                                                        review._change_subtitle_choice)
        self.result = self._label()
        layout.addWidget(self.result)
        layout.addStretch(1)
        self.clear()

    def _button(self, text, tooltip, action):
        button = QtWidgets.QPushButton(text, self)
        button.setAutoDefault(False)
        button.setToolTip(tooltip)
        button.clicked.connect(action)
        return button

    def _label(self):
        label = WrappedHint(self)
        label.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        label.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        return label

    def _card(self, layout, title, action_text, action):
        box = QtWidgets.QGroupBox(title, self)
        section = QtWidgets.QVBoxLayout(box)
        text = self._label()
        section.addWidget(text)
        button = self._button(action_text, "", action)
        section.addWidget(button)
        layout.addWidget(box)
        return text, button

    def clear(self):
        self.summary.setText("点击时间线上的字幕块，或按 F9 跳到差异。")
        self.task_text.setText("—")
        self.model_text.setText("—")
        self.result.clear()
        self.listen.setEnabled(False)
        self.task_button.setEnabled(False)
        self.model_button.setEnabled(False)

    def set_comparison(self, task_text, model_text, summary):
        self.summary.setText(summary)
        self.task_text.setText(task_text or "未找到对应原文")
        self.model_text.setText(model_text or "未找到识别文字")
        self.listen.setEnabled(True)
