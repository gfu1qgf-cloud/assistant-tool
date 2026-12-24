"""Keep wheel gestures for navigation, never for accidental numeric edits."""
from qt_compat import QtWidgets
from model.ComboBoxWheelGuard import ComboBoxWheelGuard

_PREFIX = 'app_plugins.builtin.batch_text_video'
_SCOPE = '_batch_text_video_numeric_wheel_scope'


def _protected(widget):
    while widget is not None:
        module = type(widget).__module__
        if (widget.property(_SCOPE) or module == _PREFIX or
                module.startswith((_PREFIX + '.', _PREFIX + '_dev_reload_'))):
            return True
        widget = widget.parentWidget()
    return False


class NumericWheelGuard(ComboBoxWheelGuard):
    """Fallback for stand-alone editor windows opened without the main app."""

    protected_types = (QtWidgets.QAbstractSpinBox,)

    def protects(self, control):
        return _protected(control)


def protect_numeric_wheels(scope=None):
    app = QtWidgets.QApplication.instance()
    if app is None: return None
    global_guard = getattr(app, 'combo_box_wheel_guard', None)
    if type(global_guard) is ComboBoxWheelGuard:
        return global_guard
    if scope is not None: scope.setProperty(_SCOPE, True)
    guard = getattr(app, '_batch_text_video_numeric_wheel_guard', None)
    if guard is None:
        guard = NumericWheelGuard(app)
        app._batch_text_video_numeric_wheel_guard = guard
        app.installEventFilter(guard)
    return guard
