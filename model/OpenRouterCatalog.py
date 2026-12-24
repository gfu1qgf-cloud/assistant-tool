"""Read-only OpenRouter model and provider quotes."""
import json
import re
import time
from decimal import Decimal, InvalidOperation
from urllib.parse import quote

import requests

from model.OfflineMode import require_online

ORIGIN = 'https://openrouter.ai'
COLLECTION = ORIGIN + '/collections/discounted-models'
MODEL_SLUG = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9._-]*/[a-zA-Z0-9][a-zA-Z0-9._:+-]{0,180}')
PROVIDER_SLUG = re.compile(r'[a-z0-9][a-z0-9_-]*(?:/[a-z0-9][a-z0-9_-]*){0,4}')
PRICE_FIELDS = ('prompt', 'completion', 'request', 'image')

# IDs from the linked collection seed the shortlist. Every rate and discount
# shown comes from a fresh API response, including after the offer expires.
OFFER_CANDIDATES = (
    'upstage/solar-mini-4-5', 'inclusionai/ling-3.1-flash', 'upstage/solar-pro-4-contributor',
    'inclusionai/ling-3.0-flash', 'deepseek/deepseek-v4-flash-vision-exp',
    'deepseek/deepseek-chat', 'z-ai/glm-5', 'mistralai/mistral-nemo',
    'alibaba/wan-3.0', 'alibaba/wan-3.0-prime', 'heygen/heygen-video-1',
)


def rate(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)) or len(str(value)) > 100:
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() and 0 <= number <= 10**6 else None


def dollars(value):
    if value is None:
        return '未公布'
    if 0 < value < Decimal('0.000001'):
        return '<$0.000001'
    text = format(value, '.6f').rstrip('0')
    if text.endswith('.'):
        text += '00'
    return '$' + text


def model_slug(value):
    return isinstance(value, str) and MODEL_SLUG.fullmatch(value) and '..' not in value and not value.startswith('openrouter/')


def get_public(path, job, params=None):
    require_online('读取 OpenRouter 公共价格')
    job.check_canceled()
    deadline = time.monotonic() + 15
    try:
        with requests.get(ORIGIN + '/api/v1/' + path, params=params, timeout=(5, 8), stream=True,
                          allow_redirects=False, auth=lambda request: request) as response:
            if response.status_code != 200:
                raise ValueError(f'OpenRouter 目录暂不可用（HTTP {response.status_code}）。')
            body = bytearray()
            for chunk in response.iter_content(65536):
                job.check_canceled()
                body.extend(chunk)
                if len(body) > 8 * 1024 * 1024 or time.monotonic() > deadline:
                    raise ValueError('读取 OpenRouter 目录超时或响应过大。')
    except requests.RequestException as error:
        raise ValueError(f'无法读取 OpenRouter 目录（{type(error).__name__}）。') from None
    data = json.loads(body)
    if not isinstance(data, dict) or 'data' not in data:
        raise ValueError('OpenRouter 目录缺少数据。')
    return data


def text_models(data):
    from model.AIProviderClient import is_free_model

    rows = []
    for row in data:
        model = row.get('id')
        architecture = row.get('architecture') or {}
        if not model_slug(model) or 'text' not in architecture.get('output_modalities', []):
            continue
        endpoints = row.get('endpoints')
        if isinstance(endpoints, list) and '/api/v1/chat/completions' not in endpoints:
            continue
        pricing = row.get('pricing') or {}
        rows.append({
            'id': model, 'name': str(row.get('name') or model), 'kind': 'chat',
            'context': row.get('context_length'),
            'vision': 'image' in architecture.get('input_modalities', []),
            'free': is_free_model(row), 'pricing': {key: rate(pricing.get(key)) for key in PRICE_FIELDS},
        })
    return rows


def endpoint_quotes(model, job):
    if not model_slug(model):
        raise ValueError('请选择目录里的具体模型。')
    path = 'models/' + quote(model, safe='/') + '/endpoints'
    data = get_public(path, job)['data']
    if not isinstance(data, dict) or not isinstance(data.get('endpoints'), list):
        raise ValueError('OpenRouter 未返回供应商报价。')
    rows = []
    for row in data['endpoints']:
        tag = row.get('tag')
        if not isinstance(tag, str) or not PROVIDER_SLUG.fullmatch(tag):
            continue
        pricing = row.get('pricing') or {}
        discount = rate(pricing.get('discount'))
        rows.append({
            'model': model, 'tag': tag, 'name': str(row.get('provider_name') or tag),
            'discount': discount if discount is not None and discount <= 1 else None,
            'pricing': {key: rate(pricing.get(key)) for key in PRICE_FIELDS},
        })
    return rows


def estimate_text(pricing, input_tokens, output_tokens):
    incoming, outgoing = pricing.get('prompt'), pricing.get('completion')
    if incoming is None or outgoing is None:
        return None
    return incoming * input_tokens + outgoing * output_tokens + (pricing.get('request') or 0)


def priced_route(model, selection):
    """Convert the chosen provider's per-token quote to routing price limits."""
    if not isinstance(selection, dict) or selection.get('model') != model:
        return {}
    tag = selection.get('tag')
    pricing = selection.get('pricing')
    if not isinstance(tag, str) or not PROVIDER_SLUG.fullmatch(tag) or not isinstance(pricing, dict):
        raise ValueError('优惠供应商设置无效，请重新选择。')
    rates = {key: rate(pricing.get(key)) for key in PRICE_FIELDS}
    if rates['prompt'] is None or rates['completion'] is None:
        raise ValueError('未取得输入和输出单价，请重新核查报价。')
    limits = {key: float(value * (1_000_000 if key in ('prompt', 'completion') else 1))
              for key, value in rates.items() if value is not None}
    return {'only': [tag], 'max_price': limits}
