from qt_compat import QtCore, QtGui, QtWidgets


class ComboBoxWheelGuard(QtCore.QObject):
    """Application policy: wheel gestures navigate without editing form controls."""

    protected_types = (QtWidgets.QComboBox, QtWidgets.QAbstractSpinBox,
                       QtWidgets.QAbstractSlider, QtWidgets.QTabBar)

    def protects(self, control):
        # A real scrollbar navigates rather than modifying a form value.
        return not isinstance(control, QtWidgets.QScrollBar)

    def eventFilter(self, watched, event):
        if event.type() != QtCore.QEvent.Type.Wheel or not isinstance(watched, QtWidgets.QWidget):
            return False

        control = watched
        while not isinstance(control, self.protected_types):
            # Editors can be child widgets. A dropdown or calendar popup is
            # a separate window, and its own navigation stays untouched.
            if control.isWindow():
                return False
            control = control.parentWidget()
            if control is None:
                return False
        if not self.protects(control):
            return False

        parent = control.parentWidget()
        while parent is not None:
            if isinstance(parent, QtWidgets.QAbstractScrollArea) and parent.isEnabled():
                horizontal, vertical = parent.horizontalScrollBar(), parent.verticalScrollBar()
                if any(bar.maximum() > bar.minimum() for bar in (horizontal, vertical)):
                    viewport = parent.viewport()
                    global_pos = event.globalPosition()
                    local_pos = QtCore.QPointF(viewport.mapFromGlobal(global_pos.toPoint()))
                    pixels, angle = event.pixelDelta(), event.angleDelta()
                    before = (horizontal.value(), vertical.value())
                    forwarded = QtGui.QWheelEvent(
                        local_pos, global_pos, pixels, angle, event.buttons(), event.modifiers(),
                        event.phase(), event.inverted(),
                    )
                    QtWidgets.QApplication.sendEvent(viewport, forwarded)
                    # Some Windows Qt styles ignore pixel-only touchpad events.
                    if (angle.isNull() and not pixels.isNull()
                            and before == (horizontal.value(), vertical.value())):
                        horizontal.setValue(before[0] - pixels.x())
                        vertical.setValue(before[1] - pixels.y())
                    break
            if parent.isWindow():
                break
            parent = parent.parentWidget()

        event.accept()
        return True
