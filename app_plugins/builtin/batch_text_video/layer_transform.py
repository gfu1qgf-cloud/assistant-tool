"""Whole-control rotation for the Qt and FFmpeg compositors."""
import math


def angle(layer):
    return layer.get('layer_rotation', 0)


def angle_bounds(width, height, degrees, ax=.5, ay=.5):
    radians = math.radians(degrees)
    cos, sin = abs(math.cos(radians)), abs(math.sin(radians))
    width, height = 2*max(ax, 1-ax)*width, 2*max(ay, 1-ay)*height
    return width*cos+height*sin, width*sin+height*cos


def turn_painter(painter, degrees, x, y):
    if degrees:
        painter.setRenderHint(painter.RenderHint.SmoothPixmapTransform)
        painter.translate(x, y)
        painter.rotate(degrees)
        painter.translate(-x, -y)


def rotate_preview(image, layer):
    degrees = angle(layer)
    if not degrees:
        return image
    from qt_compat import QtCore, QtGui
    rotated = QtGui.QImage(image.size(), QtGui.QImage.Format.Format_ARGB32_Premultiplied)
    rotated.fill(QtCore.Qt.GlobalColor.transparent)
    painter = QtGui.QPainter(rotated)
    try:
        turn_painter(painter, degrees, image.width()*layer['x']/100, image.height()*layer['y']/100)
        painter.drawImage(0, 0, image)
    finally:
        painter.end()
    return rotated


def native_rotate(degrees):
    radians = f'{math.radians(degrees):.15f}'
    return ('format=gbrap,premultiply=inplace=1,'
            f'rotate={radians}:ow=ceil(rotw({radians})):oh=ceil(roth({radians})):c=black@0,'
            'unpremultiply=inplace=1,format=rgba,setsar=1')


def rotated_overlay(filters, source, plane, output, layer, width, height, *, enable=''):
    """Overlay a canvas-sized plane rotated about its own control centre."""
    degrees = angle(layer)
    x = y = '0'
    if degrees:
        radians = math.radians(degrees)
        cos, sin = math.cos(radians), math.sin(radians)
        dx, dy = width*(layer['x']/100-.5), height*(layer['y']/100-.5)
        x = f'{width/2+dx*(1-cos)+dy*sin:.9f}-overlay_w/2'
        y = f'{height/2+dy*(1-cos)-dx*sin:.9f}-overlay_h/2'
        rotated = output+'_rotated'
        filters.append(f'[{plane}]{native_rotate(degrees)}[{rotated}]')
        plane = rotated
    filters.append(f"[{source}][{plane}]overlay=x='{x}':y='{y}':format=auto:eof_action=pass{enable}[{output}]")
