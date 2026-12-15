"""Read the live subtitle catalog and run the local Skia subtitle renderer."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from fractions import Fraction
from itertools import groupby
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import uuid4


SERVER = 'https://vn-subtitle-cloud.fb-muse-dad32d.workers.dev'
STYLE = 'caption_cloud_style'
CATEGORIES = ('字幕', '覆层')
_CODE = re.compile(r'(?:[SO]-[0-9]{1,9}|C-[A-Z0-9]{4,12})\Z')
_CATALOG_LIMIT = 6 * 1024**2


def normalize_code(value):
    if not isinstance(value, str):
        raise ValueError('字幕云样式编号无效。')
    code = value.strip().upper()
    if code and not _CODE.fullmatch(code):
        raise ValueError('字幕云样式编号无效。')
    return code


@dataclass(frozen=True)
class Client:
    node: Path
    root: Path
    cache: Path

    @property
    def script(self):
        return self.root / 'scripts' / 'vn_sub_render.mjs'

    @property
    def catalog_path(self):
        return self.cache / 'subtitle-catalog.json'

    def environment(self):
        exclude = {'NODE_OPTIONS', 'NODE_PATH', 'NODE_EXTRA_CA_CERTS', 'NODE_AUTH_TOKEN', 'NPM_TOKEN'}
        env = {key: value for key, value in os.environ.items()
               if key.upper() not in exclude and not key.upper().startswith(('SUB_CLOUD_', 'VN_SUB_'))}
        env.update(SUB_CLOUD_CACHE_DIR=str(self.cache), VN_SUB_CACHE_DIR=str(self.cache),
                   SUB_CLOUD_LOCAL_ALPHA='1', NODE_DISABLE_COMPILE_CACHE='1')
        return env

    def args(self, code, srt, width, height, fps, duration, stream_duration):
        return [str(self.node), str(self.script), '--base-url', SERVER, '--code', normalize_code(code),
                '--srt', str(srt), '--alpha-canvas',
                f'{width}:{height}:{float(fps):.12g}:{duration:.9f}:{stream_duration:.9f}']


def load_client(path=None):
    if path is None:
        from app_paths import APP_ROOT
        path = APP_ROOT / 'config' / 'subtitle-cloud-client.json'
    try:
        config = json.loads(Path(path).read_text(encoding='utf-8-sig'))
        client = Client(*(Path(config[key]) for key in ('node', 'root', 'cache')))
    except (OSError, ValueError, TypeError, KeyError) as error:
        raise ValueError('找不到字幕云引擎客户端配置。') from error
    if (not all(item.is_absolute() for item in (client.node, client.root, client.cache))
            or not client.node.is_file() or not client.script.is_file()
            or not (client.root / 'node_modules' / '@napi-rs' / 'canvas' / 'package.json').is_file()):
        raise ValueError('字幕云引擎客户端不完整，请检查安装目录。')
    return client


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, stream, code, message, headers, url):
        return None


def _get_page(category, offset):
    query = urlencode(dict(category=category, offset=offset, limit=150, sort='default'))
    request = Request(SERVER + '/api/v1/items?' + query, headers={
        'Accept': 'application/json', 'User-Agent': 'subtitle-cloud-engine/7.0', 'Cache-Control': 'no-cache',
    })
    with build_opener(_NoRedirect(), ProxyHandler({})).open(request, timeout=12) as response:
        raw = response.read(_CATALOG_LIMIT + 1)
    if len(raw) > _CATALOG_LIMIT:
        raise ValueError('字幕云样式清单响应过大。')
    return json.loads(raw)


def _rows(items):
    result, ids = [], set()
    for item in items:
        code = normalize_code(item['id'])
        category = item['category']
        if category not in CATEGORIES or not code.startswith('S-' if category == '字幕' else 'O-') or code in ids:
            raise ValueError('字幕云样式分类或编号不一致。')
        ids.add(code)
        name = str(item.get('title') or item.get('name') or code).strip()
        result.append(dict(id=code, title=name, category=category, usage_mode=item.get('usage_mode', '')))
    return result


def cached_catalog(client):
    try:
        data = json.loads(client.catalog_path.read_text(encoding='utf-8'))
        rows = _rows(data['items'])
        counts = {category: sum(row['category'] == category for row in rows) for category in CATEGORIES}
        if data['server'] == SERVER and data['category_counts'] == counts:
            return rows
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return []


def refresh_catalog(client):
    pages, counts, versions = {}, {}, {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        for category, first in zip(CATEGORIES, pool.map(lambda category: _get_page(category, 0), CATEGORIES)):
            total, limit = first['total'], first['limit']
            if (type(total) is not int or not 0 <= total <= 10000
                    or type(limit) is not int or not 1 <= limit <= 200):
                raise ValueError('字幕云样式清单分页无效。')
            offsets = list(range(limit, total, limit))
            remaining = pool.map(lambda offset: _get_page(category, offset), offsets)
            pages[category] = []
            for offset, page in zip((0, *offsets), (first, *remaining)):
                if (page['catalog_version'] != first['catalog_version'] or page['total'] != total
                        or page['offset'] != offset or len(page['items']) != min(limit, total-offset)
                        or any(item['category'] != category for item in page['items'])):
                    raise ValueError('样式清单正在更新，请稍后刷新。')
                pages[category].extend(page['items'])
            counts[category], versions[category] = total, first['catalog_version']
    rows = _rows(item for category in CATEGORIES for item in pages[category])
    payload = dict(server=SERVER, items=rows, category_counts=counts, catalog_versions=versions)
    client.cache.mkdir(parents=True, exist_ok=True)
    temporary = client.catalog_path.with_name(f'.subtitle-catalog-{uuid4().hex}.tmp')
    try:
        temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        temporary.replace(client.catalog_path)
    finally:
        temporary.unlink(missing_ok=True)
    return rows


def _srt_time(milliseconds):
    seconds, ms = divmod(milliseconds, 1000)
    minutes, sec = divmod(seconds, 60)
    hour, minute = divmod(minutes, 60)
    return f'{hour:02d}:{minute:02d}:{sec:02d},{ms:03d}'


def write_words(path, words):
    def milliseconds(word):
        start = max(0, round(word['start'] * 1000))
        return start, max(start + 1, round(word['end'] * 1000))

    cues = []
    for (start, end), group in groupby(words, milliseconds):
        text = ' '.join(' '.join(word['text'].split()) for word in group).strip()
        if text:
            cues.append(f'{len(cues)+1}\n{_srt_time(start)} --> {_srt_time(end)}\n{text}')
    from model.AppDataStorage import data_file
    with data_file(path).open('w', encoding='utf-8', newline='\n') as handle:
        handle.write('\n\n'.join(cues) + '\n')


class CloudInput(str):
    """A deferred stream. Preparing a job writes only its small SRT."""
    binding = {'mode': 'cloud'}

    def __new__(cls, client, code, path, width, height, fps, duration, stream_duration):
        value = super().__new__(cls, str(path))
        value.client, value.code = client, code
        value.width, value.height = width, height
        value.fps, value.duration = Fraction(str(fps)).limit_denominator(100000), duration
        value.stream_duration = stream_duration
        return value

    def __deepcopy__(self, memo):
        return self

    def options(self):
        return ['-thread_queue_size', '2', '-f', 'rawvideo', '-pixel_format', 'rgba',
                '-video_size', f'{self.width}x{self.height}', '-framerate', str(self.fps)]

    def memory_bytes(self):
        frame = self.width * self.height * 4
        retained = max(6, min(32, 64 * 1024**2 // frame))
        return (retained + 4) * frame + 64 * 1024**2


from .matting_live import Feed


class CloudFeed(Feed):
    def __init__(self, spec):
        super().__init__(spec)
        self.error_prefix = '字幕云渲染失败：'

    def frames(self):
        from .decoder_log import DecoderLog
        from .matting_models import check_cancel
        from .matting_render import _stop
        spec = self.spec
        process = diagnostics = None
        try:
            args = spec.client.args(spec.code, spec, spec.width, spec.height, spec.fps, spec.duration,
                spec.stream_duration)
            with self._process_lock:
                check_cancel(self.cancel)
                self.decoder = process = subprocess.Popen(args, cwd=spec.client.root, env=spec.client.environment(),
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            diagnostics = DecoderLog(process)
            size = 0
            while data := process.stdout.read(65536):
                check_cancel(self.cancel)
                yield data
                size += len(data)
            process.wait(timeout=5)
            check_cancel(self.cancel)
            diagnostics.check(process, spec.code)
            if size == 0 or size % (spec.width * spec.height * 4):
                raise ValueError(f'{spec.code} 的透明画面数据不完整。')
        finally:
            if process:
                with self._process_lock:
                    _stop(process)
                    process.stdout.close()
                    self.decoder = None
            if diagnostics:
                diagnostics.close()


def append_overlay(args, filters, stream, index, background, label, layer, width, height, duration):
    from .layer_timing import active, expression
    args.extend(['-i', stream])
    source = f'{index}:v'
    transforms = []
    if (stream.width, stream.height) != (width, height):
        transforms.append(f'scale={width}:{height}:flags=lanczos')
    opacity = layer.get('opacity', 100) / 100
    if opacity != 1:
        transforms.append(f'colorchannelmixer=aa={opacity:.8f}')
    if transforms:
        mapped = f'{label}_rgba'
        filters.append(f'[{source}]format=rgba,{",".join(transforms)}[{mapped}]')
        source = mapped
    enabled = f":enable='{expression(layer, duration)}'" if active(layer) else ''
    filters.append(f'[{background}][{source}]overlay=0:0:format=auto:alpha=straight:'
                   f'eof_action=pass:repeatlast=0{enabled}[{label}]')
    return 1
