"""Painted clipboard satellites and their non-interactive previews."""
from dataclasses import dataclass
import math
from pathlib import Path

from qt_compat import QtCore, QtGui, QtWidgets
from .clipboard import DEFAULT_PREVIEW


RADIUS = 14
MAX_VISIBLE_TRACES = 12
TONES = {
    "text": ("#243244", "#7DD3FC", "#E0F2FE"),
    "files": ("#2B2844", "#C4B5FD", "#EDE9FE"),
    "image": ("#3B2D24", "#FDBA74", "#FFEDD5"),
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
        bend = min(5.5, incoming.length() / 3, outgoing.length() / 3)
        if bend > 0:
            path.lineTo(incoming.pointAt(bend / incoming.length()))
            path.quadTo(corner, outgoing.pointAt(bend / outgoing.length()))
    path.lineTo(points[-1])
    return path


def paint_connections(painter, idle_path, selected):
    painter.save()
    pen = QtGui.QPen()
    pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
    groups = [(idle_path, (("#3094A3B8", 1.0),))]
    if selected is not None:
        groups.append((selected, (("#2E38BDF8", 4.0), ("#D87DD3FC", 1.4))))
    for path, layers in groups:
        for color, width in layers:
            pen.setWidthF(width)
            pen.setColor(QtGui.QColor(color))
            painter.setPen(pen)
            painter.drawPath(path)
    painter.restore()


def paint_ports(painter, routes, hot):
    painter.save()
    painter.setPen(QtCore.Qt.PenStyle.NoPen)
    for key, route in routes.items():
        point, active = route.points[0], key == hot
        if active:
            radius = 5.0
            glow = QtGui.QRadialGradient(point, radius)
            glow.setColorAt(0, QtGui.QColor("#997DD3FC"))
            glow.setColorAt(1, QtGui.QColor("#0038BDF8"))
            painter.setBrush(glow)
            painter.drawEllipse(point, radius, radius)
        painter.setBrush(QtGui.QColor("#F0F9FF" if active else "#5294A3B8"))
        painter.drawEllipse(point, 1.9 if active else 1.1, 1.9 if active else 1.1)
    painter.restore()


def paint_satellite(painter, item, rect, hot=False, flash=False, *, newest=False):
    fill, edge, ink = TONES[item.kind]
    if item.locked:
        edge = "#FCD34D"
    center = rect.center()
    painter.save()
    # Soft radial drop shadow instead of a flat hard ring.
    shadow_center = QtCore.QPointF(center.x(), center.y() + 1.8)
    shadow_r = rect.width() / 2 + 5.0
    shadow = QtGui.QRadialGradient(shadow_center, shadow_r)
    shadow.setColorAt(0.45, QtGui.QColor(0, 0, 0, 88 if hot else 62))
    shadow.setColorAt(1.0, QtGui.QColor(0, 0, 0, 0))
    painter.setPen(QtCore.Qt.PenStyle.NoPen)
    painter.setBrush(shadow)
    painter.drawEllipse(shadow_center, shadow_r, shadow_r)

    if hot or flash:
        halo_r = rect.width() / 2 + 5.5
        halo = QtGui.QRadialGradient(center, halo_r)
        accent = QtGui.QColor(edge)
        accent.setAlpha(72 if flash else 48)
        halo.setColorAt(0.55, accent)
        accent.setAlpha(0)
        halo.setColorAt(1.0, accent)
        painter.setBrush(halo)
        painter.drawEllipse(center, halo_r, halo_r)

    # Frosted dark glass body.
    gradient = QtGui.QLinearGradient(rect.topLeft(), rect.bottomRight())
    gradient.setColorAt(0, QtGui.QColor(fill))
    gradient.setColorAt(1, QtGui.QColor("#141821"))
    painter.setBrush(gradient)
    border = QtGui.QColor(edge)
    if not (item.locked or hot or flash):
        border.setAlpha(155)
    painter.setPen(QtGui.QPen(border, 1.6 if item.locked or hot or flash else 1.15))
    painter.drawEllipse(rect)

    # Subtle top glass sheen.
    sheen_rect = rect.adjusted(2.5, 1.5, -2.5, -rect.height() * 0.45)
    sheen = QtGui.QLinearGradient(sheen_rect.topLeft(), sheen_rect.bottomLeft())
    sheen.setColorAt(0, QtGui.QColor(255, 255, 255, 42 if hot else 26))
    sheen.setColorAt(1, QtGui.QColor(255, 255, 255, 0))
    painter.setPen(QtCore.Qt.PenStyle.NoPen)
    painter.setBrush(sheen)
    painter.drawEllipse(sheen_rect)

    painter.translate(center)
    painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
    painter.setPen(QtGui.QPen(QtGui.QColor(ink), 1.35, QtCore.Qt.PenStyle.SolidLine, QtCore.Qt.PenCapStyle.RoundCap))
    if item.kind == "text":
        for y, width in ((-3.8, 9.5), (0, 12), (3.8, 7.5)):
            painter.drawLine(QtCore.QPointF(-5.5, y), QtCore.QPointF(-5.5 + width, y))
    elif item.kind == "files":
        painter.drawRoundedRect(QtCore.QRectF(-5.5, -5.5, 11, 11), 2, 2)
        painter.drawLine(QtCore.QPointF(-5.5, -1.8), QtCore.QPointF(5.5, -1.8))
    else:
        painter.drawRoundedRect(QtCore.QRectF(-6.5, -5, 13, 10), 2, 2)
        painter.drawPolyline(QtGui.QPolygonF([QtCore.QPointF(-4.5, 2.8), QtCore.QPointF(-1, -1),
                                             QtCore.QPointF(2, 1.8), QtCore.QPointF(4.5, -0.2)]))
    if newest and not item.locked:
        painter.setPen(QtGui.QPen(QtGui.QColor("#141821"), 1.2))
        painter.setBrush(QtGui.QColor("#38BDF8"))
        painter.drawEllipse(QtCore.QPointF(9.5, -9.5), 3.3, 3.3)
    if item.locked:
        painter.setBrush(QtGui.QColor("#171C26"))
        painter.setPen(QtGui.QPen(QtGui.QColor("#FCD34D"), 1.1))
        painter.drawEllipse(QtCore.QPointF(9.5, -9.5), 5.4, 5.4)
        painter.drawArc(QtCore.QRectF(7.7, -13.1, 3.6, 4.4), 0, 180 * 16)
        painter.drawRoundedRect(QtCore.QRectF(6.8, -10.3, 5.4, 3.8), 1, 1)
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
        self.setStyleSheet(
            "#clipboardSatellitePreview {"
            "background: rgba(20, 24, 33, 242);"
            "border: 1px solid rgba(255, 255, 255, 38);"
            "border-radius: 10px;"
            "}"
            "QLabel { background: transparent; }"
            "#previewTitle { color: #F8FAFC; font-size: 13px; font-weight: 600; }"
            "#previewBody { color: #CBD5E1; font-size: 12px; }"
            "#previewHint { color: #64748B; font-size: 11px; padding-top: 4px;"
            " border-top: 1px solid rgba(255, 255, 255, 18); }"
        )
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 9)
        layout.setSpacing(6)
        self.title = self._label(layout, "previewTitle", bold=True)
        self.bitmap = self._label(layout, "previewBody")
        self.body = self._label(layout, "previewBody")
        self.hint = self._label(layout, "previewHint")
        self.hint.setText("单击复制 · 按住拖出 · 右键管理")
        self.setFixedWidth(248)

    def _label(self, layout, name, bold=False):
        label = QtWidgets.QLabel(self)
        label.setObjectName(name)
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
