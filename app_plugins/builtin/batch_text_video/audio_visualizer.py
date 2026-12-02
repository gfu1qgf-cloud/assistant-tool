"""Audio-driven graphics on the composition clock, without a video cache."""
import math
from pathlib import Path
import uuid

from qt_compat import QtCore, QtGui
from . import audio_visualizer_atmosphere as atmosphere
from . import audio_visualizer_particles as particles
from . import audio_visualizer_perspective as perspective
from . import audio_visualizer_soft_bars as soft_bars
from . import audio_visualizer_spectrum as spectrum

KIND = 'audio_visualizer'
MAX_VISUALIZERS = 4
STYLES = (('柔光镜像柱', soft_bars.STYLE), *spectrum.STYLES, ('透视环形频谱', perspective.STYLE),
          *atmosphere.STYLES, *particles.STYLES,
          ('线形波形', 'wave'), ('居中振幅', 'amplitude'), ('频谱柱', 'spectrum'),
          ('环形频谱', 'radial'), ('霓虹波形', 'neon'), ('跳动频谱点', 'dots'))
DEFAULTS = {'visualizer_style': 'wave', 'visualizer_color': '#52e4ff', 'visualizer_gain': 150.}
SHAPED_SPECTRUM = {soft_bars.STYLE, perspective.STYLE, *spectrum.COLORS}
LIGHT_STYLES = atmosphere.COLORS.keys() | particles.COLORS.keys()


def new_visualizer():
    return dict(DEFAULTS, visualizer_style=soft_bars.STYLE, visualizer_color='#ffffff',
                id=uuid.uuid4().hex, kind=KIND, name='音频可视化', source='voice',
                enabled=True, opacity=100, x=50, y=83, width=76, height=14, **soft_bars.DEFAULTS)


def normalize(layer):
    for key, value in DEFAULTS.items():
        layer.setdefault(key, value)
    if layer['visualizer_style'] not in {value for _, value in STYLES}:
        raise ValueError('音频可视化的样式无效。')
    if layer['visualizer_style'] in SHAPED_SPECTRUM or soft_bars.FIELDS.intersection(layer):
        soft_bars.normalize(layer)
    if layer['visualizer_style'] in spectrum.COLORS or spectrum.FIELDS.intersection(layer):
        spectrum.normalize(layer)
    if layer['visualizer_style'] == perspective.STYLE or perspective.FIELDS.intersection(layer):
        perspective.normalize(layer)
    if layer['visualizer_style'] in LIGHT_STYLES or atmosphere.FIELDS.intersection(layer):
        atmosphere.normalize(layer)
    if layer['visualizer_style'] in particles.COLORS or particles.FIELDS.intersection(layer):
        particles.normalize(layer)
    value = layer['visualizer_gain']
    if type(value) not in (int, float) or not math.isfinite(value) or not 10 <= value <= 800:
        raise ValueError('音频可视化的灵敏度须为 10–800%。')
    from .palette_library import canonical
    layer['visualizer_color'] = canonical(layer['visualizer_color'], alpha=True)
    identifier = layer.setdefault('pool_id', '')
    if not isinstance(identifier, str) or len(identifier) > 128:
        raise ValueError('音频可视化的来源池无效。')
    path = layer.setdefault('path', '')
    if not isinstance(path, str) or len(path) > 4096:
        raise ValueError('音频可视化的文件路径无效。')
    return layer


def pool_items(state, identifier):
    if not identifier:
        return '默认音乐池', state.get('music', [])
    from .shared_music import KEY, is_shared
    pools = state.get(KEY, []) if is_shared(identifier) else state.get('resource_pools', [])
    pool = next((item for item in pools if item['id'] == identifier), None)
    if pool is None:
        return '原音频池不可用', []
    if pool['kind'] not in {'voice', 'music'}:
        raise ValueError('音频可视化请选择人声池或音乐池。')
    return pool['name'], pool['items']


def bind_pool(layer, state):
    old = layer.get('sequence_items', [])
    cursor = layer.get('sequence_cursor', 0)
    next_id = old[cursor % len(old)]['id'] if old else None
    name, tracks = pool_items(state, layer.get('pool_id', ''))
    items = [{key: item[key] for key in ('id', 'path', 'name') if key in item} for item in tracks]
    position = next((i for i, item in enumerate(items) if item['id'] == next_id), cursor)
    return {**layer, 'pool_name': name, 'sequence_items': items,
            'sequence_cursor': position % len(items) if items else 0}


def bind_pools(layers, state):
    return [bind_pool(layer, state) if layer['kind'] == KIND and layer['source'] == 'pool'
            else layer for layer in layers]


def box(layer, width, height):
    from .size_modes import effective
    layer = effective(layer)
    w, h = max(2, round(width * layer['width'] / 100)), max(2, round(height * layer['height'] / 100))
    if layer['visualizer_style'] in {'radial', spectrum.RINGS}:
        w = h = min(w, h)
    center_x, center_y = width * layer['x'] / 100, height * layer['y'] / 100
    return QtCore.QRectF(center_x - w / 2, center_y - h / 2, w, h)


def poster(layer):
    """A lightweight design placeholder. Playback renders the actual signal."""
    stage = layer['visualizer_style']
    if stage in atmosphere.COLORS:
        return atmosphere.poster(layer)
    if stage in particles.COLORS:
        return particles.poster(layer)
    if stage == perspective.STYLE:
        return perspective.poster(layer)
    w, h = (240, 240) if stage in {'radial', spectrum.RINGS} else (380, 112)
    image = QtGui.QImage(w, h, QtGui.QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(QtCore.Qt.GlobalColor.transparent)
    color = QtGui.QColor(layer['visualizer_color'])
    gain = layer['visualizer_gain'] / 150
    painter = QtGui.QPainter(image)
    try:
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        if stage == soft_bars.STYLE:
            soft_bars.draw_poster(painter, image, layer, color)
        elif stage in spectrum.COLORS:
            spectrum.poster(painter, image, layer, color)
        elif stage in {'wave', 'neon'}:
            path = QtGui.QPainterPath(QtCore.QPointF(0, 56))
            for x in range(1, 380):
                amplitude = (9 + 26 * abs(math.sin(x * .024))) * gain
                path.lineTo(x, max(0, min(111, 56 + math.sin(x * .28) * amplitude)))
            if stage == 'neon':
                for thickness, level in ((14, .12), (8, .28)):
                    glow = QtGui.QColor(color)
                    glow.setAlphaF(color.alphaF() * level)
                    painter.setPen(QtGui.QPen(glow, thickness))
                    painter.drawPath(path)
            painter.setPen(QtGui.QPen(color, 2.3))
            painter.drawPath(path)
        elif stage == 'radial':
            painter.setPen(QtGui.QPen(color, 3))
            for i in range(96):
                angle = math.tau * i / 96
                dx, dy = math.cos(angle), math.sin(angle)
                length = min(45, (5 + 38 * abs(math.cos(angle * 7) * math.sin(angle * 2))) * gain)
                painter.drawLine(QtCore.QPointF(120 + 65*dx, 120 + 65*dy),
                                 QtCore.QPointF(120 + (65+length)*dx, 120 + (65+length)*dy))
        else:
            for i in range(48):
                power = (.16 + .84 * abs(math.sin(i * .64) * math.cos(i * .13))) * gain
                if stage in {'spectrum', 'dots'}:
                    height = min(112, 105 * power * (1 - .65 * i / 48))
                    if stage == 'spectrum':
                        painter.fillRect(QtCore.QRectF(i * 7.92, 112 - height, 6, height), color)
                    else:
                        painter.setPen(QtCore.Qt.PenStyle.NoPen)
                        painter.setBrush(color)
                        painter.drawEllipse(QtCore.QRectF(i * 7.92, max(0, 107 - height), 5, 5))
                else:
                    height = min(112, 95 * power)
                    painter.fillRect(QtCore.QRectF(i * 7.92, (112 - height) / 2, 6, height), color)
    finally:
        painter.end()
    return image


def draw(painter, layer, width, height, drag_frame):
    from .layer_transform import angle, turn_painter
    rect = box(layer, width, height)
    pivot = rect.center()
    degrees = angle(layer)
    if layer['visualizer_style'] in particles.COLORS:
        image = particles.poster(layer, int(rect.width()), int(rect.height()))
    elif layer['visualizer_style'] == perspective.STYLE:
        image = perspective.poster(layer, int(rect.width()), int(rect.height()))
    else:
        image = poster(layer)
    painter.save()
    try:
        turn_painter(painter, degrees, pivot.x(), pivot.y())
        painter.drawImage(rect, image)
    finally:
        painter.restore()
    if drag_frame is not None:
        drag_frame.add(layer, image, rect, opacity=layer['opacity'] / 100,
                       rotation=degrees, pivot=(pivot.x(), pivot.y()))


def active(layer):
    return layer.get('kind') == KIND and layer['enabled'] and layer['opacity'] > 0


def radial_maps(directory, size, bands, depth):
    """Map a spectrum strip to concentric coordinates once per export."""
    import numpy as np
    from model.AppDataStorage import data_file
    xmap, ymap = [directory / f'radial-{size}-{axis}.pgm' for axis in ('x', 'y')]
    if not (xmap.is_file() and ymap.is_file()):
        axis = np.arange(size, dtype=np.float32) - (size - 1) / 2
        x, y = axis[None, :], axis[:, None]
        radius = np.hypot(x, y) / size
        # The same low-to-high spectrum runs mirrored on the two sides.
        angle = np.abs(np.arctan2(x, -y)) / np.pi
        fraction = (radius - .25) / .23
        outside = (fraction < 0) | (fraction >= 1)
        sector = angle * (bands - 1)
        gap = (sector % 1) > .72
        xs = np.where(outside | gap, 65535, sector.astype(np.int32))
        ys = np.where(outside, 65535, np.floor((1 - fraction) * (depth - 1)))
        header = f'P5\n{size} {size}\n65535\n'.encode('ascii')
        for path, values in ((xmap, xs), (ymap, ys)):
            data_file(path).write_bytes(header + values.astype('>u2').tobytes())
    return xmap, ymap


def graphics_chain(args, filters, audio, plane, index, label, layer, size, duration, fps, directory):
    from .layer_transform import angle, native_rotate
    w, h = size
    style = layer['visualizer_style']
    if style in atmosphere.COLORS:
        return atmosphere.append(args, filters, audio, plane, index, label, layer, size, duration, fps, directory)
    if style in particles.COLORS:
        return particles.append(args, filters, audio, plane, index, label, layer, size, duration, fps, directory)
    if style == perspective.STYLE:
        return perspective.append(args, filters, audio, plane, index, label, layer, size, duration, fps, directory)
    if style in spectrum.COLORS:
        return spectrum.append(args, filters, audio, plane, index, label, layer, size, duration, fps, directory)
    if style == soft_bars.STYLE:
        soft_bars.append(filters, audio, plane, label, layer, w, h, duration, fps)
        return 0
    factor = min(1., 960 / w, 360 / h)
    aw, ah = max(2, round(w * factor)), max(2, round(h * factor))
    if style == 'radial':
        edge = max(2, min(w, h, 320))
        aw, ah = 64, max(2, round(edge * .23))
    elif style in {'spectrum', 'dots'}:
        aw = min(aw, 52)
        if style == 'dots':
            ah = max(2, round(ah / 3))
    rate = min(30, fps)
    color = QtGui.QColor(layer['visualizer_color'])
    alpha = color.alphaF() * layer['opacity'] / 100
    pixel = f'0x{color.name()[1:]}@{alpha:.6f}'
    options = f's={aw}x{ah}:r={rate}:colors={pixel}'
    if style in {'spectrum', 'radial', 'dots'}:
        mode = 'dot' if style == 'dots' else 'bar'
        draw_filter = f'showfreqs={options}:mode={mode}:fscale=log:ascale=sqrt:win_size=2048:averaging=2'
    else:
        mode = 'cline' if style == 'amplitude' else 'p2p'
        draw_filter = f'showwaves={options}:mode={mode}:scale=lin:draw=full'
    generated = label + '_generated'
    zero_line = (',crop=iw:ih-1:0:0:exact=1,pad=iw:ih+1:0:0:black@0'
                 if style in {'spectrum', 'radial', 'dots'} else '')
    filters.append(f'[{audio}]atrim=end={duration:.9f},aresample=48000,aformat=channel_layouts=mono,'
                   f'volume={layer["visualizer_gain"] / 100:.6f},{draw_filter},format=rgba{zero_line}[{generated}]')
    consumed = 0
    if style == 'radial':
        xmap, ymap = radial_maps(directory, edge, aw, ah)
        args += ['-i', str(xmap), '-i', str(ymap)]
        radial = label + '_ring'
        filters.append(f'[{generated}][{index}:v][{index+1}:v]remap=fill=black@0[{radial}]')
        generated, aw, ah = radial, edge, edge
        consumed = 2
    tail = []
    if style in {'spectrum', 'dots'} and w >= 3 * aw:
        tail += ['scale=iw*4:ih:flags=neighbor',
                 'drawgrid=w=4:h=ih+2:y=-1:c=black@0:t=1:replace=1']
        aw *= 4
    if (w, h) != (aw, ah):
        x_sampling = 'neighbor' if style in {'spectrum', 'dots'} else 'bilinear'
        tail.append(f'scale={w}:{h}:flags={x_sampling}')
    if style == 'neon':
        foreground, halo = label + '_stroke', label + '_halo'
        blurred, glowing = label + '_blurred', label + '_glowing'
        filters += [f'[{generated}]split=2[{foreground}][{halo}]',
                    f'[{halo}]format=gbrap,lutrgb=r={color.red()}:g={color.green()}:b={color.blue()},'
                    f"gblur=sigma=2.4:steps=2:planes=8,lutrgb=a='min(255,val*3)'[{blurred}]",
                    f'[{blurred}][{foreground}]overlay=format=auto[{glowing}]']
        generated = glowing
    if angle(layer):
        tail.append(native_rotate(angle(layer)))
    filters.append(f'[{generated}]' + (','.join(tail) or 'null') + f'[{plane}]')
    return consumed


def append(args, filters, layer, index, background, label, width, height, duration, fps,
           *, has_voice, has_music, taps, ffprobe, report, directory):
    from .layer_timing import bounds, active as timed, expression
    start, end = bounds(layer, duration)
    source = layer['source']
    path = layer.get('path')
    invisible = (layer['visualizer_style'] in LIGHT_STYLES
                 and not layer['visualizer_atmosphere_strength'])
    absent = ((source == 'voice' and not has_voice) or (source == 'music' and not has_music)
              or (source not in {'voice', 'music'} and not path))
    if start >= end or absent or invisible:
        if absent and start < end and not invisible:
            report(f'{layer["name"]}：没有可用的来源音轨，已隐藏。')
        filters.append(f'[{background}]null[{label}]')
        return 0

    audio = label + '_audio'
    if source in {'voice', 'music'}:
        taps.setdefault(source, []).append(audio)
        consumed = 0
    else:
        from .engine import probe
        if not Path(path).is_file():
            raise FileNotFoundError(f'{layer["name"]}：音频池文件不存在：{Path(path).name}')
        if not probe(path, ffprobe, audio_only=True)['audio']:
            raise ValueError(f'{layer["name"]}：音频池文件没有音轨：{Path(path).name}')
        args += ['-threads', '1', '-vn', '-sn', '-dn', '-t', f'{end:.9f}', '-i', str(path)]
        filters.append(f'[{index}:a:0]asetpts=PTS-STARTPTS[{audio}]')
        consumed = 1

    rect = box(layer, width, height)
    plane = label + '_plane'
    consumed += graphics_chain(args, filters, audio, plane, index + consumed, label, layer,
        (int(rect.width()), int(rect.height())), end, fps, directory)
    enable = f":enable='{expression(layer, duration)}'" if timed(layer) else ''
    pivot = rect.center()
    filters.append(f"[{background}][{plane}]overlay=x='{pivot.x():.6f}-overlay_w/2':"
                   f"y='{pivot.y():.6f}-overlay_h/2':format=auto:eof_action=pass:repeatlast=0"
                   f"{enable}[{label}]")
    return consumed
