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


_STAGGER = (-2, 8, -6, 1, 9, -4, 4, -3, 7, -7, 0, 6)
_PITCH = 36
_MARGIN = RADIUS + 6


@dataclass(frozen=True)
class SatelliteRoute:
    points: tuple


def _available_slots(anchor, area, diameter, desired_count=None):
    """Order both ports and terminals strictly from top to bottom without crossing."""
    x, y = anchor.x(), anchor.y()
    left, right = x - area.left(), area.right() - x
    direction = 1 if right >= left else -1
    free = max(left, right) - _MARGIN
    radius = diameter / 2
    lo, hi = area.top() + _MARGIN, area.bottom() - _MARGIN
    if hi < lo or free < radius + RADIUS + 20:
        return []
    max_count = min(MAX_VISIBLE_TRACES, (hi - lo) // _PITCH + 1)
    count = max_count if desired_count is None else min(max_count, max(0, desired_count))
    if count <= 0:
        return []
    span = (count - 1) * _PITCH
    first = max(lo, min(y - span / 2, hi - span))
    depth = max(_PITCH, abs(first - y), abs(first + span - y))
    gate = radius + 7
    elbow = min(radius + 57, free - RADIUS - 8)
    slots = []
    for index in range(count):
        yy = first + index * _PITCH
        offset = yy - y
        # Expand wider near the center with small offsets to avoid a rigid rail.
        reach = min(free, max(elbow + RADIUS + 8,
                    radius + 126 - 53 * (abs(offset) / depth)**1.55 + _STAGGER[index]))
        port_y = radius * .88 * (2 * index / (count - 1) - 1) if count > 1 else 0.
        port_x = math.sqrt(radius * radius - port_y * port_y)
        route = SatelliteRoute((QtCore.QPointF(x + direction * port_x, y + port_y),
                                QtCore.QPointF(x + direction * gate, y + port_y),
                                QtCore.QPointF(x + direction * elbow, yy),
                                QtCore.QPointF(x + direction * (reach - RADIUS + .35), yy)))
        slots.append((QtCore.QPointF(x + direction * reach, yy), route))
    return slots


def satellite_layout(anchor, area, diameter, items, previous=None):
    """Assign items in fixed order (newest at top slot 0, descending by recency)."""
    if not items:
        return {}, {}, {}
    slots = _available_slots(anchor, area, diameter, len(items))
    rects, routes, assigned = {}, {}, {}
    for index, (item, (point, route)) in enumerate(zip(items, slots)):
        assigned[item.key] = index
        rects[item.key] = QtCore.QRectF(point.x() - RADIUS, point.y() - RADIUS, RADIUS * 2, RADIUS * 2)
        routes[item.key] = route
    return rects, routes, assigned


def satellite_rects(anchor, area, diameter, items):
    return satellite_layout(anchor, area, diameter, items)[0]


def circuit_lines(routes):
    return [QtCore.QLineF(first, second) for route in routes for first, second in zip(route.points, route.points[1:])]


def rounded_route(route):
    points = route.points
    path = QtGui.QPainterPath(points[0])
    for before, corner, after in zip(points, points[1:], points[2:]):
        incoming, outgoing = QtCore.QLineF(corner, before), QtCore.QLineF(corner, after)
        bend = min(4.5, incoming.length() / 3, outgoing.length() / 3)
        if bend > 0:
            path.lineTo(incoming.pointAt(bend / incoming.length()))
            path.quadTo(corner, outgoing.pointAt(bend / outgoing.length()))
    path.lineTo(points[-1])
    return path


def paint_connections(painter, idle_path, selected, *, routes=None, hot_key=None, phase=0.0):
    painter.save()
    painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
    pen = QtGui.QPen()
    pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(QtCore.Qt.PenJoinStyle.RoundJoin)

    # 1. Idle fiber-optic PCB traces (soft outer cyan halo + crisp circuit core)
    for color, width in (("#1C38BDF8", 3.4), ("#686AD6F0", 1.15)):
        pen.setWidthF(width)
        pen.setColor(QtGui.QColor(color))
        painter.setPen(pen)
        painter.drawPath(idle_path)

    # 2. Micro PCB Via rings at intermediate 45-degree elbows
    if routes:
        for key, route in routes.items():
            is_hot = key == hot_key
            pts = route.points[1:-1] if len(route.points) > 2 else ()
            for pt in pts:
                if is_hot:
                    painter.setPen(QtCore.Qt.PenStyle.NoPen)
                    painter.setBrush(QtGui.QColor("#5569F7D7"))
                    painter.drawEllipse(pt, 4.0, 4.0)
                painter.setBrush(QtGui.QColor("#091629"))
                painter.setPen(QtGui.QPen(QtGui.QColor("#A8FFF4" if is_hot else "#6E65C7E8"), 1.15 if is_hot else 0.9))
                painter.drawEllipse(pt, 2.0 if is_hot else 1.45, 2.0 if is_hot else 1.45)

    # 3. Active / hovered 3-layer laser fiber beam + live traveling photon pulse
    if selected is not None:
        painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        for color, width in (("#3638BDF8", 6.8), ("#C85CF2DE", 2.4), ("#F5ECFFFF", 1.0)):
            pen.setWidthF(width)
            pen.setColor(QtGui.QColor(color))
            painter.setPen(pen)
            painter.drawPath(selected)
        if selected.length() > 12:
            t = (phase * 1.15) % 1.0
            head = selected.pointAtPercent(t)
            flare = QtGui.QRadialGradient(head, 6.5)
            flare.setColorAt(0.0, QtGui.QColor("#FFFFFFFF"))
            flare.setColorAt(0.45, QtGui.QColor("#CC69F7D7"))
            flare.setColorAt(1.0, QtGui.QColor("#0038BDF8"))
            painter.setPen(QtCore.Qt.PenStyle.NoPen)
            painter.setBrush(flare)
            painter.drawEllipse(head, 6.5, 6.5)
            painter.setBrush(QtGui.QColor("#FFFFFF"))
            painter.drawEllipse(head, 1.7, 1.7)
    painter.restore()


def paint_ports(painter, routes, hot, *, phase=0.0):
    painter.save()
    for key, route in routes.items():
        point, active = route.points[0], key == hot
        if active:
            pulse = 5.4 + 1.2 * math.sin(phase * math.tau * 2.0)
            glow = QtGui.QRadialGradient(point, pulse)
            glow.setColorAt(0, QtGui.QColor("#D87CFFF0"))
            glow.setColorAt(0.55, QtGui.QColor("#6638BDF8"))
            glow.setColorAt(1, QtGui.QColor("#004BC9FF"))
            painter.setPen(QtCore.Qt.PenStyle.NoPen)
            painter.setBrush(glow)
            painter.drawEllipse(point, pulse, pulse)
            painter.setBrush(QtGui.QColor("#091629"))
            painter.setPen(QtGui.QPen(QtGui.QColor("#D8FFF9"), 1.3))
            painter.drawEllipse(point, 2.5, 2.5)
            painter.setPen(QtCore.Qt.PenStyle.NoPen)
            painter.setBrush(QtGui.QColor("#FFFFFF"))
            painter.drawEllipse(point, 1.1, 1.1)
        else:
            painter.setBrush(QtGui.QColor("#0A172B"))
            painter.setPen(QtGui.QPen(QtGui.QColor("#7878D4EE"), 1.0))
            painter.drawEllipse(point, 1.8, 1.8)
    painter.restore()


def paint_satellite(painter, item, rect, hot=False, flash=False, *, phase=0.0):
    fill, edge, ink = TONES[item.kind]
    if item.locked:
        edge = "#FFDA83"
    painter.save()
    painter.setPen(QtCore.Qt.PenStyle.NoPen)
    bloom_r = rect.width() * 0.78
    bloom = QtGui.QRadialGradient(rect.center(), bloom_r)
    glow_color = QtGui.QColor(edge)
    glow_color.setAlpha(115 if (hot or flash) else 48)
    bloom.setColorAt(0.0, glow_color)
    bloom.setColorAt(1.0, QtGui.QColor(0, 0, 0, 0))
    painter.setBrush(bloom)
    painter.drawEllipse(rect.adjusted(-6, -6, 6, 6))

    # Outer HUD radar targeting arcs
    hud_ring = rect.adjusted(-2.6, -2.6, 2.6, 2.6)
    spin = int((phase * 140) % 360) if hot else 0
    arc_color = QtGui.QColor(edge)
    arc_color.setAlpha(225 if (hot or flash) else 105)
    painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
    painter.setPen(QtGui.QPen(arc_color, 1.35 if hot else 0.9, QtCore.Qt.PenStyle.SolidLine, QtCore.Qt.PenCapStyle.RoundCap))
    painter.drawArc(hud_ring, (25 + spin) * 16, 65 * 16)
    painter.drawArc(hud_ring, (205 + spin) * 16, 65 * 16)

    gradient = QtGui.QLinearGradient(rect.topLeft(), rect.bottomRight())
    gradient.setColorAt(0, QtGui.QColor(fill))
    gradient.setColorAt(1, QtGui.QColor("#091324"))
    painter.setBrush(gradient)
    painter.setPen(QtGui.QPen(QtGui.QColor(edge), 1.9 if item.locked or hot else 1.25))
    painter.drawEllipse(rect)

    # Subtle top glass specular crescent
    gloss = QtCore.QRectF(rect.left() + 4, rect.top() + 2.5, rect.width() - 8, rect.height() * 0.36)
    painter.setPen(QtCore.Qt.PenStyle.NoPen)
    painter.setBrush(QtGui.QColor(255, 255, 255, 36 if hot else 22))
    painter.drawEllipse(gloss)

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
