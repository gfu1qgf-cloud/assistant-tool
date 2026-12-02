"""Carry a scrolling history of the audio spectrum along a perspective arc."""
import math

from qt_compat import QtCore, QtGui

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
    (SEAM, '接点位置', 0, 100, 50, 0, ' %', '0% 为左端、50% 为控件水平居中、100% 为右端。新频谱从这里向前流动。'),
    (PERIOD, '每圈流动时间', .5, 12, 2.1, 1, ' s', '控制频谱柱走完一圈的速度。扫光开启时沿用此时长。'),
)
FIELDS = frozenset((MODE, *(field for field, *_ in CONTROLS)))
STRIP_WIDTH, ROWS, RATE = 512, 64, 30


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
    _, _, seam, project = geometry
    color = QtGui.QColor(layer['visualizer_color'])
    try:
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        for front in (False, True):
            painter.setOpacity(1. if front else .46)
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

    decks = 1 if layer[CROP] == 100 else 2
    xmap = np.full((height*decks, width), 65535, dtype=np.uint16)
    ymap = np.full_like(xmap, 65535)
    start, span, seam, project = _geometry(layer, width, height)
    radius = project(0.)[0]-width*.5

    # Map continuous positions rather than pre-cut slots. The source strip
    # can now move underneath the ellipse without stepping from bar to bar.
    for px in range(max(0, math.ceil(width*.5-radius)), min(width, math.floor(width*.5+radius)+1)):
        theta = math.acos((px-width*.5)/radius)
        for front in (False, True) if decks == 2 else (True,):
            angle = theta if front else (-theta if theta < math.pi/2 else math.tau-theta)
            if not start <= angle <= start+span:
                continue
            _, y, _, perspective = project(angle)
            offset = height if decks == 2 and front else 0
            tall = height*.59*perspective
            top, bottom = max(0, math.ceil(y-tall)), min(height, math.floor(y)+1)
            region = np.s_[top+offset:bottom+offset, px]
            phase = ((angle-seam)/span) % 1.
            column = min(STRIP_WIDTH-1, int(phase*STRIP_WIDTH))
            xmap[region] = column
            ymap[region] = np.rint((1-(y-np.arange(top, bottom))/tall)*(ROWS-2))
            rail = min(height-1, round(y))+offset
            xmap[rail, px], ymap[rail, px] = column, ROWS-1

    if width >= 4 and height >= 4:
        x, y, _, _ = project(seam)
        left, top, right, bottom = _seam_bar(x, y, width, height)
        offset = height if decks == 2 else 0
        first, stop = round(top), round(bottom)+1
        region = np.s_[first+offset:stop+offset, max(0, round(left)):min(width, round(right))]
        xmap[region] = STRIP_WIDTH
        ymap[region] = np.rint(np.linspace(0, ROWS-1, stop-first))[:, None]
    return xmap, ymap


def _write_maps(directory, layer, width, height):
    from model.AppDataStorage import data_file

    values = '-'.join(str(layer[k]) for k in (CROP, BEND, WIDTH, SEAM))
    paths = [directory/f'perspective-gate-{width}x{height}-{values}-{axis}.pgm' for axis in ('x', 'y')]
    if not all(path.is_file() for path in paths):
        for path, table in zip(paths, _maps(layer, width, height)):
            header = f'P5\n{width} {table.shape[0]}\n65535\n'.encode('ascii')
            data_file(path).write_bytes(header + table.astype('>u2').tobytes())
    return paths


def _history(filters, audio, output, layer, duration):
    # An FFT of 1024 with a hop of 800 at 24 kHz writes exactly one column
    # per video tick. New data enters at X=0 and pushes old samples right.
    history = round(layer[PERIOD]*RATE)
    volume = layer['visualizer_gain']/100
    length = duration+2/RATE
    motion = []
    smooth = layer['visualizer_bar_smooth']
    if smooth > 1:
        previous = 1-layer['visualizer_bar_attack']/100
        weights = ' '.join(f'{previous**(i/1.4):.6f}' for i in range(smooth-1, -1, -1))
        motion.append(f"tmix=frames={smooth}:weights='{weights}':planes=1")
    release = layer['visualizer_bar_release']/100
    if release:
        motion.append(f'lagfun=decay={release:.6f}:planes=1')
    response = ','.join([*motion, f'scale={STRIP_WIDTH}:1:flags=bilinear',
                        f'scale=iw:{ROWS}:flags=neighbor,format=gbrap'])
    # Reduce the log-frequency spectrogram to three broad-band magnitudes
    # before laying out the history. Weight each band so higher tones still
    # produce visible columns without introducing a whole-image flash.
    filters.append(f'[{audio}]atrim=end={duration:.9f},aresample=24000,aformat=channel_layouts=mono,'
                   f'highpass=f=43,volume={volume:.6f},apad=whole_dur={length:.9f},atrim=end={length:.9f},'
                   f'showspectrum=s={history}x512:slide=rscroll:color=channel:saturation=0:'
                   'scale=cbrt:fscale=log:overlap=.21875:fps=30,format=gray,'
                   f'scale={history}:3:flags=area,'
                   "geq=lum='clip(max(1.15*lum(X,0),max(1.07*lum(X,1),.92*lum(X,2)))-15,0,255)',"
                   f'crop=iw:1:0:0:exact=1,{response}[{output}]')


def _moving_mask(layer, fps=RATE):
    count = layer['visualizer_bar_count']
    cell = STRIP_WIDTH/count
    half = (1-layer['visualizer_bar_gap']/100)*.5
    seconds = layer[PERIOD]
    advance = count/(seconds*min(RATE, fps))
    gap = f'clip(({half:.6f}-abs(mod(ld(1)+{count},1)-.5))*{cell:.9f},0,1)'
    if advance > .5:
        # When many fine bars pass a pixel each frame, average their pixel
        # coverage over part of the frame to limit reverse-motion aliasing.
        exposure = min(1., .81*advance)
        def accumulated(x):
            return (f'({2*half:.6f}*floor({x})+'
                    f'clip(mod({x}+{count+1},1)-{.5-half:.6f},0,{2*half:.6f}))')
        before = f'ld(1)-{exposure/2:.8f}'
        after = f'ld(1)+{exposure/2:.8f}'
        gap = f'clip(({accumulated(after)}-{accumulated(before)})/{exposure:.8f},0,1)'
    # The cell itself travels at the writing speed. Sample its centre
    # from the matching age in the history to keep its crest coherent.
    return (f'st(0,mod(T*{count}/{seconds:.8f},1));st(1,(X+.5)/{cell:.9f}-ld(0));'
            f'st(2,(floor(ld(1))+.5+ld(0))*{cell:.9f}-.5);'
            f'st(3,{gap});'
            f'st(4,(H-3)*r(clip(ld(2),0,{STRIP_WIDTH-1}),0)/255);'
            '255*ld(3)*clip(ld(4)-(H-2-Y),0,1)')


def _seam_light(period):
    # The divider stays put. Slide a short highlight toward its foot with
    # the recent energy, easing it out before restarting at the top.
    step = STRIP_WIDTH*.04/period
    return (f'st(0,mod(T/1.10,1));st(1,clip(((r(0,0)+2*r({step:.6f},0)'
            f'+r({2*step:.6f},0))/4-4)/125,0,1));'
            '162+ld(1)*(18+75*max(0,1-4.1*abs(Y/(H-1)-ld(0)))^2*sin(PI*ld(0)))')


def append(args, filters, audio, plane, index, label, layer, size, duration, fps, directory):
    from .layer_transform import angle, native_rotate

    width, height = size
    factor = min(1., 640/width, 360/height)
    aw, ah = max(2, round(width*factor)), max(2, round(height*factor))
    values, tint, projected = (label+s for s in ('_history', '_tint', '_perspective'))
    _history(filters, audio, values, layer, duration)
    color = QtGui.QColor(layer['visualizer_color'])
    highlight = _highlight(color)
    sweep = '0'
    if layer[MODE] == SWEEP:
        seconds = layer[PERIOD]
        sweep = f'0.92*max(0,1-mod(T/{seconds}-X/{STRIP_WIDTH}+1,1)/.18)^2'
    channels = []
    for key, base, bright in zip('rgb', color.getRgb()[:3], highlight.getRgb()[:3]):
        channels.append(f"{key}='if(eq(X,{STRIP_WIDTH}),{bright},{base}+{bright-base}*({sweep}))'")
    # The guide shares the rolling history at its exact position, including
    # its silence and fading tail, even when an optional sweep is running.
    rail = f'clip((r(X,0)-3)/48,0,1)*(85+176*({sweep}))'
    alpha = (f'if(eq(X,{STRIP_WIDTH}),({_seam_light(layer[PERIOD])}),'
             f'if(eq(Y,H-1),{rail},({_moving_mask(layer, fps)})))')
    filters.append(f'[{values}]pad=iw+1:ih:0:0:white,format=gbrap,geq='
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
