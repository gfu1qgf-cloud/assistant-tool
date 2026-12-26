"""Cached draw operations for interactive geometry changes in the design view."""
from dataclasses import dataclass
from math import isqrt

from qt_compat import QtCore, QtGui

SOURCE_OVER = QtGui.QPainter.CompositionMode.CompositionMode_SourceOver
MODES = {
    'normal': SOURCE_OVER,
    'add': QtGui.QPainter.CompositionMode.CompositionMode_Plus,
    'screen': QtGui.QPainter.CompositionMode.CompositionMode_Screen,
}
MAX_FRAME_BYTES = 64 * 1024**2
MAX_BITMAP_EDGE = 1200


@dataclass
class Draw:
    identifier: str
    image: QtGui.QImage
    box: QtCore.QRectF
    source: QtCore.QRectF
    opacity: float
    mode: str
    rotation: float
    pivot: tuple[float, float]

    def paint(self, painter):
        painter.save()
        try:
            painter.setCompositionMode(MODES[self.mode])
            painter.setOpacity(self.opacity)
            if self.rotation:
                from .layer_transform import turn_painter
                turn_painter(painter, self.rotation, *self.pivot)
            painter.drawImage(self.box, self.image, self.source)
        finally:
            painter.restore()


class DragFrame:
    def __init__(self, width, height):
        self.size = QtCore.QSize(width, height)
        self.draws = []
        self.colors = []
        self.size_in_bytes = 0
        self.available = True

    def reset(self, darkness, layers=1):
        self.draws.clear()
        self.colors = [QtGui.QColor(0, 0, 0, round(darkness * 2.55))]
        # Reserve for 64-bit source images as well as ordinary 32-bit posters.
        self.bitmap_edge = min(MAX_BITMAP_EDGE, isqrt(MAX_FRAME_BYTES // (8 * max(1, layers))))
        self.size_in_bytes = 0
        self.available = True

    def add(self, layer, image, box, source=None, *, opacity, rotation=0., pivot=(0., 0.)):
        if image.isNull() or not self.available:
            return
        rect = QtCore.QRectF(image.rect()) if source is None else QtCore.QRectF(source)
        if max(image.width(), image.height()) > self.bitmap_edge:
            scaled = image.scaled(self.bitmap_edge, self.bitmap_edge, QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                                  QtCore.Qt.TransformationMode.SmoothTransformation)
            sx, sy = scaled.width() / image.width(), scaled.height() / image.height()
            rect = QtCore.QRectF(rect.x()*sx, rect.y()*sy, rect.width()*sx, rect.height()*sy)
            image = scaled
        self.size_in_bytes += image.sizeInBytes()
        if self.size_in_bytes > MAX_FRAME_BYTES:
            self.draws.clear()
            self.available = False
            return
        self.draws.append(Draw(layer['id'], image, QtCore.QRectF(box), rect, opacity,
                               layer.get('blend_mode', 'normal'), rotation, pivot))

    def has_layer(self, identifier):
        return self.available and any(draw.identifier == identifier for draw in self.draws)

    def _paint_draws(self, painter, canvas, draws):
        painter.save()
        try:
            painter.translate(canvas.topLeft())
            painter.scale(canvas.width()/self.size.width(), canvas.height()/self.size.height())
            for draw in draws:
                draw.paint(painter)
        finally:
            painter.restore()

    def layers_for_drag(self, canvas, identifier, paint_background):
        """Rasterize the stationary stack once at the widget's current size."""
        index = next(i for i, draw in enumerate(self.draws) if draw.identifier == identifier)
        selected, upper = self.draws[index], self.draws[index+1:]
        size = canvas.size().toSize()
        if max(size.width(), size.height()) > 1920:
            size.scale(1920, 1920, QtCore.Qt.AspectRatioMode.KeepAspectRatio)
        local = QtCore.QRectF(QtCore.QPointF(), QtCore.QSizeF(size))
        base = QtGui.QImage(size, QtGui.QImage.Format.Format_ARGB32_Premultiplied)
        base.fill(QtCore.Qt.GlobalColor.black)
        painter = QtGui.QPainter(base)
        try:
            paint_background(painter, local)
            for color in self.colors:
                painter.fillRect(local, color)
            self._paint_draws(painter, local, self.draws[:index])
        finally:
            painter.end()
        above = None
        if upper and all(draw.mode == 'normal' for draw in upper):
            above = QtGui.QImage(size, QtGui.QImage.Format.Format_ARGB32_Premultiplied)
            above.fill(QtCore.Qt.GlobalColor.transparent)
            painter = QtGui.QPainter(above)
            try:
                painter.setRenderHint(QtGui.QPainter.RenderHint.SmoothPixmapTransform)
                self._paint_draws(painter, local, upper)
            finally:
                painter.end()
            upper = []
        return base, selected, above, upper

    def paint_drag(self, painter, canvas, planes, original_box, current_box):
        base, selected, above, upper = planes
        painter.save()
        try:
            painter.setClipRect(canvas, QtCore.Qt.ClipOperation.IntersectClip)
            painter.drawImage(canvas, base)
            painter.save()
            try:
                painter.translate(current_box.center())
                painter.scale(current_box.width()/original_box.width(), current_box.height()/original_box.height())
                painter.translate(-original_box.center())
                self._paint_draws(painter, canvas, (selected,))
            finally:
                painter.restore()
            if above is not None:
                painter.drawImage(canvas, above)
            if upper:
                self._paint_draws(painter, canvas, upper)
        finally:
            painter.restore()
