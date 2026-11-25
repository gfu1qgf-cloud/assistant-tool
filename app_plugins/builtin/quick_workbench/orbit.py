"""Global-coordinate geometry for the floating drag rail."""
from dataclasses import dataclass

from qt_compat import QtCore, QtGui


RADIUS = 26
PADDING = 10


@dataclass
class Orbit:
    ball: QtCore.QRectF
    actions: dict
    choices: dict
    bounds: QtCore.QRect
    direction: int


def _lane(center, heights, area, height):
    if not heights:
        return []
    stride = min(48, (area.height() - height - 2 * PADDING) / max(1, heights - 1))
    span = max(0, stride) * (heights - 1)
    lo = area.top() + PADDING + height / 2
    hi = area.bottom() - PADDING - height / 2 - span
    top = max(lo, min(center - span / 2, hi))
    return [top + i * max(0, stride) for i in range(heights)]


def layout_orbit(anchor, area, operations):
    x, y = anchor.x(), anchor.y()
    direction = 1 if area.right() - x >= x - area.left() else -1
    free = max(area.right() - x, x - area.left()) - RADIUS - 2 * PADDING
    scale = min(1.0, max(0.12, free / 293))
    ball = QtCore.QRectF(x - RADIUS, y - RADIUS, 2 * RADIUS, 2 * RADIUS)
    bounds = QtCore.QRectF(ball)
    action_width, choice_width = round(142 * scale), round(114 * scale)
    action_x = RADIUS + round(17 * scale)
    choice_x = action_x + action_width + round(20 * scale)

    def chip(offset, center, width, height):
        left = x + offset if direction > 0 else x - offset - width
        return QtCore.QRectF(left, center - height / 2, width, height)

    actions, choices = {}, {}
    for (key, options), yy in zip(operations, _lane(y, len(operations), area, 40)):
        rect = chip(action_x, yy, action_width, 40)
        actions[key] = rect
        bounds = bounds.united(rect)
        branch = []
        for cy in _lane(yy, len(options), area, 36):
            child = chip(choice_x, cy, choice_width, 36)
            branch.append(child)
            bounds = bounds.united(child)
        choices[key] = branch
    return Orbit(ball, actions, choices, bounds.adjusted(-PADDING, -PADDING, PADDING, PADDING).toAlignedRect(), direction)


def connector(parent, child, direction):
    start = QtCore.QPointF(parent.right() if direction > 0 else parent.left(), parent.center().y())
    end = QtCore.QPointF(child.left() if direction > 0 else child.right(), child.center().y())
    mid = (start.x() + end.x()) / 2
    path = QtGui.QPainterPath(start)
    path.cubicTo(QtCore.QPointF(mid, start.y()), QtCore.QPointF(mid, end.y()), end)
    return path
