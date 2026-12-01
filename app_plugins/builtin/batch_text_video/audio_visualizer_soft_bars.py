"""Rounded mirrored spectrum with a decaying alpha trail."""
import math

from qt_compat import QtCore, QtGui

STYLE = 'soft_bars'
ANALYSIS_LOOKAHEAD = .5  # 125 ms normalization blocks and an FFT window.
CONTROLS = (
    ('visualizer_bar_count', '柱条数量', 16, 80, 48, '', '横向频带的数量。'),
    ('visualizer_bar_gap', '柱间距', 12, 65, 30, ' %', '每格中留给间隔的比例。'),
    ('visualizer_bar_radius', '圆角', 0, 100, 55, ' %', '0 为方角，数值越大端头越圆。'),
    ('visualizer_bar_glow', '辉光强度', 0, 100, 52, ' %', '0 时关闭辉光。'),
    ('visualizer_bar_glow_width', '辉光范围', 1, 100, 42, ' %', '控制光晕向轮廓外扩散的范围。'),
    ('visualizer_bar_smooth', '平滑帧数', 1, 8, 3, ' 帧', '1 帧时关闭跨帧平滑。'),
    ('visualizer_bar_attack', '响应速度', 10, 100, 80, ' %', '越高越侧重当前帧，重音起跳越快。'),
    ('visualizer_bar_release', '余韵', 0, 98, 85, ' %', '越高拖尾淡出越慢，0 时关闭拖尾。'),
)
FIELDS = frozenset(field for field, *_ in CONTROLS)
DEFAULTS = {field: default for field, _, _, _, default, _, _ in CONTROLS}


def normalize(layer):
    for field, title, low, high, default, _, _tip in CONTROLS:
        value = layer.setdefault(field, default)
        if type(value) not in (int, float) or not low <= value <= high or int(value) != value:
            raise ValueError(f'{title}须为 {low}–{high} 之间的整数。')
        layer[field] = int(value)


def draw_poster(painter, canvas, layer, color):
    bar_count = layer['visualizer_bar_count']
    space = layer['visualizer_bar_gap'] / 100
    glow = layer['visualizer_bar_glow'] / 100
    glow_width = layer['visualizer_bar_glow_width'] / 42
    center = canvas.height() / 2
    step = canvas.width() / (bar_count + space)
    width = step * (1 - space)
    radius = width * layer['visualizer_bar_radius'] / 200
    gain = layer['visualizer_gain'] / 150
    painter.setPen(QtCore.Qt.PenStyle.NoPen)
    for index in range(bar_count):
        position = index / bar_count
        shape = (.66 * math.exp(-((position - .28) / .19)**2)
                 + .25 * math.exp(-((position - .64) / .16)**2))
        variation = .52 + .48 * math.sin(index * .79 + .3)**2
        half = min(.88 * center, (2 + center * shape * variation) * gain)
        x = (index + space) * step
        rect = QtCore.QRectF(x, center - half, width, 2 * half)
        if glow:
            for extent, opacity in ((3.5, .16), (1.6, .34)):
                spread = extent * glow_width
                halo = QtGui.QColor(color)
                halo.setAlphaF(color.alphaF() * opacity * glow)
                painter.setBrush(halo)
                painter.drawRoundedRect(rect.adjusted(-spread, -spread, spread, spread),
                                        radius + spread, radius + spread)
        painter.setBrush(color)
        painter.drawRoundedRect(rect, radius, radius)


def spectrum_strip(filters, audio, output, layer, count, strip, duration, fps, *, baseline='white'):
    """One FFT and the same temporal response for all shaped spectra."""
    rate = min(30, fps)
    decay = (layer['visualizer_bar_release'] / 100) ** (30 / rate)
    smooth = layer['visualizer_bar_smooth']
    history = 1 - layer['visualizer_bar_attack'] / 100
    motion = []
    if smooth > 1:
        weights = ' '.join(f'{history**(offset / 1.4):.6f}' for offset in range(smooth-1, -1, -1))
        motion.append(f"tmix=frames={smooth}:weights='{weights}':planes=8")
    if decay:
        motion.append(f'lagfun=decay={decay:.8f}:planes=8')
    temporal = ''.join(',' + item for item in motion)
    sensitivity = layer['visualizer_gain'] / 100
    # Replace the FFT floor with a consistent one-pixel base per half.
    filters.append(f'[{audio}]atrim=end={duration:.9f},aresample=48000,aformat=channel_layouts=mono,'
                   'highpass=f=50,highshelf=f=2100:g=5,'
                   f'dynaudnorm=f=125:g=3:p=0.72:m=4:t=0.012,volume={sensitivity:.6f},'
                   f'showfreqs=s={count}x{strip}:r={rate}:mode=bar:fscale=log:ascale=cbrt:'
                   f'win_size=2048:averaging=2:colors=white,format=gbrap,'
                   f'crop={count}:{strip-1}:0:0:exact=1,pad=iw:{strip}:0:0:{baseline}{temporal}[{output}]')


def append(filters, audio, plane, label, layer, width, height, duration, fps):
    """Keep temporal filtering and glow inside the encoder's filter graph."""
    from .layer_transform import angle, native_rotate
    count = layer['visualizer_bar_count']
    cell = 12
    gap = max(1, round(cell * layer['visualizer_bar_gap'] / 100))
    strip = max(28, min(120, round(height * .43)))
    source, upper = label + '_values', label + '_upper'
    spectrum_strip(filters, audio, source, layer, count, strip, duration, fps)
    filters.append(f'[{source}]scale=iw*{cell}:ih:flags=neighbor,format=rgba,'
                   f'drawgrid=w={cell}:h=ih+2:y=-1:c=black@0:t={gap}:replace=1,format=gbrap[{upper}]')
    other, mirror, lower = (label + suffix for suffix in ('_other', '_mirror', '_lower'))
    shape = label + '_shape'
    roundness = layer['visualizer_bar_radius'] / 100
    glow = layer['visualizer_bar_glow'] / 100
    glow_sigma = .7 + layer['visualizer_bar_glow_width'] * .081
    margin = 18
    rounding = f'gblur=sigma={roundness*2.85:.6f}:steps=2:planes=8,' if roundness else ''
    filters += [f'[{upper}]split=2[{other}][{mirror}]',
                f'[{mirror}]vflip[{lower}]',
                f'[{other}][{lower}]vstack=inputs=2,'
                f'pad=iw+{2*margin}:ih+{2*margin}:{margin}:{margin}:black@0,format=gbrap,'
                f"{rounding}lutrgb=a='clip((val-42)*1.62,0,255)'[{shape}]"]
    color = QtGui.QColor(layer['visualizer_color'])
    opacity = color.alphaF() * layer['opacity'] / 100
    tint = f'r={color.red()}:g={color.green()}:b={color.blue()}'
    if glow:
        foreground, halo = label + '_cores', label + '_halos'
        body, haze, merged = label + '_body', label + '_haze', label + '_merged'
        filters += [f'[{shape}]split=2[{foreground}][{halo}]',
                    f'[{foreground}]lutrgb={tint}[{body}]',
                    f'[{halo}]gblur=sigma={glow_sigma:.6f}:steps=2:planes=8,'
                    f"lutrgb={tint}:a='min(255,val*{glow*2.9:.6f})'[{haze}]",
                    f'[{haze}][{body}]overlay=format=auto,format=gbrap[{merged}]']
        shape = merged
    else:
        tinted = label + '_tinted'
        filters.append(f'[{shape}]lutrgb={tint}[{tinted}]')
        shape = tinted
    tail = f"lutrgb=a='val*{opacity:.8f}',scale={width}:{height}:flags=bilinear,format=rgba"
    if angle(layer):
        tail += ',' + native_rotate(angle(layer))
    filters.append(f'[{shape}]{tail}[{plane}]')
