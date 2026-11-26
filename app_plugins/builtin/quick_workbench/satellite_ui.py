"""Painted clipboard satellites and their non-interactive previews."""
from dataclasses import dataclass
import math
from pathlib import Path

from qt_compat import QtCore, QtGui, QtWidgets
from .clipboard import DEFAULT_PREVIEW


RADIUS = 14
TONES = {
    "text": ("#193F45", "#67E5D1", "#D9FFF7"),
    "files": ("#2C2B51", "#B29CF9", "#F0E7FF"),
    "image": ("#473325", "#F3AD6D", "#FFF0DC"),
}


# Coordinates are in a rotated, screen-facing frame. Alternate short
# and long terminals; their circuit traces are routed separately.
_TERMINALS = (
    (96, -65), (106, 0), (93, 61), (145, -38), (152, 28), (139, 87),
    (128, -108), (195, -69), (198, -5), (193, 63), (176, -111), (241, -34),
    (237, 37), (186, 109), (100, 119), (85, -142), (230, -115), (275, -76),
    (286, 2), (273, 77), (231, 106), (198, 151), (142, 143), (281, 126),
)


@dataclass(frozen=True)
class SatelliteRoute:
    stem: tuple
    twig: tuple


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


def _circuit_route(center, point, radius, phase):
    dx, dy = point.x() - center.x(), point.y() - center.y()
    horizontal = abs(math.cos(phase)) >= abs(math.sin(phase))
    # If a boundary fallback puts a node almost sideways, use its nearest
    # cardinal side so the trace doesn't turn back across the main sphere.
    if abs(dx if horizontal else dy) < radius + RADIUS + 15:
        horizontal = abs(dx) >= abs(dy)
    forward = -1 if (dx if horizontal else dy) < 0 else 1
    u, v = (abs(dx), dy) if horizontal else (abs(dy), dx)

    def screen(a, b):
        return center + (QtCore.QPointF(a * forward, b) if horizontal else QtCore.QPointF(b, a * forward))

    side = 0 if abs(v) < radius * .71 else (1 if v > 0 else -1)
    rim_v = side * radius * .57
    rim_u = math.sqrt(radius**2 - rim_v**2)
    end = u - RADIUS + .75
    if end < rim_u + 4:
        # Rare diagonal near the sphere: use the exact rim intersection and
        # an octilinear trace to the nearest point on the terminal's circle.
        diagonal = (1 if v >= 0 else -1)
        rim_u, rim_v = radius / math.sqrt(2), diagonal * radius / math.sqrt(2)
        end = max(rim_u, end)
    run = max(0, end - rim_u)
    stem_bend = min(14, run * .45) if side else 0
    hub_v = rim_v + side * stem_bend
    hub_u = rim_u + stem_bend + min(12 if side else 18, max(0, run - stem_bend) * .6)
    stem = (screen(rim_u, rim_v), screen(rim_u + stem_bend, hub_v), screen(hub_u, hub_v))

    vertical = abs(v - hub_v)
    sign = 1 if v >= hub_v else -1
    free = max(0, end - hub_u)
    if vertical <= free:
        lead = min(25, (free - vertical) * .38)
        twig = (screen(hub_u, hub_v), screen(hub_u + lead, hub_v),
                screen(hub_u + lead + vertical, v), screen(end, v))
    else:
        first, last = min(23, free * .55), min(11, free * .23)
        twig = (screen(hub_u, hub_v), screen(hub_u + first, hub_v + sign * first),
                screen(hub_u + first, v - sign * last), screen(hub_u + first + last, v), screen(end, v))
    return SatelliteRoute(stem, twig)


def _available_slots(anchor, area, diameter, required):
    center = QtCore.QPointF(anchor)
    bounds = QtCore.QRectF(area.adjusted(RADIUS + 6, RADIUS + 6, -(RADIUS + 6), -(RADIUS + 6)))
    phase = _heading(anchor, area)
    cs, sn = math.cos(phase), math.sin(phase)
    extra = (diameter - 72) / 2
    slots = []

    def mapped(x, y):
        return center + QtCore.QPointF((x + extra) * cs - y * sn, (x + extra) * sn + y * cs)

    def add(point):
        if not bounds.contains(point) or _distance(point, center) < (diameter / 2 + RADIUS + 9)**2:
            return
        if any(_distance(point, preceding[0]) < 34**2 for preceding in slots):
            return
        slots.append((point, _circuit_route(center, point, diameter / 2, phase)))

    for x, y in _TERMINALS:
        add(mapped(x, y))
        if len(slots) >= required:
            return slots
    if len(slots) < required:
        # Corners and small screens reject some of the motif. Supplement it
        # with unequal spur lengths without shifting the surviving terminals.
        for i in range(200):
            angle = phase + i * 2.399963229728653
            reach = diameter / 2 + 51 + 27 * (i % 8) + 5 * (i % 3)
            add(center + QtCore.QPointF(reach * math.cos(angle), reach * math.sin(angle)))
            if len(slots) >= required:
                break
    return slots


def satellite_layout(anchor, area, diameter, items, previous=None):
    if not items:
        return {}, {}, {}
    old = previous or {}
    required = max(len(items), max((old.get(item.key, -1) for item in items), default=-1) + 1)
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
    """Union overlapping copper runs so shared trunks are painted just once."""
    runs = {}
    for route in routes:
        for points in (route.stem, route.twig):
            for start, end in zip(points, points[1:]):
                dx, dy = end.x() - start.x(), end.y() - start.y()
                if abs(dx) + abs(dy) < 1e-5:
                    continue
                if abs(dx) < 1e-5:
                    axis, offset, span = "v", start.x(), (start.y(), end.y())
                else:
                    axis = 0 if abs(dy) < 1e-5 else 1 if dx * dy > 0 else -1
                    offset, span = start.y() - axis * start.x(), (start.x(), end.x())
                runs.setdefault((axis, round(offset, 5)), []).append(tuple(sorted(span)))
    lines = []
    for (axis, offset), spans in runs.items():
        merged = []
        for first, last in sorted(spans):
            if merged and first <= merged[-1][1] + 1e-5:
                merged[-1] = (merged[-1][0], max(merged[-1][1], last))
            else:
                merged.append((first, last))
        lines.extend(QtCore.QLineF(offset, first, offset, last) if axis == "v" else
                     QtCore.QLineF(first, first * axis + offset, last, last * axis + offset)
                     for first, last in merged)
    return lines


def paint_connections(painter, lines, selected):
    painter.save()
    pen = QtGui.QPen()
    pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
    groups = [(lines, (("#2436B5FF", 3.0), ("#9A65CEFF", 1.05)))]
    if selected is not None:
        groups.append((circuit_lines((selected,)), (("#4C43C9FF", 4.3), ("#EB98EBFF", 1.4))))
    for segments, layers in groups:
        for color, width in layers:
            pen.setWidthF(width)
            pen.setColor(QtGui.QColor(color))
            painter.setPen(pen)
            painter.drawLines(segments)
    painter.restore()


def paint_ports(painter, routes, hot):
    ports = {}
    for key, route in routes.items():
        point = route.stem[0]
        identity = (point.x(), point.y())
        ports[identity] = (point, key == hot or ports.get(identity, (None, False))[1])
    painter.save()
    painter.setPen(QtCore.Qt.PenStyle.NoPen)
    for point, active in ports.values():
        radius = 6.0 if active else 4.6
        glow = QtGui.QRadialGradient(point, radius)
        glow.setColorAt(0, QtGui.QColor("#B57ADCFF" if active else "#A34BC9FF"))
        glow.setColorAt(1, QtGui.QColor("#004BC9FF"))
        painter.setBrush(glow)
        painter.drawEllipse(point, radius, radius)
        painter.setBrush(QtGui.QColor("#EEFBFF" if active else "#C3F1FF"))
        painter.drawEllipse(point, 2 if active else 1.65, 2 if active else 1.65)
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
