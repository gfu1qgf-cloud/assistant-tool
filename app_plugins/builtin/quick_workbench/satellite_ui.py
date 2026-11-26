"""Painted clipboard satellites and their non-interactive previews."""
from dataclasses import dataclass
import math
from pathlib import Path

from qt_compat import QtCore, QtGui, QtWidgets
from .clipboard import DEFAULT_PREVIEW


RADIUS = 14
MAX_VISIBLE_TRACES = 12
TONES = {
    "text": ("#193F45", "#67E5D1", "#D9FFF7"),
    "files": ("#2C2B51", "#B29CF9", "#F0E7FF"),
    "image": ("#473325", "#F3AD6D", "#FFF0DC"),
}


# Uneven angles and reaches; preferred positions are allocated in this order.
_TERMINALS = (
    (0, 59), (-36, 102), (39, 73), (-77, 83), (81, 118), (-116, 120),
    (120, 81), (-155, 70), (154, 107), (180, 97),
)


@dataclass(frozen=True)
class SatelliteRoute:
    points: tuple


def _distance(a, b):
    return (a.x() - b.x())**2 + (a.y() - b.y())**2


def _heading(anchor, area):
    left, right = anchor.x() - area.left(), area.right() - anchor.x()
    top, bottom = anchor.y() - area.top(), area.bottom() - anchor.y()
    # Near a corner lean diagonally into the display; in open space avoid a
    # horizontal axis for the same intentionally asymmetrical silhouette.
    dx = 1 if right >= left else -1
    if min(left, right) < 152:
        dy = (-0.58 if top >= bottom else 0.58) if min(top, bottom) < 155 else -0.16
        return math.atan2(dy, dx)
    if min(top, bottom) < 154:
        return math.atan2(-1 if top >= bottom else 1, dx * .53)
    return math.atan2(-.23, dx)


def _wire(center, point, radius, shoulder):
    dx, dy = point.x() - center.x(), point.y() - center.y()
    span = math.hypot(dx, dy)
    if not shoulder:
        start = center + QtCore.QPointF(dx * radius / span, dy * radius / span)
        end = point - QtCore.QPointF(dx * (RADIUS - .35) / span, dy * (RADIUS - .35) / span)
        return SatelliteRoute((start, end))
    if abs(dx) >= abs(dy):
        axis = QtCore.QPointF(math.copysign(1, dx), 0)
    else:
        axis = QtCore.QPointF(0, math.copysign(1, dy))
    end = point - axis * (RADIUS - .35)
    knee = end - axis * min(shoulder, (span - radius - RADIUS) * .6)
    base = knee - center
    length = math.hypot(base.x(), base.y())
    if length <= radius + 3:
        return None
    return SatelliteRoute((center + base * (radius / length), knee, end))


def _point_segment_distance(point, a, b):
    x, y = b.x() - a.x(), b.y() - a.y()
    radius_sq = x*x + y*y
    if not radius_sq:
        return _distance(point, a)
    projection = max(0., min(1., ((point.x() - a.x()) * x + (point.y() - a.y()) * y) / radius_sq))
    return (a.x() + x * projection - point.x())**2 + (a.y() + y * projection - point.y())**2


def _touches(first, second, gap=2.6):
    a, b = first
    c, d = second
    if (max(a.x(), b.x()) + gap < min(c.x(), d.x()) or max(c.x(), d.x()) + gap < min(a.x(), b.x())
            or max(a.y(), b.y()) + gap < min(c.y(), d.y()) or max(c.y(), d.y()) + gap < min(a.y(), b.y())):
        return False
    crossing, _point = QtCore.QLineF(a, b).intersects(QtCore.QLineF(c, d))
    return crossing == QtCore.QLineF.IntersectionType.BoundedIntersection or min(
        _point_segment_distance(a, c, d), _point_segment_distance(b, c, d),
        _point_segment_distance(c, a, b), _point_segment_distance(d, a, b),
    ) < gap * gap


def _route_clear(point, route, old, port_spacing):
    segments = tuple(zip(route.points, route.points[1:]))
    for old_point, old_route, old_segments in old:
        if _distance(route.points[0], old_route.points[0]) < port_spacing**2:
            return False
        if (any(_point_segment_distance(point, a, b) < (RADIUS + 4)**2 for a, b in old_segments)
                or any(_point_segment_distance(old_point, a, b) < (RADIUS + 4)**2 for a, b in segments)):
            return False
        if any(_touches(segment, prior) for segment in segments for prior in old_segments):
            return False
    return True


def _available_slots(anchor, area, diameter, required):
    center = QtCore.QPointF(anchor)
    bounds = QtCore.QRectF(area.adjusted(RADIUS + 6, RADIUS + 6, -(RADIUS + 6), -(RADIUS + 6)))
    phase = _heading(anchor, area)
    radius = diameter / 2
    slots = []
    used = []

    def add(angle, reach, port_spacing):
        point = center + QtCore.QPointF(reach * math.cos(angle), reach * math.sin(angle))
        if not bounds.contains(point):
            return False
        if any(_distance(point, preceding[0]) < 34**2 for preceding in slots):
            return False
        for shoulder in (22., 12., 0.):
            route = _wire(center, point, radius, shoulder)
            if route is not None and _route_clear(point, route, used, port_spacing):
                slots.append((point, route))
                used.append((point, route, tuple(zip(route.points, route.points[1:]))))
                return True
        return False

    for angle, reach in _TERMINALS:
        add(phase + math.radians(angle), radius + reach, min(12., radius * .33))
        if len(slots) >= required:
            return slots
    # Prefer short, well-separated routes. More ambitious limits gradually
    # permit closer ports, still without intersections or touching any orb.
    for port_spacing, count, base in ((10., 64, 61), (6., 160, 72), (3.25, 460, 58)):
        for i in range(count):
            add(phase + i * 2.399963229728653 + base * .01,
                radius + base + 19 * (i % 9) + 6 * (i % 5), port_spacing)
            if len(slots) >= required:
                return slots
    return slots


def satellite_layout(anchor, area, diameter, items, previous=None):
    if not items:
        return {}, {}, {}
    old = previous or {}
    required = min(MAX_VISIBLE_TRACES, max(len(items), max((old.get(item.key, -1) for item in items), default=-1) + 1))
    slots = _available_slots(anchor, area, diameter, required)
    assigned = {item.key: old[item.key] for item in items if item.key in old and old[item.key] < len(slots)}
    taken = set(assigned.values())
    free = iter(i for i in range(len(slots)) if i not in taken)
    rects, routes = {}, {}
    for item in items:
        if item.key not in assigned:
            index = next(free, None)
            if index is None:
                continue
            assigned[item.key] = index
        point, route = slots[assigned[item.key]]
        rects[item.key] = QtCore.QRectF(point.x() - RADIUS, point.y() - RADIUS, RADIUS * 2, RADIUS * 2)
        routes[item.key] = route
    return rects, routes, assigned


def satellite_rects(anchor, area, diameter, items):
    return satellite_layout(anchor, area, diameter, items)[0]


def circuit_lines(routes):
    return [QtCore.QLineF(first, second) for route in routes for first, second in zip(route.points, route.points[1:])]


def paint_connections(painter, lines, selected):
    painter.save()
    pen = QtGui.QPen()
    pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
    groups = [(lines, (("#4C72BEDD", .95),))]
    if selected is not None:
        groups.append((circuit_lines((selected,)), (("#4443C9FF", 4), ("#EB98EBFF", 1.4))))
    for segments, layers in groups:
        for color, width in layers:
            pen.setWidthF(width)
            pen.setColor(QtGui.QColor(color))
            painter.setPen(pen)
            painter.drawLines(segments)
    painter.restore()


def paint_ports(painter, routes, hot):
    painter.save()
    painter.setPen(QtCore.Qt.PenStyle.NoPen)
    for key, route in routes.items():
        point, active = route.points[0], key == hot
        if active:
            radius = 5.6
            glow = QtGui.QRadialGradient(point, radius)
            glow.setColorAt(0, QtGui.QColor("#B57ADCFF"))
            glow.setColorAt(1, QtGui.QColor("#004BC9FF"))
            painter.setBrush(glow)
            painter.drawEllipse(point, radius, radius)
        painter.setBrush(QtGui.QColor("#EEFBFF" if active else "#988BD4E9"))
        painter.drawEllipse(point, 2 if active else 1.15, 2 if active else 1.15)
    painter.restore()


def paint_satellite(painter, item, rect, hot=False, flash=False):
    fill, edge, ink = TONES[item.kind]
    if item.locked:
        edge = "#FFDA83"
    painter.save()
    painter.setPen(QtCore.Qt.PenStyle.NoPen)
    painter.setBrush(QtGui.QColor("#497AFFE5" if hot or flash else "#234CAFB8"))
    painter.drawEllipse(rect.adjusted(-4, -4, 4, 4))
    gradient = QtGui.QLinearGradient(rect.topLeft(), rect.bottomRight())
    gradient.setColorAt(0, QtGui.QColor(fill))
    gradient.setColorAt(1, QtGui.QColor("#0D182C"))
    painter.setBrush(gradient)
    painter.setPen(QtGui.QPen(QtGui.QColor(edge), 2 if item.locked or hot else 1.35))
    painter.drawEllipse(rect)

    painter.translate(rect.center())
    painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
    painter.setPen(QtGui.QPen(QtGui.QColor(ink), 1.35, QtCore.Qt.PenStyle.SolidLine, QtCore.Qt.PenCapStyle.RoundCap))
    if item.kind == "text":
        for y, width in ((-4, 10), (0, 13), (4, 8)):
            painter.drawLine(QtCore.QPointF(-6, y), QtCore.QPointF(-6 + width, y))
    elif item.kind == "files":
        painter.drawRoundedRect(QtCore.QRectF(-6, -6, 12, 12), 2, 2)
        painter.drawLine(QtCore.QPointF(-6, -2), QtCore.QPointF(6, -2))
    else:
        painter.drawRoundedRect(QtCore.QRectF(-7, -5.5, 14, 11), 2, 2)
        painter.drawPolyline(QtGui.QPolygonF([QtCore.QPointF(-5, 3), QtCore.QPointF(-1, -1),
                                             QtCore.QPointF(2, 2), QtCore.QPointF(5, 0)]))
    if item.locked:
        painter.setBrush(QtGui.QColor("#16202C"))
        painter.setPen(QtGui.QPen(QtGui.QColor("#FFDA83"), 1.1))
        painter.drawEllipse(QtCore.QPointF(9, -9), 6, 6)
        painter.drawArc(QtCore.QRectF(7, -13, 4, 5), 0, 180 * 16)
        painter.drawRoundedRect(QtCore.QRectF(6, -10, 6, 4), 1, 1)
    painter.restore()


def preview_text(item):
    if item.kind == "text":
        text = item.value.replace("\x00", "")
        return "剪贴板文字", text[:360] + ("…" if len(text) > 360 else ""), None
    if item.kind == "files":
        names = []
        for path in item.value[:5]:
            name = Path(path).name or path
            ext = Path(name).suffix.upper().lstrip(".")
            names.append((f"{ext[:12]} · " if ext else "") + (name[:43] + "…" if len(name) > 43 else name))
        if len(item.value) > 5:
            names.append(f"另有 {len(item.value) - 5} 项")
        return f"{len(item.value)} 项文件或目录", "\n".join(names), None
    image = QtGui.QImage.fromData(item.value, "PNG")
    if image.isNull():
        return "剪贴板图片", "预览不可用", None
    thumb = image.scaled(DEFAULT_PREVIEW, DEFAULT_PREVIEW, QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                         QtCore.Qt.TransformationMode.SmoothTransformation)
    return "剪贴板图片", f"{image.width()} × {image.height()} px", QtGui.QPixmap.fromImage(thumb)


class SatellitePreview(QtWidgets.QFrame):
    def __init__(self, parent):
        super().__init__(parent, QtCore.Qt.WindowType.ToolTip | QtCore.Qt.WindowType.FramelessWindowHint
                         | QtCore.Qt.WindowType.WindowTransparentForInput)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setObjectName("clipboardSatellitePreview")
        self.setStyleSheet("#clipboardSatellitePreview {background:#162337;border:1px solid #547488;border-radius:9px;}"
                           "QLabel {color:#F1F7FC;background:transparent;}")
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(12, 9, 12, 9)
        layout.setSpacing(5)
        self.title = self._label(layout, bold=True)
        self.bitmap = self._label(layout)
        self.body = self._label(layout)
        self.hint = self._label(layout)
        self.hint.setText("单击放入剪贴板 · 按住可拖出 · 右键管理")
        self.setFixedWidth(242)

    def _label(self, layout, bold=False):
        label = QtWidgets.QLabel(self)
        label.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        font = label.font()
        font.setFamilies(["Microsoft YaHei UI", "Microsoft YaHei", font.family()])
        font.setBold(bold)
        label.setFont(font)
        layout.addWidget(label)
        return label

    def open_for(self, item, rect, area):
        title, body, bitmap = preview_text(item)
        self.title.setText(title + (" · 已锁定" if item.locked else ""))
        self.body.setText(body)
        self.bitmap.clear()
        self.bitmap.setVisible(bitmap is not None)
        if bitmap is not None:
            self.bitmap.setPixmap(bitmap)
        self.adjustSize()
        x = round(rect.center().x() - self.width() / 2)
        y = round(rect.bottom() + 9)
        if y + self.height() > area.bottom():
            y = round(rect.top() - 9 - self.height())
        self.move(max(area.left(), min(x, area.right() - self.width() + 1)),
                  max(area.top(), min(y, area.bottom() - self.height() + 1)))
        self.show()
