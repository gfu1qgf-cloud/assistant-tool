"""Reusable Qt transport controls. All public times are milliseconds."""
from qt_compat import QtCore, QtGui, QtWidgets


def timecode(milliseconds, *, show_hours=False, precise=False):
    seconds, fraction = divmod(max(0, int(milliseconds)), 1000)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    result = f'{hours:d}:{minutes:02d}:{seconds:02d}' if hours or show_hours else f'{minutes:02d}:{seconds:02d}'
    return f'{result}.{fraction:03d}' if precise else result


class SeekBar(QtWidgets.QSlider):
    """A full-width timeline with one committed seek per mouse gesture."""
    seekCommitted = QtCore.pyqtSignal(int)
    scrubCancelled = QtCore.pyqtSignal()
    INSET = 8

    def __init__(self, parent=None, *, dark=False):
        super().__init__(QtCore.Qt.Orientation.Horizontal, parent)
        self.dark = dark
        self.label_for_value = lambda value: timecode(value, precise=True)
        self.setLayoutDirection(QtCore.Qt.LayoutDirection.LeftToRight)
        self.setAccessibleName('播放进度')
        self.setFocusPolicy(QtCore.Qt.FocusPolicy.StrongFocus)
        self.setMinimumSize(48, 22)
        self.setMouseTracking(True)
        self.actionTriggered.connect(self._commit_keyboard_action)

    def _commit_keyboard_action(self, _action):
        if not self.isSliderDown():
            self.seekCommitted.emit(self.sliderPosition())

    def _value_at(self, x):
        width = max(1, self.width()-2*self.INSET)
        return QtWidgets.QStyle.sliderValueFromPosition(
            self.minimum(), self.maximum(), round(x)-self.INSET, width)

    def paintEvent(self, event):
        palette = self.palette()
        accent = QtGui.QColor('#70a5ff') if self.dark else palette.color(QtGui.QPalette.ColorRole.Highlight)
        rail = QtGui.QColor('#404d62') if self.dark else palette.color(QtGui.QPalette.ColorRole.Mid)
        if not self.isEnabled():
            accent.setAlpha(90)
        width = max(1, self.width()-2*self.INSET)
        center = self.height()/2
        span = self.maximum()-self.minimum()
        fraction = (self.sliderPosition()-self.minimum())/span if span else 0
        cursor = self.INSET+width*fraction
        painter = QtGui.QPainter(self)
        try:
            painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
            painter.setPen(QtCore.Qt.PenStyle.NoPen)
            painter.setBrush(rail)
            painter.drawRoundedRect(QtCore.QRectF(self.INSET, center-2, width, 4), 2, 2)
            painter.setBrush(accent)
            if fraction:
                painter.drawRoundedRect(QtCore.QRectF(self.INSET, center-2, width*fraction, 4), 2, 2)
            if self.isEnabled():
                if self.hasFocus() or self.isSliderDown():
                    focus = QtGui.QColor(accent)
                    focus.setAlpha(65)
                    painter.setBrush(focus)
                    painter.drawEllipse(QtCore.QPointF(cursor, center), 8, 8)
                    painter.setBrush(accent)
                painter.drawEllipse(QtCore.QPointF(cursor, center), 5, 5)
        finally:
            painter.end()

    def mousePressEvent(self, event):
        if event.button() != QtCore.Qt.MouseButton.LeftButton or not self.isEnabled():
            event.ignore()
            return
        self.setFocus(QtCore.Qt.FocusReason.MouseFocusReason)
        self.setSliderDown(True)
        self.setSliderPosition(self._value_at(event.position().x()))
        event.accept()

    def mouseMoveEvent(self, event):
        if self.isSliderDown():
            self.setSliderPosition(self._value_at(event.position().x()))
        event.accept()

    def mouseReleaseEvent(self, event):
        if event.button() != QtCore.Qt.MouseButton.LeftButton or not self.isSliderDown():
            event.ignore()
            return
        self.setSliderPosition(self._value_at(event.position().x()))
        self.setSliderDown(False)
        self.seekCommitted.emit(self.value())
        event.accept()

    def cancel_scrub(self):
        if self.isSliderDown():
            self.setSliderDown(False)
            self.scrubCancelled.emit()

    def keyPressEvent(self, event):
        if event.key() == QtCore.Qt.Key.Key_Escape and self.isSliderDown():
            self.cancel_scrub()
            event.accept()
            return
        super().keyPressEvent(event)

    def wheelEvent(self, event):
        event.ignore()

    def event(self, event):
        if event.type() == QtCore.QEvent.Type.ToolTip and self.isEnabled():
            value = self._value_at(event.pos().x())
            QtWidgets.QToolTip.showText(event.globalPos(), self.label_for_value(value), self)
            return True
        if event.type() == QtCore.QEvent.Type.UngrabMouse:
            self.cancel_scrub()
        return super().event(event)


def transport_icon(kind):
    image = QtGui.QPixmap(36, 36)
    image.setDevicePixelRatio(2)
    image.fill(QtCore.Qt.GlobalColor.transparent)
    painter = QtGui.QPainter(image)
    try:
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        color = QtGui.QColor('#edf4ff')
        if kind in {'back', 'forward'}:
            if kind == 'back':
                painter.translate(18, 0)
                painter.scale(-1, 1)
            painter.setPen(QtGui.QPen(color, 1.8, QtCore.Qt.PenStyle.SolidLine,
                                     QtCore.Qt.PenCapStyle.RoundCap, QtCore.Qt.PenJoinStyle.RoundJoin))
            for x in (4, 9):
                painter.drawPolyline(QtGui.QPolygonF([QtCore.QPointF(x, 5), QtCore.QPointF(x+4, 9),
                                                      QtCore.QPointF(x, 13)]))
        elif kind in {'volume', 'muted'}:
            painter.setPen(QtCore.Qt.PenStyle.NoPen)
            painter.setBrush(color)
            painter.drawPolygon(QtGui.QPolygonF([QtCore.QPointF(x, y) for x, y in
                ((2, 7), (5, 7), (9, 4), (9, 14), (5, 11), (2, 11))]))
            painter.setPen(QtGui.QPen(color, 1.4, QtCore.Qt.PenStyle.SolidLine, QtCore.Qt.PenCapStyle.RoundCap))
            if kind == 'muted':
                painter.drawLine(QtCore.QPointF(12, 7), QtCore.QPointF(16, 11))
                painter.drawLine(QtCore.QPointF(12, 11), QtCore.QPointF(16, 7))
            else:
                painter.drawArc(QtCore.QRectF(5, 5.5, 9, 7), -55*16, 110*16)
                painter.drawArc(QtCore.QRectF(4, 3, 13, 12), -55*16, 110*16)
        else:
            painter.setPen(QtCore.Qt.PenStyle.NoPen)
            painter.setBrush(color)
            if kind == 'play':
                painter.drawPolygon(QtGui.QPolygonF([QtCore.QPointF(6, 3), QtCore.QPointF(15, 9),
                                                     QtCore.QPointF(6, 15)]))
            else:
                for x in (5, 10):
                    painter.drawRoundedRect(QtCore.QRectF(x, 3, 3, 12), .75, .75)
    finally:
        painter.end()
    return QtGui.QIcon(image)


class PlaybackControls(QtWidgets.QFrame):
    """Connect request signals to any backend and feed its position/state back."""
    playRequested = QtCore.pyqtSignal()
    pauseRequested = QtCore.pyqtSignal()
    seekRequested = QtCore.pyqtSignal(int)
    volumeChanged = QtCore.pyqtSignal(int)
    mutedChanged = QtCore.pyqtSignal(bool)

    def __init__(self, parent=None, *, jump_ms=5000):
        super().__init__(parent)
        self.jump_ms = max(1, int(jump_ms))
        self._position = 0
        self._playing = False
        self.setObjectName('mediaPlaybackControls')
        self.setStyleSheet("""
            QFrame#mediaPlaybackControls { background:#161e2b; border:1px solid #334257; border-radius:7px; }
            QLabel#mediaCurrentTime { color:#f0f5ff; font-weight:600; }
            QLabel#mediaDuration { color:#b5c3d9; }
            QToolButton#mediaJumpBack, QToolButton#mediaJumpForward, QToolButton#mediaPlayPause, QToolButton#mediaMute {
                background:transparent; color:#edf4ff; border:1px solid transparent;
                border-radius:5px; padding:3px 6px;
            }
            QToolButton#mediaPlayPause { background:#2a5cb7; padding:4px 8px; }
            QToolButton#mediaPlayPause:hover, QToolButton#mediaJumpBack:hover,
            QToolButton#mediaJumpForward:hover, QToolButton#mediaMute:hover {
                background:#304969;
            }
            QToolButton#mediaPlayPause:focus, QToolButton#mediaJumpBack:focus,
            QToolButton#mediaJumpForward:focus, QToolButton#mediaMute:focus {
                border-color:#99bdff;
            }
            QToolButton#mediaPlayPause:disabled, QToolButton#mediaJumpBack:disabled, QToolButton#mediaJumpForward:disabled {
                background:#253042; color:#9ba7ba;
            }
        """)
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(9, 3, 9, 6)
        layout.setSpacing(1)
        self.seek_bar = SeekBar(self, dark=True)
        self.seek_bar.valueChanged.connect(self._update_clock)
        self.seek_bar.seekCommitted.connect(self._seek)
        self.seek_bar.scrubCancelled.connect(lambda: self.seek_bar.setValue(self._position))
        layout.addWidget(self.seek_bar)

        row = QtWidgets.QHBoxLayout()
        row.setSpacing(4)
        self.back_button = self._button('mediaJumpBack', 'back')
        self.play_button = self._button('mediaPlayPause', 'play')
        self.forward_button = self._button('mediaJumpForward', 'forward')
        self._play_icon, self._pause_icon = self.play_button.icon(), transport_icon('pause')
        seconds = f'{self.jump_ms/1000:g}'
        for button, label in ((self.back_button, '快退'), (self.forward_button, '快进')):
            button.setToolButtonStyle(QtCore.Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
            button.setText(f'{seconds} 秒')
            button.setAccessibleName(f'{label} {seconds} 秒')
            button.setToolTip(button.accessibleName())
        self.back_button.clicked.connect(lambda: self._jump(-self.jump_ms))
        self.play_button.clicked.connect(self._toggle)
        self.forward_button.clicked.connect(lambda: self._jump(self.jump_ms))
        for button in (self.back_button, self.play_button, self.forward_button):
            row.addWidget(button)
        row.addStretch(1)
        self.mute_button = self._button('mediaMute', 'volume')
        self.mute_button.setCheckable(True)
        self._volume_icon, self._muted_icon = self.mute_button.icon(), transport_icon('muted')
        self.mute_button.toggled.connect(self._mute_toggled)
        self.volume_slider = SeekBar(self, dark=True)
        self.volume_slider.setAccessibleName('播放器音量')
        self.volume_slider.setRange(0, 100)
        self.volume_slider.setFixedWidth(76)
        self.volume_slider.setSingleStep(5)
        self.volume_slider.label_for_value = lambda value: f'{value}%'
        self.volume_slider.valueChanged.connect(self._volume_changed)
        self.set_volume(100)
        row.addWidget(self.mute_button)
        row.addWidget(self.volume_slider)
        row.addSpacing(6)
        self.position_label = QtWidgets.QLabel(objectName='mediaCurrentTime')
        self.duration_label = QtWidgets.QLabel(objectName='mediaDuration')
        row.addWidget(self.position_label)
        row.addWidget(self.duration_label)
        layout.addLayout(row)
        for key, callback in (('Space', self._toggle), ('Left', lambda: self._navigate(-1)),
                              ('Right', lambda: self._navigate(1)), ('M', self.mute_button.click)):
            shortcut = QtGui.QShortcut(QtGui.QKeySequence(key), self)
            shortcut.setContext(QtCore.Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.setAutoRepeat(False)
            shortcut.activated.connect(callback)
        self.reset()

    def _button(self, name, icon):
        button = QtWidgets.QToolButton(objectName=name)
        button.setIcon(transport_icon(icon))
        button.setIconSize(QtCore.QSize(18, 18))
        button.setFocusPolicy(QtCore.Qt.FocusPolicy.StrongFocus)
        return button

    def set_media(self, duration_ms, position_ms=0):
        self.seek_bar.cancel_scrub()
        self.seek_bar.setRange(0, min(2_147_483_647, max(0, int(duration_ms))))
        available = self.seek_bar.maximum() > 0
        for widget in (self.seek_bar, self.back_button, self.play_button, self.forward_button,
                       self.mute_button, self.volume_slider):
            widget.setEnabled(available)
        self.set_position(position_ms)
        self._update_clock(self._position)

    def reset(self):
        self.set_media(0)
        self.set_playing(False)

    def set_position(self, position_ms):
        self._position = min(self.seek_bar.maximum(), max(0, int(position_ms)))
        if not self.seek_bar.isSliderDown():
            self.seek_bar.setValue(self._position)

    def set_playing(self, playing):
        self._playing = bool(playing)
        self.play_button.setIcon(self._pause_icon if self._playing else self._play_icon)
        label = '暂停' if self._playing else '播放'
        self.play_button.setAccessibleName(label)
        self.play_button.setToolTip(label+'（空格）')

    @property
    def volume_percent(self):
        return self.volume_slider.value()

    @property
    def muted(self):
        return self.mute_button.isChecked()

    def set_volume(self, percent):
        """Reflect a volume setting (0–100) without emitting a user request."""
        with QtCore.QSignalBlocker(self.volume_slider):
            self.volume_slider.setValue(int(percent))
        self._update_audio()

    def set_muted(self, muted):
        with QtCore.QSignalBlocker(self.mute_button):
            self.mute_button.setChecked(bool(muted))
        self._update_audio()

    def _update_audio(self):
        self.mute_button.setIcon(self._muted_icon if self.muted or not self.volume_percent else self._volume_icon)
        label = '取消静音' if self.muted else '静音'
        self.mute_button.setAccessibleName(label)
        self.mute_button.setToolTip(f'{label}（M） · 播放器音量 {self.volume_percent}%')

    def _volume_changed(self, value):
        self._update_audio()
        self.volumeChanged.emit(value)

    def _mute_toggled(self, muted):
        self._update_audio()
        self.mutedChanged.emit(muted)

    def _navigate(self, direction):
        if self.volume_slider.hasFocus():
            self.volume_slider.setValue(self.volume_percent+5*direction)
        else:
            self._jump(direction*self.jump_ms)

    def _toggle(self):
        if self.play_button.isEnabled():
            (self.pauseRequested if self._playing else self.playRequested).emit()

    def _seek(self, value):
        if self.seek_bar.isEnabled():
            self.set_position(value)
            self.seekRequested.emit(self._position)

    def _jump(self, delta):
        self._seek(self._position+delta)

    def _update_clock(self, value):
        duration = self.seek_bar.maximum()
        hours = duration >= 3_600_000
        self.position_label.setText(timecode(value, show_hours=hours))
        self.duration_label.setText('/ '+timecode(duration, show_hours=hours))
