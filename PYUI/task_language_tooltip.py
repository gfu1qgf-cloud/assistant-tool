"""Local Chinese meaning for task-table tooltips; no translation or I/O."""
from functools import lru_cache
from html import escape
import re
import unicodedata

from qt_compat import QtCore


TASK_HOVER_TEXT_ROLE = int(QtCore.Qt.ItemDataRole.UserRole) + 311
_CHINESE_HEADERS = (
    '中文意思', '中文翻译', '中文对照', '中文台词', '中文文案', '中文正文',
    '中文口播', '口播中文台词', '中文', 'taskaudiotextzh', 'chinesescript', 'chinesetranscript',
)
_HAN = re.compile(r'[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U000323af]')
_LIMIT = 100


@lru_cache(maxsize=256)
def _header(value):
    return re.sub(r'[\W_]+', '', unicodedata.normalize('NFKC', value).casefold())


def _brief(value):
    if not isinstance(value, str):
        return ''
    value = value.strip()
    if not _HAN.search(value, 0, _LIMIT):
        return ''
    # Keep one tooltip entry, let Qt wrap it to the available width.
    prefix = ' '.join(value[:_LIMIT * 4].split())
    if len(prefix) > _LIMIT or len(value) > _LIMIT * 4:
        return prefix[:_LIMIT - 1].rstrip() + '…'
    return prefix


def task_hover_text(task, language_name, language_code):
    language = f'检测语言：{language_name} ({language_code})'
    chinese = _brief(getattr(task, 'task_audio_text_zh', None))
    raw = getattr(task, 'raw', None)
    if not chinese and isinstance(raw, dict):
        columns = {_header(str(key)): value for key, value in raw.items()}
        chinese = next((text for key in _CHINESE_HEADERS if (text := _brief(columns.get(key)))), '')
    if not chinese and str(language_code).lower().split('-')[0] in {'zh', 'cmn', 'yue'}:
        chinese = _brief(getattr(task, 'task_audio_text', None))
    if chinese:
        return f'{language}\n中文：{chinese}'
    title = _brief(getattr(task, '_full_task_name', None) or getattr(task, 'task_name', None))
    if title:
        return f'{language}\n中文任务名：{title}'
    return f'{language}\n中文：任务表未提供'


def tooltip_html(parts):
    # Treat even markup-like task and badge text as literal content.
    lines = '<br>'.join(escape(text).replace('\n', '<br>') for text in parts if text)
    return f'<qt>{lines}</qt>' if lines else ''
