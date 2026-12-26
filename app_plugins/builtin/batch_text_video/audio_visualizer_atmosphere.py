"""Audio-driven light and dust composited from static texture maps."""
from functools import lru_cache
from io import BytesIO
from math import isfinite

from qt_compat import QtGui

AFTERGLOW = 'afterglow'
PARTICLES = 'particles'
VEIL = 'light_veil'
RIPPLES = 'light_ripples'
STYLES = (('暖金余晖', AFTERGLOW), ('浮光微粒', PARTICLES),
          ('流光帘幕', VEIL), ('柔光涟漪', RIPPLES))
COLORS = {AFTERGLOW: '#ffbd77', PARTICLES: '#9fdcff', VEIL: '#a0ddff', RIPPLES: '#ddaaff'}
BUFFER = 'visualizer_atmosphere_buffer'
CONTROLS = (
    ('visualizer_atmosphere_strength', '强度', 0, 200, 100, 0, ' %', '控制光纹或微粒的可见强度。'),
    ('visualizer_atmosphere_speed', '速度', 0, 300, 100, 0, ' %', '0 时停止持续漂移，仍响应音频。'),
    ('visualizer_atmosphere_trail', '拖尾', 0, 4, .8, 2, ' s', '控制停顿后的余光，0 时关闭拖尾。'),
    (BUFFER, '亮度缓冲', 0, 1.5, .28, 2, ' s', '数值越大，亮起和回落越平缓。设为 0 可关闭缓冲。'),
)
FIELDS = frozenset(field for field, *_ in CONTROLS)


def buffer_filter(seconds, rate):
    # Smooth the 1-pixel energy signal. Padding with silence avoids a flash
    # on the first sample without shifting the output clock.
    window = round(seconds*rate)
    if window <= 1:
        return ''
    padding = window - 1
    return (f',tpad=start={padding},tmix=frames={window}:planes=1,'
            f'trim=start_frame={padding},setpts=N/({rate}*TB)')


def meter(rate):
    # Sum across the whole meter so a narrow bar for quiet audio is detected.
    return (f'showvolume=w=256:h=1:r={rate}:b=0:t=0:v=0:p=0:f=0:m=r:ds=lin:c=4294967295,'
            "format=rgba,alphaextract,format=gray,geq=lum='psum(W-1,0)/W',crop=1:1:0:0:exact=1")


def normalize(layer):
    for field, title, low, high, default, _, _, _ in CONTROLS:
        value = layer.setdefault(field, default)
        if type(value) not in (int, float) or not isfinite(value) or not low <= value <= high:
            raise ValueError(f'{title}须为 {low}–{high}。')


def dust_texture(width, height, seed, count, size):
    import numpy as np
    rng = np.random.default_rng(seed)
    texture = np.zeros((height, width), dtype=np.float32)
    for _ in range(count):
        x, y = rng.uniform(0, width), rng.uniform(0, height)
        radius = size * rng.uniform(.55, 1.7)
        span = max(2, int(radius*4))
        ix = np.arange(int(x)-span, int(x)+span+1)
        iy = np.arange(int(y)-span, int(y)+span+1)
        dx, dy = ix[None, :]-x, iy[:, None]-y
        halo = np.exp(-(dx*dx+dy*dy) / (2*radius*radius))*.34
        core = np.exp(-(dx*dx+dy*dy) / max(.55, .2*radius*radius))
        if radius > 1.2:
            core += .24*np.exp(-(abs(dx+.37*dy)*2 + abs(dy)*.62) / radius)
        value = (halo+core)*rng.uniform(.40, 1.)
        region = np.ix_(iy % height, ix % width)
        texture[region] = np.maximum(texture[region], value)
    return texture


def maps(style, width, height):
    import numpy as np
    x = (np.arange(width, dtype=np.float32)[None, :] + .5) / width
    y = (np.arange(height, dtype=np.float32)[:, None] + .5) / height
    rim = (abs(2*x-1)**2.2)
    top_bottom = np.minimum(1., np.minimum(y, 1-y)*8)
    if style == AFTERGLOW:
        phase = 2*np.pi*(2*x+y)
        broad = .39 + .25*np.cos(phase + .65*np.sin(4*np.pi*y))
        veins = .31*np.maximum(0, np.cos(phase*2 + 1.55*np.sin(2*np.pi*(x-2*y))))**3
        fine = .31*np.maximum(0, np.sin(phase*3 + 2.4*np.cos(2*np.pi*(2*x+y))))**7
        far = broad + veins
        near = fine
        left = np.exp(-x*5.5 - (y-.24)**2/.17)
        right = np.exp(-(1-x)*5.7 - (y-.72)**2/.19)
        edge = np.minimum(1., .07 + .55*rim + .51*(left+right))*(.48 + .52*top_bottom)
    elif style == VEIL:
        # Seamless, wide light folds that drift sideways across the top.
        bend = 1.2*np.sin(2*np.pi*y)
        far = .20 + .66*(.5+.5*np.cos(2*np.pi*(3*x+y) + bend))**1.5
        near = .40*(.5+.5*np.sin(2*np.pi*(7*x-y) - bend))**3
        edge = (.88*np.exp(-3.0*y) + .10*rim)*np.minimum(1., 5*np.minimum(x, 1-x))
    elif style == RIPPLES:
        # Two overlapping sets of soft arcs near the outside of the frame.
        radius = np.hypot((x-.20)*1.1, .48*np.sin(np.pi*(y-.77)))
        far = .14 + .72*(.5+.5*np.cos(17*radius))**3
        radius = np.hypot((x-.87)*1.1, .48*np.sin(np.pi*(y-.36)))
        near = .58*(.5+.5*np.cos(22*radius+.9))**3
        edge = (.08 + .92*abs(2*x-1)**1.8)*(.27 + .73*top_bottom)
    else:
        size = min(1.45, max(.68, min(width, height)/245))
        far = dust_texture(width, height, 707, 115, size*.70)
        near = dust_texture(width, height, 247, 50, size*1.22)
        edge = (.17 + .83*rim**.5)*(.25+.75*top_bottom)
    tiles = [far, near, edge]
    if style == PARTICLES:
        # FFmpeg displace samples source coordinates. A negative shift on
        # the right moves particles outward.
        tiles.extend(((128 + (1-2*x)*min(width*.11, 45))/255,
                      (128 + (1-2*y)*min(height*.11, 45))/255))
    return np.rint(np.clip(np.stack(np.broadcast_arrays(*tiles)), 0, 1)*255).astype(np.uint8)


@lru_cache(maxsize=8)
def poster_mask(style):
    import numpy as np
    primary, accents, edge = maps(style, 360, 216)[:3].astype(np.float32)/255
    return np.rint(np.minimum(1, primary*.74 + accents)*edge*255).astype(np.uint8)


def poster(layer):
    import numpy as np
    color = QtGui.QColor(layer['visualizer_color'])
    mask = poster_mask(layer['visualizer_style'])
    alpha = np.rint(np.minimum(mask.astype(np.float32) * layer['visualizer_atmosphere_strength']/100, 255)
                   * color.alphaF()).astype(np.uint8)
    rgba = np.empty((*mask.shape, 4), dtype=np.uint8)
    rgba[:, :, :3] = (color.red(), color.green(), color.blue())
    rgba[:, :, 3] = alpha
    h, w = mask.shape
    return QtGui.QImage(rgba.data, w, h, w*4, QtGui.QImage.Format.Format_RGBA8888).copy()


def write_atlas(directory, style, width, height):
    import numpy as np
    from PIL import Image
    from model.AppDataStorage import data_file
    texture = style if style == PARTICLES else f'{style}-v2'
    path = directory / f'{texture}-{width}x{height}.png'
    if not path.is_file():
        atlas = np.concatenate(maps(style, width, height), axis=1)
        encoded = BytesIO()
        Image.fromarray(atlas).save(encoded, format='PNG')
        data_file(path).write_bytes(encoded.getvalue())
    return path


def append(args, filters, audio, plane, index, label, layer, size, duration, fps, directory):
    from .layer_transform import angle, native_rotate
    width, height = size
    scale = min(1., 448/max(width, height))
    aw, ah = max(2, round(width*scale)), max(2, round(height*scale))
    style = layer['visualizer_style']
    particle = style == PARTICLES
    rate = min(24 if particle else 30, fps)
    args += ['-framerate', str(rate), '-i', str(write_atlas(directory, style, aw, ah))]

    far, near, edge, xmap, ymap = [label+'_'+key for key in ('far', 'near', 'edge', 'xmap', 'ymap')]
    tiles = (far, near, edge, xmap, ymap) if particle else (far, near, edge)
    pieces = [key+'_tile' for key in tiles]
    # Only one immutable grayscale atlas is decoded. Every derived stream
    # has a finite clock, including on the audio-only/blank canvas path.
    length = duration + 1/float(rate)
    filters.append(f'[{index}:v]format=gray,loop=loop=-1:size=1:start=0,setpts=N/({rate}*TB),'
                   f'trim=duration={length:.9f},split={len(tiles)}' + ''.join(f'[{key}]' for key in pieces))
    speed = layer['visualizer_atmosphere_speed']/100 * 24/rate
    drifts = {
        AFTERGLOW: ((.0010, .00055), (-.00075, .0011)),
        PARTICLES: ((.0012, .0026), (-.0017, .0037)),
        VEIL: ((.0014, 0), (-.0009, 0)),
        RIPPLES: ((0, -.0014), (0, .0010)),
    }[style]
    for offset, (tile, destination) in enumerate(zip(pieces, tiles)):
        scroll = ''
        if offset < 2 and speed:
            horizontal, vertical = drifts[offset]
            scroll = f',scroll=h={float(horizontal*speed):.8f}:v={float(vertical*speed):.8f}'
        filters.append(f'[{tile}]crop={aw}:{ah}:{offset*aw}:0:exact=1{scroll}[{destination}]')

    energy, volume = label+'_energy', label+'_volume'
    gain = layer['visualizer_gain']/100
    trail = layer['visualizer_atmosphere_trail']
    persistence = ''
    if trail:
        # The exposed time is the duration to fade to 1/16 of a peak.
        persistence = f',lagfun=decay={2**(-4/(trail*float(rate))):.9f}:planes=1'
    persistence += buffer_filter(layer[BUFFER], rate)
    response = 'clip((val-2)*4.2,0,255)' if particle else '255*max(0,val-2)/(40+max(0,val-2))'
    filters.append(f'[{audio}]atrim=end={duration:.9f},aresample=48000,aformat=channel_layouts=mono,'
                   f'highpass=f={65 if particle else 45},volume={gain:.6f},'
                   f'apad=whole_dur={length:.9f},atrim=end={length:.9f},'
                   f'{meter(rate)},'
                   f"lut=y='{response}'{persistence},scale={aw}:{ah}:flags=neighbor[{energy}]")
    balance, gainmap, horizontal, vertical = (label+'_accents', label+'_strength', label+'_dx', label+'_dy')
    tracks = (balance, gainmap, horizontal, vertical) if particle else (balance, gainmap)
    filters.append(f'[{energy}]split={len(tracks)}'+''.join(f'[{key}]' for key in tracks))
    damped, texture, warp = label+'_near_level', label+'_texture', label+'_warp'
    accent_floor = .18 if particle else .42
    filters += [
        f"[{near}][{balance}]lut2=c0='x*({accent_floor:.2f}+{1-accent_floor:.2f}*y/255)'[{damped}]",
        f'[{far}][{damped}]blend=all_mode=screen[{texture}]',
    ]
    if particle:
        map_x, map_y = label+'_map_x', label+'_map_y'
        dust_trail = f',lagfun=decay={2**(-7/(trail*float(rate))):.9f}:planes=1' if trail else ''
        filters += [
            f"[{xmap}][{horizontal}]lut2=c0='128+(x-128)*y/255'[{map_x}]",
            f"[{ymap}][{vertical}]lut2=c0='128+(x-128)*y/255'[{map_y}]",
            f'[{texture}][{map_x}][{map_y}]displace=edge=mirror{dust_trail}[{warp}]',
        ]
        texture = warp
    filters.append(f"[{texture}][{edge}]lut2=c0='x*y/255'[{volume}]")
    mask, alpha, tint, base = (label+'_mask', label+'_alpha', label+'_tint', label+'_base')
    color = QtGui.QColor(layer['visualizer_color'])
    strength = layer['visualizer_atmosphere_strength']/100
    opacity = color.alphaF()*layer['opacity']/100
    floor, range_ = (.14, .86) if particle else (0., 1.)
    filters += [
        f"[{volume}][{gainmap}]lut2=c0='min(255,x*{strength:.6f}*({floor}+{range_}*y/255))*{opacity:.6f}'[{mask}]",
        f'[{mask}]split=2[{alpha}][{tint}]',
        f'[{tint}]format=gbrp,lutrgb=r={color.red()}:g={color.green()}:b={color.blue()}[{base}]',
    ]
    tail = f'scale={width}:{height}:flags=bilinear,format=rgba'
    if angle(layer):
        tail += ',' + native_rotate(angle(layer))
    filters.append(f'[{base}][{alpha}]alphamerge,{tail}[{plane}]')
    return 1
