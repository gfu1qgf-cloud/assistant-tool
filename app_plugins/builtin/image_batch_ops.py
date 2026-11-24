"""Content-driven raster conversion and fast review; no source mutations."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
import io
import os
from pathlib import Path
from time import monotonic

from PIL import Image, ImageOps, UnidentifiedImageError

from model.AppDataStorage import data_directory, data_file, data_io

FORMATS = {'JPEG': '.jpg', 'PNG': '.png', 'WEBP': '.webp'}
KNOWN_EXTENSIONS = frozenset('.jpg .jpeg .jpe .jfif .png .webp .gif .bmp .dib .tif .tiff .ico .avif .heic .heif .j2k .jp2 .tga .ppm .pbm .pgm .qoi'.split())
DECODERS = ('JPEG', 'PNG', 'GIF', 'WEBP', 'BMP', 'DIB', 'TIFF', 'ICO', 'AVIF', 'JPEG2000', 'TGA', 'PPM', 'QOI')
MAX_PIXELS = 48_000_000
MAX_FILE_BYTES = 192 * 1024 * 1024
MAX_ITEMS = 25000


@dataclass(frozen=True)
class Source:
    path: Path
    relative: Path
    explicit: bool = False


def discover(inputs, *, recursive, excluding=None, check=lambda: None):
    excluded = Path(excluding).resolve() if excluding else None
    sources = {}
    roots = [Path(entry).expanduser().resolve() for entry in inputs]
    prefix_root = len(roots) > 1

    def add(path, rel, explicit=False):
        if path not in sources and (explicit or excluded is None or not path.is_relative_to(excluded)):
            sources[path] = Source(path, rel, explicit)
            if len(sources) > MAX_ITEMS:
                raise ValueError(f'单批最多扫描 {MAX_ITEMS:,} 个文件，请缩小范围；没有截掉后半批。')

    for root in roots:
        check()
        if root.is_file():
            add(root, Path(root.name), True)
            continue
        if not root.is_dir():
            raise ValueError(f'输入路径不存在：{root}')
        if excluded is not None and root.is_relative_to(excluded):
            raise ValueError('输出目录不能是扫描目录本身或它的上级，请选择其他目录。')
        for base, dirs, files in os.walk(root, followlinks=False, onerror=lambda error: (_ for _ in ()).throw(error)):
            check()
            base = Path(base)
            dirs[:] = sorted((d for d in dirs if recursive and not (base/d).is_symlink()
                             and not getattr(base/d, 'is_junction', lambda: False)()
                             and (excluded is None or not (base/d).resolve().is_relative_to(excluded))),
                             key=str.casefold)
            for file in sorted(files, key=str.casefold):
                check()
                path = base / file
                if path.is_symlink() or not path.is_file():
                    continue
                rel = path.relative_to(root)
                add(path, Path(root.name or '图片') / rel if prefix_root else rel)
    return list(sources.values())


def image_header(header):
    return (header.startswith((b'\xff\xd8\xff', b'\x89PNG\r\n\x1a\n', b'GIF87a', b'GIF89a', b'BM',
                               b'II*\x00', b'MM\x00*', b'II+\x00', b'MM\x00+', b'\x00\x00\x01\x00',
                               b'\x00\x00\x00\x0cjP  \r\n\x87\n', b'\xff\x4f\xff\x51', b'qoif'))
            or header[:4] == b'RIFF' and header[8:12] == b'WEBP'
            or header[4:8] == b'ftyp' and any(header[i:i+4] in {b'avif', b'avis', b'heic', b'heix', b'mif1', b'msf1'}
                                            for i in range(8, len(header)-3, 4))
            or len(header) >= 3 and header[:1] == b'P' and header[1] in b'123456' and header[2] in b'\r\n\t ')


def open_image(stream):
    # Allow only raster decoders; no EPS/Ghostscript or vector parser fallback.
    # The independent cap below is stricter than Pillow's default pixel limit.
    source = Image.open(stream, formats=DECODERS)
    if source.width * source.height > MAX_PIXELS:
        source.close()
        raise ValueError(f'像素超过 {MAX_PIXELS//1_000_000} MP，未解码。')
    return source


def thumbnail(source, edge=1024):
    # JPEG can skip decoding full resolution for thumbnails.
    if source.format == 'JPEG':
        source.draft('RGB', (edge, edge))
    source.thumbnail((edge, edge), Image.Resampling.LANCZOS, reducing_gap=2.0)
    image = ImageOps.exif_transpose(source)
    if 'A' in image.getbands() or 'transparency' in image.info:
        rgba = image.convert('RGBA')
        white = Image.new('RGB', rgba.size, 'white')
        white.paste(rgba, mask=rgba.getchannel('A'))
        return white
    return image.convert('RGB')


def preview_bytes(path, edge=920):
    path = Path(path)
    if path.stat().st_size > MAX_FILE_BYTES:
        raise ValueError('文件超过 192 MiB。')
    with data_file(path).open('rb') as stream, open_image(stream) as source:
        image = thumbnail(source, edge)
        buffer = io.BytesIO()
        image.save(buffer, 'JPEG', quality=86)
        return buffer.getvalue()


def target_directory(output, relative):
    root = data_directory(output)
    if relative.parent != Path('.'):
        root = root.directory(str(relative.parent))
    root.ensure()
    return root


def publish_unique(stage, output, stem, suffix, check):
    for serial in range(1, 10001):
        check()
        # Reserve space for a suffix even when the source has a long name.
        label = stem[:110].rstrip(' .') or '图片'
        label += '' if serial == 1 else f' ({serial})'
        target = output.file(label + suffix).path
        try:
            if os.name == 'nt':
                data_io.rename(stage, target)  # Windows rename never replaces an existing file.
            else:
                data_io.link(stage, target)
            return target
        except FileExistsError:
            continue
    raise ValueError('同名副本已超过 10000 个，未覆盖旧文件。')


def convert_image(source, target_format, output, relative, check):
    raw_format = source.format
    directory = target_directory(output, relative)
    with data_io.TemporaryDirectory(prefix='.image-convert-', dir=str(directory.path)) as stage:
        temporary = Path(stage) / ('result' + FORMATS[target_format])
        image = ImageOps.exif_transpose(source)
        has_alpha = 'A' in image.getbands() or 'transparency' in image.info
        if target_format == 'JPEG' and has_alpha:
            rgba = image.convert('RGBA')
            image = Image.new('RGB', rgba.size, 'white')
            image.paste(rgba, mask=rgba.getchannel('A'))
        elif has_alpha:
            image = image.convert('RGBA')
        elif image.mode.startswith('I;16'):
            if target_format == 'PNG':
                image = image.convert('I;16')
            else:
                # Pillow's plain RGB conversion would clip 16-bit values
                # above 255 instead of mapping them onto the 8-bit range.
                import numpy as np
                image = Image.fromarray((np.asarray(image, dtype=np.uint32) >> 8).astype(np.uint8))
                if target_format == 'WEBP':
                    image = image.convert('RGB')
        elif image.mode in {'I', 'F'}:
            raise ValueError('不支持自动缩放 32 位／浮点图片的亮度，未转换。')
        elif image.mode not in {'RGB', 'L'} or target_format == 'WEBP':
            image = image.convert('RGB')
        # Write pixels in the requested encoder, not just under a new suffix.
        # ICC profiles from non-RGB color spaces are not copied onto RGB pixels.
        options = {'JPEG': {'quality': 94, 'subsampling': 0}, 'PNG': {'compress_level': 3},
                   'WEBP': {'quality': 92, 'method': 3}}[target_format]
        profile = source.info.get('icc_profile')
        with data_file(temporary).open('wb') as handle:
            if profile and source.mode in {'RGB','RGBA','L'} and source.mode[0] == image.mode[0]:
                options['icc_profile'] = profile
            image.info.clear()
            image.save(handle, format=target_format, **options)
        with data_file(temporary).open('rb') as handle, open_image(handle) as verified:
            if verified.format != target_format or verified.size != image.size:
                raise ValueError('写入复检失败，未发布成品。')
            verified.verify()
        check()
        target = publish_unique(temporary, directory, relative.stem, FORMATS[target_format], check)
    return raw_format, str(target)


def process_source(entry, payload, check):
    path = entry.path
    result = {'path': str(path), 'actual': '', 'detail': ''}
    candidate = entry.explicit or path.suffix.casefold() in KNOWN_EXTENSIONS
    try:
        check()
        with data_file(path).open('rb') as stream:
            header = stream.read(96)
            if not candidate and not image_header(header):
                # Some TGA files have no leading magic, but newer variants
                # have a fixed footer, even when the name is completely wrong.
                if stream.seek(0, os.SEEK_END) >= 26:
                    stream.seek(-18, os.SEEK_END)
                    if stream.read(18) != b'TRUEVISION-XFILE.\x00':
                        return None
                else:
                    return None
            stream.seek(0)
            stat = path.stat()
            result['stamp'] = [stat.st_size, stat.st_mtime_ns]
            if stat.st_size > MAX_FILE_BYTES:
                raise ValueError('文件超过 192 MiB，未解码。')
            with open_image(stream) as source:
                result['actual'] = source.format or ''
                multi = getattr(source, 'n_frames', 1) != 1
                if multi and (payload['mode'] == 'audit' or not payload.get('first_frame')):
                    return dict(result, status='skipped', detail='动画／多页图片未处理；不能按静态图片判定。')
                if payload['mode'] == 'convert':
                    actual, target = convert_image(source, payload['format'], payload['output'], entry.relative, check)
                    return dict(result, actual=actual, status='converted', output=target,
                                detail='只转换首帧' if multi else '')
                import numpy as np
                from .image_black_text import black_text_boxes
                boxes = black_text_boxes(np.asarray(thumbnail(source)), sensitive=payload.get('sensitive', False))
                return dict(result, boxes=boxes, status='suspect' if boxes else 'unchecked',
                            detail=f'发现 {len(boxes)} 处疑似黑字' if boxes else '未触发初筛；未人工确认')
    except UnidentifiedImageError:
        return dict(result, status='error', detail='文件损坏或格式暂不支持，未修改。')
    except Image.DecompressionBombError:
        return dict(result, status='error', detail='图片尺寸异常，未解码。')
    except (OSError, ValueError, SyntaxError, EOFError) as error:
        return dict(result, status='error', detail=str(error)[:220])


def run_image_batch(payload, context):
    mode = payload['mode']
    if mode not in {'convert', 'audit'} or mode == 'convert' and payload.get('format') not in FORMATS:
        raise ValueError('不支持的图像处理参数。')
    context.report('正在查找输入文件…')
    entries = discover(payload['inputs'], recursive=payload['recursive'],
                       excluding=payload.get('output') if mode == 'convert' else None, check=context.check_canceled)
    if mode == 'convert':
        data_directory(payload['output']).ensure()
    rows, done, last = {}, 0, 0.
    pending = {}
    queue = iter(enumerate(entries))
    # Bound both memory and dispatch queue; several large files will not
    # occupy the entire disk/CPU or flood the UI with progress callbacks.
    def submit(pool):
        item = next(queue, None)
        if item is not None:
            index, entry = item
            pending[pool.submit(process_source, entry, payload, context.check_canceled)] = index

    with ThreadPoolExecutor(max_workers=1 if mode == 'convert' else 2,
                            thread_name_prefix='image-batch') as pool:
        for _ in range(4):
            submit(pool)
        while pending:
            context.check_canceled()
            ready, _ = wait(pending, timeout=.15, return_when=FIRST_COMPLETED)
            for future in ready:
                index = pending.pop(future)
                row = future.result()
                if row is not None:
                    rows[index] = row
                done += 1
                submit(pool)
            now = monotonic()
            if ready and now-last >= .15:
                context.report(f'已检查 {done:,}/{len(entries):,} 个文件', done*100//max(1, len(entries)))
                last = now
    context.report('处理完成', 100)
    return {'mode': mode, 'scanned': len(entries), 'rows': [rows[index] for index in sorted(rows)],
            'output': payload.get('output', '')}
