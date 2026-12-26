"""Build one continuous vector side for each shaped subtitle glyph path."""
from collections import OrderedDict
import math
from threading import Lock

from qt_compat import QtCore, QtGui

_CACHE_BYTES_LIMIT = 8 * 1024 * 1024
_ENTRY_BYTES_LIMIT = _CACHE_BYTES_LIMIT // 4
_CACHE_ENTRY_LIMIT = 256
_SIDES = OrderedDict()
_SIDES_BYTES = 0
_SIDES_LOCK = Lock()


def visible(style):
    return style['text_depth_enabled'] and style['text_depth_size'] > 0 and style['text_depth_opacity'] > 0


def _edge_width(layer):
    if not layer['outline_opacity']:
        return 0.
    width = layer['outline_width']
    if layer.get('outline_position') != 'outside' and not layer.get('outline_blur'):
        return width / 2
    return width


def margin(layer, style):
    return _edge_width(layer) + style['text_depth_size'] + 2 if visible(style) else 0


def _sweep(face, border, dx, dy):
    body = face
    if border > 0:
        stroker = QtGui.QPainterPathStroker()
        stroker.setWidth(2 * border)
        stroker.setJoinStyle(QtCore.Qt.PenJoinStyle.RoundJoin)
        body = face.united(stroker.createStroke(face))
    delta = QtCore.QPointF(dx, dy)
    walls = QtGui.QPainterPath()
    walls.setFillRule(QtCore.Qt.FillRule.WindingFill)
    # Every contour edge sweeps a quad. Give all quads the same winding so
    # overlapping walls remain solid while holes inside the glyph can remain open.
    for polygon in body.toSubpathPolygons():
        points = list(polygon)
        for start, end in zip(points, points[1:] + points[:1]):
            cross = (end.x() - start.x()) * dy - (end.y() - start.y()) * dx
            if abs(cross) < 1e-8:
                continue
            if cross < 0:
                start, end = end, start
            walls.moveTo(start)
            walls.lineTo(end)
            walls.lineTo(end + delta)
            walls.lineTo(start + delta)
            walls.closeSubpath()
    # Remove the front ink so semi-transparent text does not show its own side.
    # The outline can overlap the join without leaving a gap in antialiasing.
    return body.translated(delta).united(walls).subtracted(face)


def _cached_sweep(face, border, dx, dy):
    global _SIDES_BYTES
    if face.elementCount() * 32 > _ENTRY_BYTES_LIMIT:
        return _sweep(face, border, dx, dy)
    data = QtCore.QByteArray()
    stream = QtCore.QDataStream(data, QtCore.QIODevice.OpenModeFlag.WriteOnly)
    stream << face
    key = (bytes(data), border, dx, dy)
    with _SIDES_LOCK:
        hit = _SIDES.get(key)
        if hit is not None:
            _SIDES.move_to_end(key)
            return QtGui.QPainterPath(hit[0])

    side = _sweep(face, border, dx, dy)
    cost = len(key[0]) + side.elementCount() * 32 + 512
    if cost <= _ENTRY_BYTES_LIMIT:
        with _SIDES_LOCK:
            if key not in _SIDES:
                _SIDES[key] = (QtGui.QPainterPath(side), cost)
                _SIDES_BYTES += cost
                while _SIDES_BYTES > _CACHE_BYTES_LIMIT or len(_SIDES) > _CACHE_ENTRY_LIMIT:
                    _, (_, removed_cost) = _SIDES.popitem(last=False)
                    _SIDES_BYTES -= removed_cost
    return side


def add_depth(add, path, x, y, start, stop, opacity, layer, style, scale, options):
    if not visible(style) or path.isEmpty():
        return
    distance = style['text_depth_size'] * scale
    angle = math.radians(style['text_depth_angle'])
    dx, dy = round(distance * math.cos(angle), 6), round(distance * math.sin(angle), 6)
    border = _edge_width(layer) * scale
    side = _cached_sweep(path, border, dx, dy)
    if side.isEmpty():
        return
    from .caption_styles import colors
    bounds = path.boundingRect()
    add(side, x, y, start, stop, colors(style['text_depth_color'])[0], opacity * style['text_depth_opacity']/100,
        z=-2, glyph_effect=True, outline_path=True, origin_x=bounds.width()/2, origin_y=bounds.height()/2, **options)
