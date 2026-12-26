"""Three ways to draw the same adjustable frequency bands."""
import math

from qt_compat import QtCore, QtGui

from .audio_visualizer_soft_bars import spectrum_strip

RIBBON = 'spectrum_ribbon'
GRID = 'spectrum_grid'
RINGS = 'spectrum_rings'
STYLES = (('流光频谱曲线', RIBBON), ('阶梯点阵频谱', GRID), ('双环频谱', RINGS))
COLORS = {RIBBON: '#7fe5ff', GRID: '#b8bcff', RINGS: '#f7a9dc'}
CONTROLS = (
    ('visualizer_spectrum_hue', '渐变色相偏移', -120, 120, 58, ' °', '0 使用单色。调整末端相对主色的色相。'),
    ('visualizer_spectrum_line', '亮线粗细', 1, 8, 3, '', '曲线顶端高光的厚度。'),
    ('visualizer_spectrum_rows', '纵向格数', 5, 18, 11, '', '点阵从底部到顶部的格数。'),
)
FIELDS = frozenset(field for field, *_ in CONTROLS)


def normalize(layer):
    for field, title, low, high, default, _, _tip in CONTROLS:
        value = layer.setdefault(field, default)
        if type(value) not in (int, float) or not low <= value <= high or int(value) != value:
            raise ValueError(f'{title}须为 {low}–{high} 之间的整数。')
        layer[field] = int(value)


def accent(color, shift):
    h, s, v, a = color.getHsvF()
    return QtGui.QColor.fromHsvF((h + shift/360)%1, s, v, a) if h >= 0 and shift else color


def poster(painter, canvas, layer, color):
    w, h = canvas.width(), canvas.height()
    count = layer['visualizer_bar_count']
    style = layer['visualizer_style']
    gradient = QtGui.QLinearGradient(0, 0, w, 0)
    gradient.setColorAt(0., color)
    gradient.setColorAt(1., accent(color, layer['visualizer_spectrum_hue']))
    brush = QtGui.QBrush(gradient)
    values = [(.09 + .72 * math.exp(-((i/count-.28)/.16)**2)
               + .23 * math.exp(-((i/count-.63)/.14)**2)) *
              (.68 + .32 * math.sin(i*.71)**2) for i in range(count)]
    if style == RIBBON:
        ridge = QtGui.QPainterPath()
        for i, value in enumerate(values):
            x, y = (i+.5)*w/count, h*(.80-value*.71)
            (ridge.moveTo if i == 0 else ridge.lineTo)(x, y)
        under = QtGui.QPainterPath(ridge)
        under.lineTo((count-.5)*w/count, .80*h)
        under.lineTo(w/(2*count), .80*h)
        under.closeSubpath()
        painter.setOpacity(.28)
        painter.fillPath(under, brush)
        painter.setOpacity(1.)
        painter.setPen(QtGui.QPen(brush, layer['visualizer_spectrum_line']))
        painter.drawPath(ridge)
    elif style == GRID:
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(brush)
        rows = layer['visualizer_spectrum_rows']
        gap = 1-layer['visualizer_bar_gap']/100
        step = h*.85/rows
        for i, value in enumerate(values):
            for j in range(1+int(rows*value)):
                x, y = (i+.5)*w/count, h*.92-j*step
                painter.drawRect(QtCore.QRectF(x-w/count*gap/2, y-step*gap/2, w/count*gap, step*gap))
    else:
        painter.setPen(QtGui.QPen(brush, max(1., w/count*.48)))
        for i, value in enumerate(values):
            for side in (-1, 1):
                theta = side*(i+.5)*math.pi/count
                dx, dy = math.sin(theta)*w, -math.cos(theta)*h
                for near, far in ((.28, .284+value*.17), (.23, .227-value*.13)):
                    painter.drawLine(QtCore.QPointF(w/2+near*dx, h/2+near*dy),
                                     QtCore.QPointF(w/2+far*dx, h/2+far*dy))


def ring_maps(directory, size, count, rows, gap):
    import numpy as np
    from model.AppDataStorage import data_file
    paths = [directory / f'dual-ring-{size}-{count}-{rows}-{gap}-{axis}.pgm' for axis in ('x', 'y')]
    if not all(path.is_file() for path in paths):
        axis = np.arange(size, dtype=np.float32) + .5 - size/2
        x, y = axis[None,:], axis[:,None]
        radius = np.hypot(x, y) / size
        theta = np.abs(np.arctan2(x, -y)) / np.pi
        sector = np.minimum(theta*count, count-.0001)
        ring = np.where(radius >= .28, (radius-.28)/.19, (.23-radius)/.15)
        inside = (ring >= 0) & (ring <= 1) & (np.abs(sector%1-.5) < .5*(1-gap/100))
        maps = (np.where(inside, sector, 65535), np.where(inside, (1-ring)*(rows-1), 65535))
        header = f'P5\n{size} {size}\n65535\n'.encode('ascii')
        for path, values in zip(paths, maps):
            data_file(path).write_bytes(header + values.astype('>u2').tobytes())
    return paths


def append(args, filters, audio, plane, index, label, layer, size, duration, fps, directory):
    from .layer_transform import angle, native_rotate
    width, height = size
    style = layer['visualizer_style']
    count = layer['visualizer_bar_count']
    gap = layer['visualizer_bar_gap']
    rows = layer['visualizer_spectrum_rows'] if style == GRID else 88
    source, shaped = label+'_values', label+'_shaped'
    spectrum_strip(filters, audio, source, layer, count, rows, duration, fps,
                   baseline='black@0' if style == RIBBON else 'white')
    consumed = 0
    if style == RINGS:
        edge = min(width, height, 360)
        maps = ring_maps(directory, edge, count, rows, gap)
        args += ['-i', str(maps[0]), '-i', str(maps[1])]
        filters.append(f'[{source}][{index}:v][{index+1}:v]remap=fill=black@0,format=gbrap[{shaped}]')
        consumed = 2
    elif style == GRID:
        cell = 8
        spacing = max(1, round(cell*gap/100))
        filters.append(f'[{source}]scale=iw*{cell}:ih*{cell}:flags=neighbor,format=rgba,'
                       f'drawgrid=w={cell}:h={cell}:c=black@0:t={spacing}:replace=1,format=gbrap[{shaped}]')
    else:
        # Integrate each band's alpha vertically once, then interpolate that
        # one-row height map. Interpolating the filled strip gives stair-steps
        # and breaks the bright crest between sharply different bands.
        filters.append(f'[{source}]format=rgba,alphaextract,format=gray,'
                       "geq=lum='(lumsum(X,H-1)-if(gt(X,0),lumsum(X-1,H-1),0))/H',"
                       f'crop=iw:1:0:0:exact=1,scale={min(512, max(width, 48))}:1:flags=bilinear,'
                       f'gblur=sigma=1.3:sigmaV=0:steps=2,scale=iw:{rows+8}:flags=neighbor,format=gbrap[{shaped}]')

    color = QtGui.QColor(layer['visualizer_color'])
    end = accent(color, layer['visualizer_spectrum_hue'])
    rgb = zip('rgb', (color.red(), color.green(), color.blue()), (end.red(), end.green(), end.blue()))
    shade = ':'.join(f"{channel}='{a}+({b-a})*X/max(1,W-1)'" for channel,a,b in rgb)
    opacity = color.alphaF()*layer['opacity']/100
    alpha = 'alpha(X,Y)'
    if style == RIBBON:
        line = layer['visualizer_spectrum_line']
        alpha = ("st(0,r(X,Y));st(1,Y-(H-5-ld(0)*(H-10)/255));"
                 f"clip(ld(0)/4,0,1)*max(255*max(0,1-abs(ld(1))/{line}),"
                 "if(gte(ld(1),0)*lt(Y,H-4),80*exp(-ld(1)/22),0))")
    tint = label+'_tinted'
    filters.append(f"[{shaped}]geq={shade}:a='clip({alpha},0,255)'[{tint}]")
    glow = layer['visualizer_bar_glow']/100
    if glow:
        core, halo, haze, merged = (label+suffix for suffix in ('_core', '_halo', '_haze', '_merged'))
        sigma = .7 + layer['visualizer_bar_glow_width']*.048
        filters += [f'[{tint}]split=2[{core}][{halo}]',
                    f"[{halo}]gblur=sigma={sigma:.6f}:steps=2:planes=8,lutrgb=a='val*{glow:.6f}'[{haze}]",
                    f'[{haze}][{core}]overlay=format=auto,format=gbrap[{merged}]']
        tint = merged
    tail = f"lutrgb=a='val*{opacity:.8f}',scale={width}:{height}:flags=bilinear,format=rgba"
    if angle(layer):
        tail += ',' + native_rotate(angle(layer))
    filters.append(f'[{tint}]{tail}[{plane}]')
    return consumed
