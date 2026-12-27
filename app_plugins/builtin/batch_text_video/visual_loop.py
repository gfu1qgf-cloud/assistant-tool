"""Alpha-correct loop joins; only overlap heads/tails are held in RAM."""
from collections import deque
from contextlib import closing, ExitStack
import math
import subprocess

from .matting_assets import fingerprint, verify_file
from .matting_live import StreamInput, dynamic
from .matting_models import check_cancel

BUFFER_LIMIT = 256*1024**2  # Per input, head + tail, independent of clip length.


def enabled(layer):
    from .visual_media import is_animated
    return (layer.get('media_loop', True) and layer.get('media_loop_transition', 'none') == 'fade'
            and layer.get('media_loop_fade', .3) > 0 and is_animated(layer.get('path', '')))


class LoopInput(StreamInput):
    def __new__(cls, layer, duration, fps, ffmpeg, box):
        binding = layer['_matting_binding'] if dynamic(layer) else dict(mode='visual_loop', source=fingerprint(layer['path']))
        value = super().__new__(cls, binding, duration, True, fps, ffmpeg)
        value.source_width, value.source_height = value.width, value.height
        # Key/AI at original resolution, then keep overlap frames at the size
        # actually needed by the composition. Never upscale the RAM buffers.
        from .size_modes import is_full
        ratios=(box[0]/value.width,box[1]/value.height)
        ratio=min(1.,max(ratios) if is_full(layer) else min(ratios))
        value.fit_mode='fixed'
        if layer.get('size_mode')=='stretch':
            value.width,value.height=max(1,min(value.width,round(box[0]))),max(1,min(value.height,round(box[1])))
        elif layer.get('size_mode')=='cover' and not layer.get('media_crop_alpha'):
            value.fit_mode='cover'
            cw,ch=min(value.width,value.height*box[0]/box[1]),min(value.height,value.width*box[1]/box[0])
            ratio=min(1.,box[0]/cw,box[1]/ch)
            value.width,value.height=max(1,round(cw*ratio)),max(1,round(ch*ratio))
        else:value.width, value.height = max(1, round(value.width*ratio)), max(1, round(value.height*ratio))
        from .engine import resolve_tools, probe
        _, ffprobe = resolve_tools(ffmpeg)
        value.clip_duration = probe(value, ffprobe)['duration']
        from .visual_loop_region import selected, validate
        from .matting_video import describe
        value.region = selected(layer)
        if value.region: validate(value.region, describe(probe(value, ffprobe)))
        clip_frames = max(1, round(value.clip_duration*float(value.fps)))
        if value.region: clip_frames = max(1, round((value.region['end']-value.region['start'])*float(value.fps)))
        requested = max(1, round(layer['media_loop_fade']*float(value.fps))) if enabled(layer) else 0
        limit = BUFFER_LIMIT//(2*value.width*value.height*4)
        value.overlap = min(requested, clip_frames//3, limit)
        first_duration = value.region['end'] if value.region else value.clip_duration
        if duration <= first_duration + .5/float(value.fps): value.overlap = 0
        value.loop_layer = dict(layer)
        value.extra_sources = []
        if not dynamic(layer):
            from .chroma_key import active_mask
            mask = active_mask(layer)
            if mask: value.extra_sources.append(fingerprint(mask))
        return value


def blend(tail, head, weight, width, height):
    """Interpolate premultiplied RGB and alpha, return straight RGBA bytes."""
    import numpy as np
    pixels = width * height
    a = np.frombuffer(tail, np.uint8).reshape(pixels, 4)
    b = np.frombuffer(head, np.uint8).reshape(pixels, 4)
    result = np.empty_like(a)
    # Bound the float working set per frame, so parallel joins don't need
    # full-size float copies of either image or of the colour intermediates.
    block = min(pixels, 65536)
    workspace = np.empty((5, block), dtype=np.float32)
    for start in range(0, pixels, block):
        end = min(start + block, pixels)
        left, right, out = a[start:end], b[start:end], result[start:end]
        alpha_a, alpha_b, alpha, colour, other = workspace[:, :end-start]
        np.multiply(left[:, 3], 1-weight, out=alpha_a, dtype=np.float32)
        np.multiply(right[:, 3], weight, out=alpha_b, dtype=np.float32)
        np.add(alpha_a, alpha_b, out=alpha)
        np.rint(alpha, out=colour)
        out[:, 3] = colour
        # Both premultiplied contributions are zero when alpha is zero.
        alpha[alpha == 0] = 1
        for channel in range(3):
            np.multiply(left[:, channel], alpha_a, out=colour)
            np.multiply(right[:, channel], alpha_b, out=other)
            np.add(colour, other, out=colour)
            np.divide(colour, alpha, out=colour)
            np.rint(colour, out=colour)
            out[:, channel] = colour
    return result.tobytes()


def resize_rgba(data, width, height):
    """Downsize AI output without mixing hidden background RGB into hair edges."""
    import cv2
    import numpy as np
    rgba = data.astype(np.float32)
    rgba[:, :, :3] *= rgba[:, :, 3:4]/255
    small = cv2.resize(rgba, (width, height), interpolation=cv2.INTER_AREA)
    alpha = np.clip(small[:, :, 3:4], 0, 255)
    rgb = np.zeros_like(small[:, :, :3])
    np.divide(small[:, :, :3]*255, alpha, out=rgb, where=alpha > 0)
    result = np.empty((height, width, 4), np.uint8)
    result[:, :, :3] = np.rint(np.clip(rgb, 0, 255)).astype(np.uint8)
    result[:, :, 3] = np.rint(alpha[:, :, 0]).astype(np.uint8)
    return result


def cycle(feed, start=None, end=None):
    """One source pass, same key/AI operations as ordinary visual composition."""
    import numpy as np
    from . import matting_render as render
    from .matting_settings import normalize, refine
    spec = feed.spec; check_cancel(feed.cancel)
    ai = spec.binding.get('mode') == 'dynamic'
    predictor = None
    if ai:
        p = normalize(spec.binding['parameters'])
        predictor = render.Predictor(p['model'], p['device'], p['quality'], cancel=feed.cancel)
    args = [spec.ffmpeg, '-nostdin', '-hide_banner', '-loglevel', 'error', '-filter_complex_threads', '1',
            '-threads', '2', '-i', str(spec)]
    filters, label = [], '0:v'
    from .dnx_alpha import add_source
    label, native_count = add_source(args, filters, str(spec), 0, 'loop_dnx', ffmpeg=spec.ffmpeg, cancel=feed.cancel)
    if not ai and spec.loop_layer.get('key_mode', 'none') != 'none':
        from .chroma_key import add_keyed_source
        from .visual_media import is_animated
        label, _ = add_keyed_source(args, filters, spec.loop_layer, 0, 'loop_matte', spec.fps,
                                    is_animated, duration=spec.clip_duration,
                                    source_label=label, auxiliary_index=native_count)
    segment = (f',trim=start={start:.9f}:end={end:.9f},setpts=PTS-STARTPTS' if start is not None else '')
    if ai:
        w, h = spec.source_width, spec.source_height
        filters.append(f'[{label}]fps={float(spec.fps):.9f}{segment},format=rgba[decoded]')
    else:
        w, h = spec.width, spec.height
        from .size_modes import native_scale
        scale=','.join(native_scale({'size_mode':spec.fit_mode},w,h)) if getattr(spec,'fit_mode','fixed')=='cover' else f'scale={w}:{h}'
        from .size_modes import is_full
        if is_full(spec.loop_layer):scale='format=gbrap,premultiply=inplace=1,'+scale+',unpremultiply=inplace=1,format=rgba'
        filters.append(f'[{label}]fps={float(spec.fps):.9f}{segment},format=rgba,{scale},setsar=1[decoded]')
    args += ['-filter_complex', ';'.join(filters), '-map', '[decoded]', '-an', '-sn', '-f', 'rawvideo',
             '-threads', '1', '-pix_fmt', 'rgba', 'pipe:1']
    process = None; frames = 0; stack = ExitStack(); diagnostics=None
    try:
        from .matting_live import Inputs
        inputs = stack.enter_context(Inputs(args, cancel=feed.cancel))
        with feed._process_lock:
            check_cancel(feed.cancel)
            process = subprocess.Popen(inputs.args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            feed.decoder = process
            from .decoder_log import DecoderLog
            diagnostics=DecoderLog(process)
        while True:
            check_cancel(feed.cancel)
            data = process.stdout.read(w*h*4)
            if not data: break
            if len(data) != w*h*4:
                process.wait(timeout=15);diagnostics.check(process,'循环素材解码失败')
                raise ValueError('循环素材帧解码不完整。')
            if ai:
                source = np.frombuffer(data, np.uint8).reshape(h, w, 4)
                rgb, alpha = predictor.predict(source[:, :, :3])
                result = refine(rgb, alpha, source[:, :, 3], p, source_rgb=source[:, :, :3])
                if getattr(spec,'fit_mode','fixed')=='cover':
                    rh,rw=result.shape[:2];cw,ch=min(rw,round(rh*spec.width/spec.height)),min(rh,round(rw*spec.height/spec.width))
                    xx,yy=(rw-cw)//2,(rh-ch)//2;result=result[yy:yy+ch,xx:xx+cw]
                if (w, h) != (spec.width, spec.height):
                    result = resize_rgba(result, spec.width, spec.height)
                data = result.tobytes()
            frames += 1; yield data
        check_cancel(feed.cancel)
        process.wait(timeout=15);diagnostics.check(process,'循环素材解码失败')
        if not frames: raise ValueError('循环素材没有可解码的画面。')
    finally:
        with feed._process_lock:
            render._stop(process)
            if process and process.stdout: process.stdout.close()
            feed.decoder = None
        if diagnostics:diagnostics.close()
        stack.close()


def frames(feed):
    spec = feed.spec
    verify_file(spec.binding['source'], '原素材')
    for source in spec.extra_sources: verify_file(source, '辅助遮罩')
    if getattr(spec, 'region', None):
        yield from region_frames(feed)
        return
    count = max(1, math.ceil(spec.duration*float(spec.fps)))
    written, head, overlap = 0, [], spec.overlap
    first = True
    while written < count:
        check_cancel(feed.cancel)
        tail = deque()
        with closing(cycle(feed)) as source:
            skipped = 0
            for frame in source:
                check_cancel(feed.cancel)
                if first and len(head) < overlap:
                    head.append(frame); written += 1; yield frame
                elif not first and skipped < len(head):
                    skipped += 1
                else:
                    tail.append(frame)
                    if len(tail) > overlap:
                        written += 1; yield tail.popleft()
                if written >= count: return
        if not overlap or len(tail) != overlap or len(head) != overlap:
            # A short/damaged duration estimate must not silently lose frames.
            for frame in tail:
                written += 1; yield frame
                if written >= count: return
            overlap = 0; head.clear()
        else:
            for index, frame in enumerate(tail):
                check_cancel(feed.cancel)
                weight = (index+1)/(overlap+1)
                written += 1
                yield blend(frame, head[index], weight, spec.width, spec.height)
                if written >= count: return
        first = False


def region_frames(feed):
    """Keep intro once; overlap B with A, never with the preparation at zero."""
    spec = feed.spec; region = spec.region
    count = max(1, math.ceil(spec.duration*float(spec.fps)))
    written, first, head, overlap = 0, True, [], spec.overlap
    head_start = math.ceil(region['start']*float(spec.fps)-1e-6)
    while written < count:
        tail = deque(); skipped = 0; decoded = 0
        with closing(cycle(feed, 0. if first else region['start'], region['end'])) as source:
            for index, frame in enumerate(source):
                check_cancel(feed.cancel); decoded += 1
                if first and head_start <= index < head_start+overlap: head.append(frame)
                if not first and skipped < overlap:
                    skipped += 1; continue
                tail.append(frame)
                if len(tail) > overlap:
                    written += 1; yield tail.popleft()
                    if written >= count: return
        if not decoded: raise ValueError('循环区间没有可解码画面，请重新设置。')
        if len(head) != overlap or len(tail) != overlap:
            raise ValueError('循环区间画面不足，无法完成叠化，请缩短叠化时间或重新设置区间。')
        for index, frame in enumerate(tail):
            written += 1
            yield blend(frame, head[index], (index+1)/(overlap+1), spec.width, spec.height)
            if written >= count: return
        first = False
