"""Multi-line help and status labels for resizable panels."""

from html import escape

from qt_compat import QtCore, QtWidgets


class WrappedHint(QtWidgets.QLabel):
    """Keep enough vertical room for the wrapped text at its actual width.

    Qt's layout can use the one-line minimum of a word-wrapped QLabel,
    especially when the label sits in nested layouts inside a scroll area.
    Only these explanatory labels opt in; tables and one-line labels stay
    under the control of their own layouts.
    """

    def __init__(self, *args, tooltip_on_overflow=False, **kwargs):
        # Keep the QLabel(text, parent) and QLabel(parent) constructors.
        super().__init__(*args, **kwargs)
        self._layout_floor = 0
        self._tooltip_on_overflow = tooltip_on_overflow
        self._measuring = False
        self.setWordWrap(True)
        self.setAlignment(QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignTop)

    def _fit_height(self):
        if self._measuring or not self.isVisible() or self.width() <= 0:
            return
        self._measuring = True
        try:
            # QLabel.heightForWidth is clamped by minimumHeight. Release the
            # old minimum while measuring so a shorter hint can shrink again.
            width = self.width()
            super().setMinimumHeight(0)
            needed = max(0, self.heightForWidth(width)) if self.text() else 0
            limit = self.maximumHeight()
            super().setMinimumHeight(max(self._layout_floor, min(needed, limit)))
            if self._tooltip_on_overflow:
                tooltip = "<p>" + escape(self.text()).replace("\n", "<br>") + "</p>" if needed > limit else ""
                if tooltip != self.toolTip():
                    self.setToolTip(tooltip)
        finally:
            self._measuring = False

    def setText(self, text):
        if text == self.text():
            return
        super().setText(text)
        self._fit_height()

    def setMinimumHeight(self, height):
        self._layout_floor = height
        super().setMinimumHeight(height)
        self._fit_height()

    def clear(self):
        super().clear()
        self._fit_height()

    def showEvent(self, event):
        super().showEvent(event)
        self._fit_height()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if event.oldSize().width() != event.size().width():
            self._fit_height()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QtCore.QEvent.Type.FontChange, QtCore.QEvent.Type.StyleChange):
            self._fit_height()
