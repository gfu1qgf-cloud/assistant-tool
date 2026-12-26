"""Editable two-stop paint for shaped text and its outline."""
from qt_compat import QtCore, QtGui

MODES = (('纯色', 'none'), ('从左到右', 'horizontal'), ('从上到下', 'vertical'),
         ('从左上到右下', 'diagonal'))
FIELDS = ('color_gradient', 'color_gradient_end', 'outline_gradient', 'outline_gradient_end')


def normalize(layer):
    for prefix, base in (('color', 'color'), ('outline', 'outline_color')):
        mode = layer.setdefault(prefix + '_gradient', 'none')
        if not isinstance(mode, str) or mode not in {value for _, value in MODES}:
            raise ValueError('文字或描边的渐变方向无效。')
        end = layer.setdefault(prefix + '_gradient_end', layer[base])
        if not isinstance(end, str) or not QtGui.QColor(end).isValid():
            raise ValueError('文字或描边的渐变终点颜色无效。')


def brush(bounds, mode, first, last):
    start = bounds.topLeft()
    dx = max(1., bounds.width()) if mode != 'vertical' else 0.
    dy = max(1., bounds.height()) if mode != 'horizontal' else 0.
    gradient = QtGui.QLinearGradient(start, start + QtCore.QPointF(dx, dy))
    gradient.setColorAt(0., first)
    gradient.setColorAt(1., last)
    return QtGui.QBrush(gradient)
