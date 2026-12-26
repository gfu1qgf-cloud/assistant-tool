"""One static feather mask, shared by Qt preview and native FFmpeg composition."""
from functools import lru_cache
import math
from pathlib import Path
from qt_compat import QtCore, QtGui

MAX_CACHED_MASK_BYTES = 8*1024*1024


def clip_bounds(layer,width,height):
    from .size_modes import effective
    layer=effective(layer)
    box=QtCore.QRectF(width*(layer['x']-layer['width']/2)/100,
        height*(layer['y']-layer['height']/2)/100,width*layer['width']/100,height*layer['height']/100).intersected(
            QtCore.QRectF(0,0,width,height))
    if layer.get('caption_clip_axis','vertical')=='vertical':
        box.setLeft(0);box.setRight(width)
    return box


def geometry(layer, width, height):
    from .caption_follow import enabled
    amount = layer.get('caption_clip_feather',0)
    if not enabled(layer) or amount <= 0:
        return None
    box=clip_bounds(layer,width,height)
    if box.isEmpty():
        return None
    extent=box.height() if layer.get('caption_clip_axis','vertical')=='vertical' else min(box.width(),box.height())
    return ((box.left(),box.top(),box.right(),box.bottom()), extent*amount/100)


def _make_mask(width, height, clip, feather, alpha,axis='all'):
    import numpy as np
    left,top,right,bottom=clip
    x=np.arange(width,dtype=np.float32)+.5
    y=np.arange(height,dtype=np.float32)+.5
    x=np.minimum((x-left)/feather,(right-x)/feather)
    y=np.minimum((y-top)/feather,(bottom-y)/feather)
    values=(np.broadcast_to(y[:,None],(height,width)).copy() if axis=='vertical'
            else np.minimum(y[:,None],x[None,:]))
    np.clip(values,0,1,out=values)
    values=np.rint(values*255).astype(np.uint8)
    if alpha:
        # Premultiplied white: all four channels equal the mask alpha.
        pixels=np.repeat(values[:,:,None],4,axis=2)
        return QtGui.QImage(pixels.data,width,height,pixels.strides[0],
                           QtGui.QImage.Format.Format_ARGB32_Premultiplied).copy()
    return QtGui.QImage(values.data,width,height,values.strides[0],QtGui.QImage.Format.Format_Grayscale8).copy()


@lru_cache(maxsize=4)
def _cached_mask(width, height, clip, feather, alpha,axis):
    return _make_mask(width,height,clip,feather,alpha,axis)


def mask_image(layer, width, height, *, alpha=False):
    value=geometry(layer,width,height)
    if value is None:
        return None
    clip,feather=value
    build=_cached_mask if width*height*(4 if alpha else 1)<=MAX_CACHED_MASK_BYTES else _make_mask
    return build(width,height,clip,feather,alpha,layer.get('caption_clip_axis','vertical'))


def apply_preview_mask(image, layer, width, height):
    mask=mask_image(layer,width,height,alpha=True)
    if mask is None:
        return
    painter=QtGui.QPainter(image)
    try:
        painter.setCompositionMode(QtGui.QPainter.CompositionMode.CompositionMode_DestinationIn)
        painter.drawImage(0,0,mask)
    finally:
        painter.end()


def _feather_band(clip, width, height):
    if width % 2 or height % 2:
        return None
    # The mask is zero outside this band. Keep a small transparent border and
    # an even origin/height for the compositor's chroma sampling grid.
    first = max(0, 2 * math.floor(clip[1] / 2) - 4)
    last = min(height, 2 * math.ceil(clip[3] / 2) + 4)
    return (first, last - first) if 0 < last - first < height else None


def prepare_plane(filters, name, ass_path, layer, width, height, duration, fps, mask_input, *, band=None):
    """Return an optional single-frame PNG input; every video clock is finite."""
    from .caption_resources import ass_filter
    rate=f'{float(fps):.9f}'
    from .layer_transform import angle
    mask=mask_image(layer,width,height)
    if mask is None and not angle(layer):
        filters.append(f'color=c=black@0:s={width}x{height}:r={rate}:d={duration:.9f},'
                       f'format=rgba,{ass_filter(ass_path,alpha=True)}[{name}]')
        return None
    from model.AppDataStorage import data_file
    # RGB rendering must not apply libass's default TV-range YCbCr mapping.
    rgb_ass=Path(ass_path).with_suffix('.clip.ass')
    with data_file(ass_path).open('r',encoding='utf8') as source, data_file(rgb_ass).atomic_writer(encoding='utf8',newline='\n') as target:
        inserted=False
        for line in source:
            target.write(line)
            if not inserted and line.strip()=='WrapStyle: 2':target.write('YCbCr Matrix: None\n');inserted=True
    # Derive true coverage from black/white RGB renders. The RGBA ass filter
    # squares translucent fill alpha; using that alpha would darken the text.
    crop = ''
    if band is not None:
        y, rows = band
        crop = f',crop={width}:{rows}:0:{y}'
        mask = mask.copy(0, y, width, rows)
    for color in ('black','white'):
        filters.append(f'color=c={color}:s={width}x{height}:r={rate}:d={duration:.9f},'
                       f'format=rgb24,setparams=range=full,{ass_filter(rgb_ass)}{crop}[{name}_{color}]')
    # Each red sample is 8-bit. Build the coverage table once instead of
    # interpreting the blend expression for every pixel of every frame.
    filters.extend((
        f'[{name}_black]split[{name}_rgb][{name}_black_alpha]',
        f'[{name}_black_alpha]format=gbrp,extractplanes=r[{name}_black_r]',
        f'[{name}_white]format=gbrp,extractplanes=r[{name}_white_r]',
        f'[{name}_white_r][{name}_black_r]lut2=c0=255-x+y:shortest=1[{name}_coverage]'))
    alpha, output = name+'_coverage', name
    if mask is not None:
        alpha, output = name+'_alpha', name+'_straight'
        filters.append(f'[{name}_coverage]split[{alpha}][{name}_mask_alpha]')
    filters.append(f'[{name}_rgb][{alpha}]alphamerge=shortest=1,setparams=alpha_mode=premultiplied,'
                   f'format=rgba:alpha_modes=straight[{output}]')
    if mask is None:
        return None
    path = Path(ass_path).with_suffix('.clip.png')
    if not mask.save(str(path), 'PNG'):
        raise RuntimeError('字幕裁切柔化遮罩保存失败。')
    # Decode the static mask once, then reuse one frame in FFmpeg RAM.
    filters.extend((
        f'[{mask_input}]format=gray,loop=loop=-1:size=1:start=0,setpts=N/({rate}*TB),'
        f'trim=duration={duration:.9f},setsar=1[{name}_mask]',
        f'[{name}_mask_alpha][{name}_mask]blend=all_mode=multiply:shortest=1[{name}_soft_alpha]',
        f'[{name}_straight][{name}_soft_alpha]alphamerge=shortest=1[{name}]'))
    return path


def append_caption(args, filters, source, output, ass_path, layer, width, height, duration, fps, next_index):
    from .layer_transform import angle, rotated_overlay
    cursor = Path(ass_path).with_suffix('.cursor.json').is_file()
    if angle(layer):
        plane = output+'_caption'
        mask = prepare_plane(filters, plane, ass_path, layer, width, height, duration, fps, f'{next_index}:v')
        used = 0
        if mask is not None:
            args.extend(('-i', str(mask)))
            used = 1
        if cursor:
            from .caption_cursor import append_native
            combined = output+'_cursor'
            used += append_native(args, filters, plane, combined, ass_path, layer,
                                  width, height, duration, fps, next_index+used)
            plane = combined
        rotated_overlay(filters, source, plane, output, layer, width, height)
        return used
    if cursor:
        text=output+'_text'
        used=append_caption_text(args,filters,source,text,ass_path,layer,width,height,duration,fps,next_index)
        from .caption_cursor import append_native
        return used+append_native(args,filters,text,output,ass_path,layer,width,height,duration,fps,next_index+used)
    return append_caption_text(args,filters,source,output,ass_path,layer,width,height,duration,fps,next_index)


def append_caption_text(args, filters, source, output, ass_path, layer, width, height, duration, fps, next_index):
    from .caption_resources import ass_filter
    feather = geometry(layer,width,height)
    if feather is None:
        filters.append(f'[{source}]{ass_filter(ass_path)}[{output}]')
        return 0
    name=output+'_caption'
    band = _feather_band(feather[0], width, height)
    mask=prepare_plane(filters,name,ass_path,layer,width,height,duration,fps,f'{next_index}:v',band=band)
    args.extend(('-i',str(mask)))
    y = band[0] if band is not None else 0
    filters.append(f'[{source}][{name}]overlay=0:{y}:format=auto:eof_action=pass[{output}]')
    return 1
