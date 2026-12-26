"""Shared presentation for input-owned settings in node inspectors."""
from qt_compat import QtCore, QtWidgets
from PYUI.wrapped_hint import WrappedHint


def lock_wired_parameter(sources, key, *controls):
    if key not in sources:
        return None
    message = "由连线提供：" + "、".join(sources[key])
    detail = message + "；已保留手填值，断线后可编辑。"
    for control in controls:
        control.setEnabled(False)
        control.setToolTip(detail)
    label = WrappedHint(message)
    label.setTextFormat(QtCore.Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    label.setToolTip(detail)
    return label
