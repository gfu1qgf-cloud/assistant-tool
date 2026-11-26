"""Painted clipboard satellites and their non-interactive previews."""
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


def satellite_rects(anchor, area, diameter, items):
    """Fill visible positions first; extra rings are used at screen edges."""
    if not items:
        return {}
    bounds = QtCore.QRectF(area.adjusted(RADIUS + 6, RADIUS + 6, -(RADIUS + 6), -(RADIUS + 6)))
    direction = area.center() - anchor
    angle = math.atan2(direction.y(), direction.x()) if direction.manhattanLength() > 25 else -math.pi / 2
    centers = []
    for ring in range(7):
        radius = diameter / 2 + 28 + ring * 38
        count = max(6, math.floor(math.tau * radius / 38))
        offset = math.tau / count * .5 * (ring % 2)
        order = sorted(range(count), key=lambda i: (min(i, count - i), i))
        for i in order:
            phase = angle + offset + math.tau * i / count
            point = QtCore.QPointF(anchor.x() + radius * math.cos(phase), anchor.y() + radius * math.sin(phase))
            if bounds.contains(point) and all((point.x() - past.x())**2 + (point.y() - past.y())**2 >= 34**2 for past in centers):
                centers.append(point)
                if len(centers) == len(items):
                    break
        if len(centers) >= len(items):
            break
    return {item.key: QtCore.QRectF(point.x() - RADIUS, point.y() - RADIUS, RADIUS * 2, RADIUS * 2)
            for item, point in zip(items, centers)}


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
