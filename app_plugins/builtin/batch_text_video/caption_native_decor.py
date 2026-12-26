"""Editable vector decorations shared by native subtitle preview and ASS export."""
import math
import random

from qt_compat import QtCore, QtGui


KINDS = ('glints', 'snow', 'beads', 'ribbon', 'frame', 'orbit', 'rays')


def _polygon(vertices):
    path = QtGui.QPainterPath()
    path.addPolygon(QtGui.QPolygonF([QtCore.QPointF(x, y) for x, y in vertices]))
    path.closeSubpath()
    return path


def _star(size, tips=4):
    return _polygon([
        (size+math.sin(math.pi*i/tips)*size*(1 if i % 2 == 0 else .28),
         size-math.cos(math.pi*i/tips)*size*(1 if i % 2 == 0 else .28))
        for i in range(tips*2)
    ])


def _bead(size):
    path = QtGui.QPainterPath()
    path.addEllipse(QtCore.QRectF(0, 0, size*2, size*2))
    return path


def append(add, viewport, start, end, style, scale, seed):
    if not style['ornament_enabled'] or end <= start:
        return
    kind = style['ornament_kind']
    color = style['ornament_color']
    opacity = style['ornament_opacity']/100
    size = max(1., style['ornament_size']*scale)
    count = int(style['ornament_density'])
    left, top, width, height = viewport.x(), viewport.y(), viewport.width(), viewport.height()
    rng = random.Random(seed)

    if kind in {'ribbon', 'frame'}:
        depth = min(height*.12, size*2.2)
        reach = min(width*.19, size*5)
        for y in (top+depth, top+height-depth*2):
            for x, sign in ((left+size, 1), (left+width-size, -1)):
                path = _polygon([(0, 0), (reach*sign, depth/2), (0, depth), (depth*.35*sign, depth/2)])
                add(path, x, y, start, end, color, opacity*.75, z=-6, motion='fade', motion_ms=280)
        if kind == 'ribbon':
            return

    if kind == 'rays':
        for i in range(count):
            angle = math.pi*(i+1)/(count+1)
            length = min(width, height)*(.22 + .1*rng.random())
            vx, vy = math.cos(angle)*length, math.sin(angle)*length
            path = _polygon([(0, 0), (vx-size*.28, vy), (vx+size*.28, vy)])
            add(path, left+width*.5, top+size, start, end, color, opacity*.22, z=-7,
                blur=1.5*scale, motion='fade', motion_ms=420)
        return

    for i in range(count):
        t = (i+.5)/count
        if kind == 'orbit':
            angle = t*math.tau
            x = left+width*(.5 + .46*math.cos(angle))
            y = top+height*(.5 + .42*math.sin(angle))
        elif kind == 'beads':
            x = left+width*(.08+.84*t)
            y = top+size*2+math.sin(math.pi*t)*size*2
        else:
            x = left+width*(.06+.88*t)
            edge = .12 if i % 2 else .92
            y = top+height*(edge-.12*rng.random())
        radius = size*(.24+.52*rng.random())
        path = (_bead(radius) if kind == 'beads' else _star(radius, 6 if kind == 'snow' else 4))
        add(path, x-radius, y-radius, start, end, color, opacity*(.55+.35*rng.random()), z=-6,
            motion='fade', motion_ms=260+110*(i%4))
