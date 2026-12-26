"""Frequency-driven particles using a static atlas and streaming FFmpeg filters."""
from functools import lru_cache
from io import BytesIO
from math import isfinite

from qt_compat import QtGui

from . import audio_visualizer_atmosphere as atmosphere

STREAM, WAVE, SPHERE = 'particle_stream', 'particle_wave', 'particle_sphere'
STYLES = (('贴边粒子流', STREAM), ('粒子波浪', WAVE), ('分频粒子球', SPHERE))
COLORS = {STREAM: '#ffd494', WAVE: '#85ddf0', SPHERE: '#d8bbff'}
SIZE = 'visualizer_particle_size'
DENSITY = 'visualizer_particle_density'
BANDS = ('visualizer_particle_bass', 'visualizer_particle_mid', 'visualizer_particle_treble')
CONTROLS = (
    (SIZE, '粒子大小', 40, 300, 100, 0, ' %', '100% 为样式的默认粒径。'),
    (DENSITY, '粒子密度', 10, 220, 100, 0, ' %', '改变生成的粒子数量。'),
    *[(key, title, 0, 200, 100, 0, ' %', '设为 0 时关闭该频段的反应。')
      for key, title in zip(BANDS, ('低频响应', '中频响应', '高频响应'))],
)
FIELDS = frozenset(field for field, *_ in CONTROLS)

# Cascading the sections keeps bass hits from driving the highest band.
BAND_FILTERS = (
    'highpass=f=35,lowpass=f=155,lowpass=f=155',
    'highpass=f=165,highpass=f=165,lowpass=f=2300,lowpass=f=2300',
    'highpass=f=2350,highpass=f=2350,lowpass=f=12500',
)
DRIFTS = {STREAM: ((0., .0018), (0., .0026), (0., .0034)),
          WAVE: ((.0009, 0.), (-.00070, 0.), (.00062, 0.))}


def normalize(layer):
    for field, title, low, high, default, _, _, _ in CONTROLS:
        value = layer.setdefault(field, default)
        if type(value) not in (int, float) or not isfinite(value) or not low <= value <= high:
            raise ValueError(f'{title}须为 {low}–{high}。')


def positions(style, band, count, width, height):
    import numpy as np

    rng = np.random.default_rng(143 + band*23)
    x, y, z = rng.random((3, count))
    if style == STREAM:
        y = .027 + y*.946
        phase = 2*np.pi*(1.7*y + .14*band)
        distance = (.12 + .076*np.sin(phase) + .027*np.cos(2*phase) + .025*(band-1)
                    + rng.normal(0, .027+.010*band, count))
        x = np.where(x > .50, 1-distance, distance)
    elif style == WAVE:
        x = x*.56 + .016 + .202*band
        phase = 2*np.pi*(1.52*x + .105*band)
        y = (.58 + .090*np.sin(phase) + .042*np.sin(2.02*phase)
             + (band-1)*.090 + rng.normal(0, .032, count))
    else:
        r = (.145 + .116*band) * min(width, height) * (.86+.24*z)
        angle = 2*np.pi*x
        latitude = y*2 - 1
        ring = r*np.sqrt(1-latitude**2)
        dx, depth = ring*np.cos(angle), ring*np.sin(angle)
        tilt = (.36, -.60, .89)[band]
        dy = r*latitude*(.97, .60, .47)[band]*np.cos(tilt) - depth*np.sin(tilt)
        turn = (-.16, -.48, .54)[band]
        x = .5 + (dx*np.cos(turn) - dy*np.sin(turn))/width
        y = .5 + (dx*np.sin(turn) + dy*np.cos(turn))/height
    return x*width, y*height, z


def dot_mask(style, band, width, height, density, size):
    import numpy as np
    count = round((400, 300, 230)[band]*density/100*min(1, width*height/24000))
    x, y, light = positions(style, band, max(2, count), width, height)
    # Stamp softly shaded dots into one immutable texture per frequency band.
    radius = np.clip(min(width, height)/265, .55, 1.4) * size/100 * (.72 + .52*light)
    ix, iy = x.astype(int), y.astype(int)
    level = (.31 + .63*light**1.45) * (1.0, .89, .99)[band]
    mask = np.zeros((height, width), np.float32)
    extent = max(2, int(np.ceil(2.5*radius.max())))
    for v in range(-extent, extent+1):
        for u in range(-extent, extent+1):
            px, py = ix+u, iy+v
            square = ((px-x)**2 + (py-y)**2) / np.maximum(radius**2, .075)
            brightness = level*(.79*np.exp(-2.8*square) + .21*np.exp(-.45*square))
            np.maximum.at(mask, (py % height, px % width), brightness)
    return np.rint(mask*255).astype(np.uint8)


def _motion_maps(style, width, height):
    import numpy as np
    x = (np.arange(width, dtype=np.float32)[None, :] + .5)/width
    y = (np.arange(height, dtype=np.float32)[:, None] + .5)/height
    zero = np.zeros((height, width), np.float32)
    if style == STREAM:
        # Incoming sample coordinates move away from the centre so the
        # visible flow bends gently into the picture on strong notes.
        dx = (2*x-1)*min(width*.112, 36)*(.7 + .3*np.sin(2*np.pi*y))
        dy = zero
    elif style == WAVE:
        dx = zero
        dy = np.sin(2*np.pi*(1.55*x + .27*y)) * min(height*.17, 48)
    else:
        dx, dy = (1-2*x)*min(width*.10, 50), (1-2*y)*min(height*.10, 50)
    return tuple(np.rint(128+zero+motion).astype(np.uint8) for motion in (dx, dy))


def _atlas(layer, width, height):
    style = layer['visualizer_style']
    density, size = layer[DENSITY], layer[SIZE]
    return (*_dots(style, width, height, density, size), *_motion_maps(style, width, height))


@lru_cache(maxsize=12)
def _dots(style, width, height, density, size):
    return tuple(dot_mask(style, band, width, height, density, size) for band in range(3))


def colors(layer):
    color = QtGui.QColor(layer['visualizer_color'])
    hue, saturation, light, _ = color.getHsvF()
    if saturation <= .015:
        return (color, color, color)
    style = layer['visualizer_style']
    offsets = {STREAM: (-.037, .0, .034), WAVE: (0., .041, .175), SPHERE: (.30, .005, -.17)}[style]
    vividness = (2.05, 1.64, 2.18) if style == SPHERE else (1.52, 1.19, 1.05)
    return tuple(QtGui.QColor.fromHsvF((hue+offset) % 1, min(1., saturation*gain), light, color.alphaF())
                 for offset, gain in zip(offsets, vividness))


def poster(layer, width=260, height=260):
    import numpy as np
    from PIL import Image
    factor = min(1., 300/max(width, height))
    w, h = max(2, round(width*factor)), max(2, round(height*factor))
    masks = _dots(layer['visualizer_style'], w, h, layer[DENSITY], layer[SIZE])
    image = Image.new('RGBA', (w, h))
    strength = layer['visualizer_atmosphere_strength']/100
    for mask, color in zip(masks, colors(layer)):
        tint = Image.new('RGBA', (w, h), color.getRgb())
        alpha = np.rint(np.minimum(mask.astype(np.float32)*strength, 255)*color.alphaF())
        tint.putalpha(Image.fromarray(alpha.astype(np.uint8)))
        image.alpha_composite(tint)
    return QtGui.QImage(image.tobytes(), w, h, w*4, QtGui.QImage.Format.Format_RGBA8888).copy()


def _write_atlas(directory, layer, width, height):
    import numpy as np
    from PIL import Image
    from model.AppDataStorage import data_file
    style = layer['visualizer_style']
    path = directory/f'{style}-{width}x{height}-{layer[DENSITY]}-{layer[SIZE]}.png'
    if not path.is_file():
        image = Image.fromarray(np.concatenate(_atlas(layer, width, height), axis=1))
        encoded = BytesIO()
        image.save(encoded, format='PNG', compress_level=2)
        data_file(path).write_bytes(encoded.getvalue())
    return path


def _energy(filters, audio, outputs, label, layer, rate, length, width, height):
    taps = [f'{label}_band_{band}' for band in range(3)]
    filters.append(f'[{audio}]atrim=end={length:.9f},aresample=48000,aformat=channel_layouts=mono,'
                   f'apad=whole_dur={length:.9f},atrim=end={length:.9f},asplit=3'
                   + ''.join(f'[{tap}]' for tap in taps))
    smooth = atmosphere.buffer_filter(layer[atmosphere.BUFFER], rate)
    for band, (tap, target, frequency, key) in enumerate(zip(taps, outputs, BAND_FILTERS, BANDS)):
        gain = layer['visualizer_gain']/100 * (1.8, 2.05, 2.65)[band]
        response = layer[key]/100
        # A soft knee retains headroom for a strong signal. Response scales
        # the motion/brightness depth independently of the audio sensitivity.
        lut = f"lut=y='min(255,{response:.6f}*255*max(0,val-2)/(52+max(0,val-2)))'"
        filters.append(f'[{tap}]{frequency},volume={gain:.6f},{atmosphere.meter(rate)},'
                       f'{lut}{smooth},scale={width}:{height}:flags=neighbor[{target}]')


def append(args, filters, audio, plane, index, label, layer, size, duration, fps, directory):
    from .layer_transform import angle, native_rotate

    style = layer['visualizer_style']
    x_motion, y_motion = style != WAVE, style != STREAM
    width, height = size
    factor = min(1., 448/max(width, height))
    aw, ah = max(2, round(width*factor)), max(2, round(height*factor))
    rate = min(30, fps)
    length = duration + 1/float(rate)
    args += ['-framerate', str(rate), '-i', str(_write_atlas(directory, layer, aw, ah))]
    tags = [label+f'_tile_{tile}' for tile in range(5)]
    filters.append(f'[{index}:v]format=gray,loop=loop=-1:size=1:start=0,setpts=N/({rate}*TB),'
                   f'trim=duration={length:.9f},split=5' + ''.join(f'[{name}]' for name in tags))
    maps = {}
    for axis, offset in (('x', 3), ('y', 4)):
        maps[axis] = [label+f'_{axis}map_{band}' for band in range(3)]
        filters.append(f'[{tags[offset]}]crop={aw}:{ah}:{offset*aw}:0:exact=1,split=3'
                       + ''.join(f'[{name}]' for name in maps[axis]))

    energies = [label+f'_energy_{band}' for band in range(3)]
    _energy(filters, audio, energies, label, layer, rate, length, aw, ah)
    speed = layer['visualizer_atmosphere_speed']/100
    strength = layer['visualizer_atmosphere_strength']/100
    opacity = layer['opacity']/100
    trail = layer['visualizer_atmosphere_trail']
    decay = f',lagfun=decay={2**(-6/(trail*float(rate))):.9f}:planes=1' if trail else ''
    # Integer steps in displace can make a small dot pop between pixels.
    # Crossfade a few adjacent masks at the working resolution when
    # buffering is enabled. The longer user-adjusted trail stays separate.
    frames = min(4, round(layer[atmosphere.BUFFER]*rate/3))
    step_blend = f',tmix=frames={frames}:planes=1' if frames > 1 else ''
    rendered = []
    for band, color in enumerate(colors(layer)):
        tag = label + f'_particles{band}'
        travel = ''
        if speed and style == SPHERE:
            drift = (.24, -.17, .13)[band]*speed
            travel = f",rotate=a='{drift:.6f}*t':ow=iw:oh=ih:c=black"
        elif speed:
            h, v = DRIFTS[style][band]
            travel = f',scroll=h={h*speed*30/rate:.8f}:v={v*speed*30/rate:.8f}'
        filters.append(f'[{tags[band]}]crop={aw}:{ah}:{band*aw}:0:exact=1{travel}[{tag}_dots]')
        levels = [tag+'_light']
        for axis, moving in (('x', x_motion), ('y', y_motion)):
            if moving:
                levels.append(tag+'_move_'+axis)
        filters.append(f'[{energies[band]}]split={len(levels)}' + ''.join(f'[{name}]' for name in levels))
        moved = {}
        for axis, moving in (('x', x_motion), ('y', y_motion)):
            moved[axis] = maps[axis][band]
            if moving:
                filters.append(f"[{moved[axis]}][{tag}_move_{axis}]"
                               f"lut2=c0='128+(x-128)*y/255'[{tag}_mapped_{axis}]")
                moved[axis] = tag+'_mapped_'+axis
        base = (.91, .78, .70)[band]
        depth = (1.13, 1.16, 1.43)[band]
        alpha = opacity*color.alphaF()
        filters += [
            f'[{tag}_dots][{moved["x"]}][{moved["y"]}]displace=edge=mirror[{tag}_warp]',
            f"[{tag}_warp][{tag}_light]lut2=c0='min(255,x*{strength:.6f}*({base}+{depth}*y/255))"
            f"*{alpha:.6f}'{step_blend}{decay}[{tag}_mask]",
            f'[{tag}_mask]split=2[{tag}_alpha][{tag}_color]',
            f'[{tag}_color]format=gbrp,lutrgb=r={color.red()}:g={color.green()}:b={color.blue()}[{tag}_rgb]',
            f'[{tag}_rgb][{tag}_alpha]alphamerge,format=rgba[{tag}_rgba]',
        ]
        rendered.append(tag+'_rgba')
    filters.append(f'[{rendered[0]}][{rendered[1]}]overlay=format=rgb[{label}_duo]')
    tail = f'scale={width}:{height}:flags=bilinear,format=rgba'
    if angle(layer):
        tail += ',' + native_rotate(angle(layer))
    filters.append(f'[{label}_duo][{rendered[2]}]overlay=format=rgb,{tail}[{plane}]')
    return 1
