"""Read published style JSON and cache newly translated native presets."""
import json
from threading import Lock
import time
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from . import cloud_subtitles as native


SERVER = 'https://vn-subtitle-cloud.fb-muse-dad32d.workers.dev'
FRESH_SECONDS = 900
_LOCK = Lock()


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, stream, code, message, headers, url):
        return None


def _get(path):
    request = Request(SERVER + path, headers={'Accept': 'application/json', 'User-Agent': 'BatchTextVideo'})
    limit = 6 * 1024**2
    with build_opener(_NoRedirect(), ProxyHandler({})).open(request, timeout=10) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError('样式目录响应过大。')
    return json.loads(data)


def _cache_file():
    from app_paths import DATA_ROOT
    from model.AppDataStorage import data_file
    return data_file(DATA_ROOT / 'BatchTextVideo' / 'native-subtitle-additions.json')


def _read_cache():
    try:
        store = _cache_file().read_json()
        if (store['version'] == 1 and isinstance(store['items'], dict)
                and type(store['checked_at']) in (int, float)):
            return store
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return {'version': 1, 'checked_at': 0, 'items': {}}


def additions():
    return _read_cache()['items']


def _pages(category):
    expected_kind = 'subtitle' if category == '字幕' else 'overlay'
    offset = 0
    total = stride = version = None
    while total is None or offset < total:
        params = urlencode({'category': category, 'offset': offset, 'limit': 150, 'sort': 'default'})
        page = _get('/api/v1/items?' + params)
        if total is None:
            total, stride, version = page['total'], page['limit'], page['catalog_version']
            if type(total) is not int or not 0 <= total <= 5000 or type(stride) is not int or not 1 <= stride <= 200:
                raise ValueError('样式目录分页无效。')
        rows = page['items']
        if (page['offset'] != offset or page['total'] != total or page['limit'] != stride
                or page['catalog_version'] != version or len(rows) != min(stride, total-offset)
                or any(row['category'] != category or row['kind'] != expected_kind for row in rows)):
            raise ValueError('样式目录更新中，请稍后重试。')
        yield from rows
        offset += stride


def refresh(*, force=False):
    from .caption_styles import effects
    with _LOCK:
        cache = _read_cache()
        now = time.time()
        if not force and 0 <= now-cache['checked_at'] < FRESH_SECONDS:
            return 0
        known = native.catalog()
        incoming = {}
        for category in native.CATEGORIES:
            for row in _pages(category):
                code = native.normalize_code(row['id'])
                if not code.startswith(('S-', 'O-')) or code in incoming:
                    raise ValueError('样式编号重复或无效。')
                incoming[code] = row
        new = {}
        for code, row in incoming.items():
            if code in known:
                continue
            item = _get(f'/api/v1/items/{code}?preview=1')['item']
            if item['id'] != code or item['kind'] != row['kind'] or not isinstance(item['style'], dict):
                raise ValueError(f'{code} 的样式详情无效。')
            entry = native.compile_style(dict(id=code, kind=item['kind'], category=row['category'],
                title=item.get('title') or item.get('name') or code, style=item['style']))
            effects({'caption_effects_version': 1, 'caption_effects': entry['effects']}, include_common=False)
            new[code] = entry
        _cache_file().write_json({'version': 1, 'checked_at': now, 'items': {**cache['items'], **new}},
                                 ensure_ascii=False, separators=(',', ':'))
        native.catalog.cache_clear()
        return len(new)
