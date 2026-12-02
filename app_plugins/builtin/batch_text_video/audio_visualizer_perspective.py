"""Project a spectrum strip onto a shallow, optionally cropped ellipse."""
import math

from qt_compat import QtCore, QtGui

from .audio_visualizer_soft_bars import spectrum_strip

STYLE = 'spectrum_perspective'
COLOR = '#76dce8'
CROP = 'visualizer_perspective_crop'
BEND = 'visualizer_perspective_bend'
WIDTH = 'visualizer_perspective_width'
SEAM = 'visualizer_perspective_seam'
MODE = 'visualizer_perspective_mode'
PERIOD = 'visualizer_perspective_period'
FIXED, SWEEP = 'fixed', 'sweep'
MODES = (('固定接点', FIXED), ('沿环扫光', SWEEP))
CONTROLS = (
    (CROP, '深度裁切', 0, 100, 100, 0, ' %', '0% 保留整圈；100% 裁去远处半圈。'),
    (BEND, '弧度', 0, 100, 55, 0, ' %', '控制前后方向的弯曲程度；0% 压成直带。'),
    (WIDTH, '椭圆宽度', 35, 100, 100, 0, ' %', '控制椭圆横向展开多少，频谱柱高度单独计算。'),
    (SEAM, '接点位置', 0, 100, 50, 0, ' %', '0% 为左端、50% 为控件水平居中、100% 为右端。竖条处衔接新旧频谱。'),
    (PERIOD, '每圈扫光时间', .5, 12, 2.1, 1, ' s', '扫光回到接点所需的时间。'),
)
FIELDS = frozenset((MODE, *(field for field, *_ in CONTROLS)))
ROWS = 80


def normalize(layer):
    if layer.setdefault(MODE, FIXED) not in (FIXED, SWEEP):
        raise ValueError('频谱接点动效无效。')
    for key, title, low, high, default, decimals, *_ in CONTROLS:
        value = layer.setdefault(key, default)
        if type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high:
            raise ValueError(f'{title}须为 {low}–{high}。')
        if not decimals:
            if value != int(value):
                raise ValueError(f'{title}须为整数。')
            layer[key] = int(value)


def _geometry(layer, width, height):
    """Return the visible angular span, the front seam and its projection."""
    cutoff = math.asin(layer[CROP]/100 - 1)
    span = math.pi - 2*cutoff
    bend = layer[BEND]/100
    radius = .452*width*layer[WIDTH]/100

    def project(theta):
        depth = math.sin(theta)
        perspective = 1 + .18*bend*depth
        x = width*.5 + radius*math.cos(theta)
        y = height*(.76 + .192*bend*depth)
        return x, y, depth, perspective

    # Solve the position in projected screen space. A simple angle slider
    # moves very slowly near the tips and does not represent X as a percentage.
    target = width*.5 + radius*(layer[SEAM]/50-1)
    low, high = 0., math.pi
    for _ in range(20):
        mid = (low+high)*.5
        if project(mid)[0] > target:
            low = mid
        else:
            high = mid
    seam = (low+high)*.5
    return cutoff, span, seam, project


def _bars(layer, height, geometry):
    start, span, seam, project = geometry
    count = layer['visualizer_bar_count']
    inset = 1-layer['visualizer_bar_gap']/100
    step = span/count
    for band in range(count):
        theta = start + (seam-start + (band+.5)*step) % span
        x, y, depth, perspective = project(theta)
        left = project(max(start, theta-step/2))
        right = project(min(start+span, theta+step/2))
        distance = math.hypot(right[0]-left[0], right[1]-left[1])
        bar_width = max(.90, distance*inset)
        yield band, x, y, depth, bar_width, height*.59*perspective


def _seam_bar(x, y, width, height):
    thickness = min(6., max(2.6, min(width, height)*.036))
    top = max(0., y-height*.41)
    bottom = min(height-1., y+height*.022)
    return x-thickness/2, top, x+thickness/2, bottom


def _highlight(color):
    return QtGui.QColor(*(round(211+channel*44/255) for channel in color.getRgb()[:3]), color.alpha())


def poster(layer, width=430, height=155):
    factor = min(1., 550/max(width, height))
    width, height = max(2, round(width*factor)), max(2, round(height*factor))
    image = QtGui.QImage(width, height, QtGui.QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(QtCore.Qt.GlobalColor.transparent)
    painter = QtGui.QPainter(image)
    geometry = _geometry(layer, width, height)
    start, span, seam, project = geometry
    color = QtGui.QColor(layer['visualizer_color'])
    try:
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        for front in (False, True):
            painter.setOpacity(1. if front else .46)
            painter.setPen(QtGui.QPen(color, .7))
            painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
            path = QtGui.QPainterPath()
            for i in range(257):
                theta = start + span*i/256
                x, y, depth, _ = project(theta)
                if (depth >= 0) != front:
                    if not path.isEmpty():
                        painter.drawPath(path)
                    path = QtGui.QPainterPath()
                    continue
                (path.moveTo if path.elementCount() == 0 else path.lineTo)(x, y)
            painter.drawPath(path)
            painter.setPen(QtCore.Qt.PenStyle.NoPen)
            painter.setBrush(color)
            for band, x, y, depth, wide, tall in _bars(layer, height, geometry):
                if (depth >= 0) != front:
                    continue
                u = band/layer['visualizer_bar_count']
                energy = (.07+.71*math.exp(-((u-.18)/.22)**2)+.28*math.exp(-((u-.62)/.16)**2))
                rise = tall*min(.98, energy*(.68+.32*math.sin(band*.78)**2)*layer['visualizer_gain']/150)
                radius = min(wide*.5, rise*.5)
                painter.drawRoundedRect(QtCore.QRectF(x-wide*.5, y-rise, wide, rise), radius, radius)
        x, y, *_ = project(seam)
        left, top, right, bottom = _seam_bar(x, y, width, height)
        painter.setBrush(_highlight(color))
        painter.drawRoundedRect(QtCore.QRectF(left, top, right-left, bottom-top), 1., 1.)
    finally:
        painter.end()
    return image


def _maps(layer, width, height):
    import numpy as np

    count = layer['visualizer_bar_count']
    decks = 1 if layer[CROP] == 100 else 2
    xmap = np.full((height*decks, width), 65535, dtype=np.uint16)
    ymap = np.full_like(xmap, 65535)
    geometry = _geometry(layer, width, height)
    start, span, seam, project = geometry

    def row_offset(depth):
        return height if decks == 2 and depth >= 0 else 0

    by_deck = [[] for _ in range(decks)]
    for bar in _bars(layer, height, geometry):
        by_deck[row_offset(bar[3])//height].append(bar)
    for deck, bars in enumerate(by_deck):
        bars.sort(key=lambda bar: bar[1])
        centers = _column_centers(bars, width)
        offset = height*deck
        for i, ((band, _, y, _, wide, tall), center) in enumerate(zip(bars, centers)):
            left = (centers[i-1]+center)//2+1 if i and centers[i-1] < center else 0
            right = (center+centers[i+1])//2+1 if i+1 < len(bars) and center < centers[i+1] else width
            stepx = max(left, round(center-wide/2))
            stopx = min(right, max(center+1, round(center+wide/2)))
            top = max(0, math.ceil(y-tall))
            bottom = min(height, math.floor(y)+1)
            region = np.s_[top+offset:bottom+offset, stepx:stopx]
            xmap[region] = band
            source = np.rint((1-(y-np.arange(top, bottom))/tall)*(ROWS-1)).astype(np.uint16)
            ymap[region] = source[:, None]

    # These columns in the source strip carry the unbroken base and the
    # stationary divider. Empty pixels remain out-of-range so remap is clear.
    for theta in np.linspace(start, start+span, width*7):
        x, y, depth, _ = project(theta)
        px = min(width-1, round(x))
        py = min(height-1, round(y))+row_offset(depth)
        xmap[py, px], ymap[py, px] = count, ROWS-1
    if width >= 4 and height >= 4:
        x, y, depth, _ = project(seam)
        left, top, right, bottom = _seam_bar(x, y, width, height)
        offset = row_offset(depth)
        region = np.s_[round(top)+offset:round(bottom)+offset+1, max(0, round(left)):min(width, round(right))]
        xmap[region], ymap[region] = count+1, ROWS-1
    return xmap, ymap


def _column_centers(bars, width):
    """Keep foreshortened neighbours from replacing each other's columns."""
    positions = [max(0, min(width-1, round(bar[1]))) for bar in bars]
    if len(bars) > width:
        return positions
    centers = []
    minimum = 0
    for i, position in enumerate(positions):
        center = max(minimum, min(position, width-len(bars)+i))
        centers.append(center)
        minimum = center + 1
    return centers


def _write_maps(directory, layer, width, height):
    from model.AppDataStorage import data_file

    values = '-'.join(str(layer[k]) for k in (CROP, BEND, WIDTH, SEAM,
                                             'visualizer_bar_count', 'visualizer_bar_gap'))
    paths = [directory/f'perspective-{width}x{height}-{values}-{axis}.pgm' for axis in ('x', 'y')]
    if not all(path.is_file() for path in paths):
        for path, table in zip(paths, _maps(layer, width, height)):
            header = f'P5\n{width} {table.shape[0]}\n65535\n'.encode('ascii')
            data_file(path).write_bytes(header + table.astype('>u2').tobytes())
    return paths


def _at_seam(filters, values, transition, label, fps):
    live, older, delayed = (label+s for s in ('_live', '_older', '_delay'))
    delay = max(1, round(min(30, fps)*.30))
    # Band zero exits the divider with the newest data. The end of the
    # strip is delayed; the gradient across the strip joins the two moments
    # without flashing or caching a rendered composition.
    lookback = 'clip((X/max(1,W-1)-.14)/.72,0,1)'
    filters += [f'[{values}]split=2[{live}][{older}]',
                f'[{older}]tpad=start={delay}:start_mode=clone[{delayed}]',
                f"[{live}][{delayed}]blend=c3_expr='A+(B-A)*{lookback}':shortest=1[{transition}]"]


def append(args, filters, audio, plane, index, label, layer, size, duration, fps, directory):
    from .layer_transform import angle, native_rotate

    width, height = size
    factor = min(1., 640/width, 360/height)
    aw, ah = max(2, round(width*factor)), max(2, round(height*factor))
    count = layer['visualizer_bar_count']
    values, transition, tint, projected = (label+s for s in ('_values', '_junction', '_tint', '_perspective'))
    spectrum_strip(filters, audio, values, layer, count, ROWS, duration, fps)
    _at_seam(filters, values, transition, label, fps)
    color = QtGui.QColor(layer['visualizer_color'])
    highlight = _highlight(color)
    sweep = '0'
    if layer[MODE] == SWEEP:
        seconds = layer[PERIOD]
        sweep = f'0.88*max(0,1-mod(T/{seconds}-X/{count}+1,1)/.145)^2'
    channels = []
    for key, base, bright in zip('rgb', color.getRgb()[:3], highlight.getRgb()[:3]):
        channels.append(f"{key}='if(eq(X,{count+1}),{bright},{base}+{bright-base}*({sweep}))'")
    alpha = f"if(eq(X,{count}),153,alpha(X,Y))"
    filters.append(f'[{transition}]pad=iw+2:ih:0:0:white,format=gbrap,geq='
                   + ':'.join(channels) + f":a='{alpha}'[{tint}]")
    paths = _write_maps(directory, layer, aw, ah)
    args += ['-i', str(paths[0]), '-i', str(paths[1])]
    filters.append(f'[{tint}][{index}:v][{index+1}:v]remap=fill=black@0,format=gbrap[{projected}]')
    if layer[CROP] != 100:
        far, near, faded, front, joined = (label+s for s in ('_far', '_near', '_faded', '_front', '_joined'))
        filters += [f'[{projected}]split=2[{far}][{near}]',
                    f"[{far}]crop={aw}:{ah}:0:0:exact=1,lutrgb=a='val*0.46'[{faded}]",
                    f'[{near}]crop={aw}:{ah}:0:{ah}:exact=1[{front}]',
                    f'[{faded}][{front}]overlay=format=auto,format=gbrap[{joined}]']
        projected = joined
    glow = layer['visualizer_bar_glow']/100
    if glow:
        core, halo, haze, merged = (label+s for s in ('_core', '_halo', '_haze', '_merged'))
        sigma = .65 + layer['visualizer_bar_glow_width']*.043
        filters += [f'[{projected}]split=2[{core}][{halo}]',
                    f"[{halo}]gblur=sigma={sigma:.6f}:steps=2:planes=8,lutrgb=a='val*{glow:.6f}'[{haze}]",
                    f'[{haze}][{core}]overlay=format=auto,format=gbrap[{merged}]']
        projected = merged
    opacity = color.alphaF()*layer['opacity']/100
    tail = f"lutrgb=a='val*{opacity:.8f}',scale={width}:{height}:flags=bilinear,format=rgba"
    if angle(layer):
        tail += ',' + native_rotate(angle(layer))
    filters.append(f'[{projected}]{tail}[{plane}]')
    return 2
