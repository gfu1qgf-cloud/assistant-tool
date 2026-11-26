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


_HUBS = ((61, -36), (75, 9), (57, 43))
# Coordinates are in a rotated, screen-facing frame. Each group shares a
# junction. Alternate short and long terminals instead of building a circle.
_TERMINALS = (
    (96, -65, 0), (106, 0, 1), (93, 61, 2),
    (145, -38, 0), (152, 28, 1), (139, 87, 2),
    (128, -108, 0), (195, -69, 0), (198, -5, 1), (193, 63, 2),
    (176, -111, 0), (241, -34, 1), (237, 37, 1), (186, 109, 2),
    (100, 119, 2), (85, -142, 0), (230, -115, 0), (275, -76, 0),
    (286, 2, 1), (273, 77, 2), (231, 106, 2), (198, 151, 2),
    (142, 143, 2), (281, 126, 2),
)


@dataclass(frozen=True)
class SatelliteRoute:
    stem: tuple
    twig: tuple


def _distance(a, b):
    return (a.x() - b.x())**2 + (a.y() - b.y())**2


def _toward(a, b, distance):
    dx, dy = b.x() - a.x(), b.y() - a.y()
    span = math.hypot(dx, dy)
    return QtCore.QPointF(a.x() + dx * distance / span, a.y() + dy * distance / span) if span else QtCore.QPointF(a)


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


def _available_slots(anchor, area, diameter, required):
    center = QtCore.QPointF(anchor)
    bounds = QtCore.QRectF(area.adjusted(RADIUS + 6, RADIUS + 6, -(RADIUS + 6), -(RADIUS + 6)))
    phase = _heading(anchor, area)
    cs, sn = math.cos(phase), math.sin(phase)
    extra = (diameter - 72) / 2
    slots = []

    def mapped(x, y):
        return center + QtCore.QPointF((x + extra) * cs - y * sn, (x + extra) * sn + y * cs)

    def add(point, hub, knee):
        if not bounds.contains(point) or _distance(point, center) < (diameter / 2 + RADIUS + 9)**2:
            return
        if any(_distance(point, preceding[0]) < 34**2 for preceding in slots):
            return
        if not QtCore.QRectF(area).contains(hub):
            hub = _toward(center, point, max(diameter / 2 + 12, math.sqrt(_distance(point, center)) * .55))
        rim = _toward(center, hub, diameter / 2 + 1)
        neck = _toward(rim, hub, 7)
        if not QtCore.QRectF(area).contains(knee) or _distance(knee, point) < (RADIUS + 2)**2:
            knee = _toward(hub, point, math.sqrt(_distance(hub, point)) * .52)
        link = _toward(point, knee, RADIUS - .6)
        slots.append((point, SatelliteRoute((rim, neck, hub), (hub, knee, link))))

    for x, y, index in _TERMINALS:
        hx, hy = _HUBS[index]
        add(mapped(x, y), mapped(hx, hy), mapped(hx + .44 * (x - hx), hy + .75 * (y - hy)))
        if len(slots) >= required:
            return slots
    if len(slots) < required:
        # Corners and small screens reject some of the motif. Supplement it
        # with unequal spur lengths without shifting the surviving terminals.
        for i in range(200):
            angle = phase + i * 2.399963229728653
            reach = diameter / 2 + 51 + 27 * (i % 8) + 5 * (i % 3)
            vx, vy = math.cos(angle), math.sin(angle)
            node = center + QtCore.QPointF(reach * vx, reach * vy)
            hub = center + QtCore.QPointF((diameter / 2 + 19) * vx, (diameter / 2 + 19) * vy)
            knee = QtCore.QPointF((node.x() + hub.x()) / 2 + 8 * vy, (node.y() + hub.y()) / 2 - 8 * vx)
            add(node, hub, knee)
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


def paint_connections(painter, items, routes, hot):
    painter.save()
    painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
    stems = {}
    for item in items:
        route = routes.get(item.key)
        if route is not None:
            key = tuple((round(p.x(), 4), round(p.y(), 4)) for p in route.stem)
            stems[key] = (route.stem, item.key == hot or stems.get(key, (None, False))[1])
    pen = QtGui.QPen()
    pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(QtCore.Qt.PenJoinStyle.RoundJoin)
    for points, selected in stems.values():
        pen.setWidthF(3.0 if selected else 2.55)
        pen.setColor(QtGui.QColor("#3A63FFE4" if selected else "#1F4F9DC3"))
        painter.setPen(pen)
        painter.drawPolyline(QtGui.QPolygonF(points))
        pen.setWidthF(1.15)
        pen.setColor(QtGui.QColor("#D46AEBDD" if selected else "#99547D9B"))
        painter.setPen(pen)
        painter.drawPolyline(QtGui.QPolygonF(points))
    for item in items:
        route = routes.get(item.key)
        if route is None:
            continue
        color = QtGui.QColor("#FFDA83" if item.locked else TONES[item.kind][1])
        color.setAlpha(230 if item.key == hot else 119 if item.locked else 145)
        pen.setColor(color)
        pen.setWidthF(1.45 if item.key == hot else 1.1)
        painter.setPen(pen)
        painter.drawPolyline(QtGui.QPolygonF(route.twig))
    painter.setPen(QtCore.Qt.PenStyle.NoPen)
    for points, selected in stems.values():
        painter.setBrush(QtGui.QColor("#83FFDD" if selected else "#708DAB"))
        painter.drawEllipse(points[-1], 2.25, 2.25)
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
