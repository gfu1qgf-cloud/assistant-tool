"""Catalog-driven estimates, never an assertion about a final provider charge."""
import re
import time
from decimal import Decimal, InvalidOperation, ROUND_CEILING

MODEL = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._:/+-]{0,180}$')
SIZE = re.compile(r'^(\d{2,5})x(\d{2,5})$')
SECOND = re.compile(r'^(duration_seconds|cents_per_video_output_second|cents_per_second_output)(?:_(with_audio|without_audio))?(?:_(360p|480p|720p|768p|1080p|1k|2k|4k))?$')
TOKEN = re.compile(r'^video_tokens(?:_(360p|480p|720p|768p|1080p|2k|4k))?(?:_(without_audio|with_video_input))?$')
TERMINAL = {'completed','failed','cancelled','expired'}
RESOLUTION_HEIGHTS = {'360p': 360, '480p': 480, '720p': 720, '768p': 768,
                      '1080p': 1080, '1K': 1024, '2K': 1440, '4K': 2160}


def money(value):
    if isinstance(value,bool):raise ValueError('金额格式无效。')
    try:result=Decimal(str(value))
    except (InvalidOperation,ValueError):raise ValueError('金额格式无效。') from None
    if not result.is_finite() or result<0 or result>Decimal('1e9'):raise ValueError('金额范围无效。')
    return result


def usd(value):
    if value is None:return '未提供'
    value=Decimal(str(value))
    if value and abs(value)<Decimal('0.000001'):return '< US$0.000001'
    text=format(value,',.6f').rstrip('0').rstrip('.')
    whole,_,fraction=text.partition('.')
    return 'US$'+whole+'.'+fraction.ljust(2,'0')


def normalize_catalog(data):
    rows=data.get('data') if isinstance(data,dict) else None
    if not isinstance(rows,list) or len(rows)>1000:raise ValueError('视频模型目录格式无效。')
    result=[];seen=set()
    for raw in rows:
        if not isinstance(raw,dict):continue
        identifier=raw.get('id','')
        if not isinstance(identifier,str) or not MODEL.fullmatch(identifier) or '..' in identifier or '//' in identifier or identifier.startswith('openrouter/') or identifier in seen:continue
        seen.add(identifier)
        def strings(key,pattern):
            values=raw.get(key) or []
            return list(dict.fromkeys(v for v in values if isinstance(v,str) and re.fullmatch(pattern,v)))[:100] if isinstance(values,list) else []
        durations=raw.get('supported_durations') or []
        skus=raw.get('pricing_skus') or {}
        if not isinstance(skus,dict) or len(skus)>200:skus={}
        clean={}
        for key,value in skus.items():
            if not isinstance(key,str) or not re.fullmatch(r'[a-z0-9_]{1,120}',key):continue
            try:clean[key]=str(money(value))
            except ValueError:clean[key]=None
        result.append(dict(id=identifier,name=str(raw.get('name') or identifier)[:180],
            description=str(raw.get('description') or '')[:3000],
            durations=sorted({v for v in durations if type(v) is int and 1<=v<=120}) if isinstance(durations,list) else [],
            resolutions=strings('supported_resolutions',r'(?:360|480|720|768|1080)p|[124]K'),
            aspects=strings('supported_aspect_ratios',r'\d{1,2}:\d{1,2}'),
            sizes=strings('supported_sizes',r'\d{2,5}x\d{2,5}'),
            frames=strings('supported_frame_images',r'first_frame|last_frame'),
            audio=raw.get('generate_audio') if type(raw.get('generate_audio')) is bool else None,
            skus=clean,fetched_at=time.time()))
    if not result:raise ValueError('目录没有有效的视频模型。')
    return result


def unit_entry(sku,value):
    if value is None:return sku+'：价格无效，不能用于估算'
    second=SECOND.fullmatch(sku)
    if second:
        prefix,audio,res=second.groups()
        rate=money(value)/(100 if prefix.startswith('cents_') else 1)
        title=' / '.join(part for part in (res,{'with_audio':'有声','without_audio':'无声'}.get(audio)) if part) or '通用'
        return title+'：'+usd(rate)+'/秒'
    token=TOKEN.fullmatch(sku)
    if token:
        res,mode=token.groups()
        title=' / '.join(part for part in (res,{'without_audio':'无声','with_video_input':'有视频参考输入'}.get(mode)) if part) or '通用'
        return title+'：'+usd(money(value)*1000000)+'/百万视频Token'
    if sku in ('cents_per_image_input','reference_images','reference_input_images'):
        return '输入图片：'+usd(money(value)/(100 if sku.startswith('cents_') else 1))+'/张（'+sku+'）'
    return sku+'：'+str(value)+'（专用计价条件，暂不用于自动估算）'


def price_summary(model):
    seconds=[];tokens=[]
    for sku,value in model['skus'].items():
        if value is None:continue
        second=SECOND.fullmatch(sku)
        if second:seconds.append(money(value)/(100 if second[1].startswith('cents_') else 1))
        elif (match:=TOKEN.fullmatch(sku)) and match[2]!='with_video_input':tokens.append(money(value)*1000000)
    values,unit=(seconds,'/秒') if seconds else (tokens,'/百万视频Token')
    if not values:return '专用计价 / 见明细' if model['skus'] else '未公布价格'
    low,high=min(values),max(values)
    return usd(low)+(('–'+usd(high)) if high!=low else '')+unit+'（随参数）'+('，图片另计' if any(key in model['skus'] for key in ('cents_per_image_input','reference_images','reference_input_images')) else '')


def token_model(model):return any(TOKEN.fullmatch(key) for key in model['skus'])


def _closest_aspect(value, choices):
    if value <= 0:
        return None
    matches = ((abs(_aspect(choice) / value - 1), choice) for choice in choices)
    distance, choice = min(matches, default=(1, None))
    return choice if distance < .05 else None


def _aspect(value):
    match = re.fullmatch(r'(\d+)[x:](\d+)', value or '')
    if not match:
        return 0
    width, height = map(int, match.groups())
    return width / height if width and height else 0


def comparable_price(model, params, frames=()):
    """Convert equivalent size choices, preserving time, audio and input frames."""
    params = dict(params)
    try:
        size = params.get('size')
        uses_pixels = token_model(model)
        if uses_pixels and not size:
            short_side = RESOLUTION_HEIGHTS.get(params.get('resolution'))
            same_resolution = [candidate for candidate in model['sizes']
                               if min(map(int, candidate.split('x'))) == short_side]
            params['size'] = _closest_aspect(_aspect(params.get('aspect_ratio')), same_resolution)
            if not params['size']:
                raise ValueError('没有与本次分辨率和画幅对应的像素尺寸。')
        elif not uses_pixels and size:
            ratio = _aspect(size)
            if not ratio:
                raise ValueError('当前像素尺寸无效。')
            short_side = min(map(int, size.split('x')))
            params['resolution'] = next((label for label in model['resolutions']
                                         if RESOLUTION_HEIGHTS.get(label) == short_side), '')
            params['aspect_ratio'] = _closest_aspect(ratio, model['aspects'])
        return money(estimate(model, params, frames)['total']), ''
    except ValueError as error:
        return None, str(error)


def estimate(model,params,frame_types=()):
    duration=params.get('duration')
    if type(duration) is not int or duration not in model['durations']:raise ValueError('该模型没有公布可用时长，或当前时长不受支持。')
    if any(kind not in model['frames'] for kind in frame_types):raise ValueError('此模型不支持所选首帧/尾帧，请先移除对应图片。')
    if len(frame_types)!=len(set(frame_types)) or any(kind not in {'first_frame','last_frame'} for kind in frame_types):raise ValueError('图片帧设置无效。')
    audio=params.get('generate_audio')
    if type(audio) is not bool:raise ValueError('请明确选择是否生成声音。')
    if audio and model.get('audio') is not True:
        raise ValueError('最新目录未确认该模型支持生成声音，未提交。请选择支持声音的模型。')
    skus=model['skus']
    if not skus or any(value is None for value in skus.values()):raise ValueError('价格缺失或无效，不能可靠估算，已阻止提交。')
    # These SKUs require extra workflow/threshold semantics not supplied by the
    # catalog. Showing their raw rates is safer than inventing a cheap estimate.
    recognized=lambda key: SECOND.fullmatch(key) or TOKEN.fullmatch(key) or key in {'cents_per_image_input','reference_images','reference_input_images'} or key.startswith('cents_per_second_video_continuation')
    if any(not recognized(key) for key in skus):raise ValueError('该模型有尚未核实的专用计价条件；请查看价格明细，暂不提交。')
    token=token_model(model)
    if token:
        if not re.fullmatch(r'bytedance/seedance-2\.(?:0(?:-fast|-mini)?|5(?:-flash)?)',model['id']):raise ValueError('此模型的视频Token计算方式尚未核实。')
        size=params.get('size','')
        if size not in model['sizes'] or not SIZE.fullmatch(size):raise ValueError('请选择目录公布的具体像素尺寸。')
        width,height=map(int,SIZE.fullmatch(size).groups())
        short=min(width,height);res='4k' if short>=2160 else '1080p' if short>=1080 else ''
        specific='video_tokens_'+res if res else 'video_tokens'
        candidates=[specific+'_without_audio',specific] if not audio else [specific]
        if specific not in skus and specific+'_without_audio' not in skus:
            # Never substitute a low-resolution rate for a resolution-specific
            # tier advertised under a different mode.
            candidates=['video_tokens_without_audio','video_tokens'] if not audio else ['video_tokens']
        sku=next((key for key in candidates if key in skus),None)
        if not sku:raise ValueError('没有匹配声音/尺寸的价格，已阻止提交。')
        units=(Decimal(width)*height*duration*24/1024).to_integral_value(rounding=ROUND_CEILING)
        rate=money(skus[sku]);total=units*rate
        formula=f'{width}×{height} × 24帧/秒 × {duration}秒 ÷ 1024 ≈ {units}视频Token × {usd(rate)}/Token'
    else:
        resolution=params.get('resolution','')
        if resolution not in model['resolutions'] or params.get('aspect_ratio') not in model['aspects']:raise ValueError('请选择模型支持的分辨率与画幅。')
        res=resolution.lower();mode='with_audio' if audio else 'without_audio'
        candidates=[]
        for prefix in ('duration_seconds','cents_per_video_output_second','cents_per_second_output'):
            candidates += [f'{prefix}_{mode}_{res}',f'{prefix}_{res}']
        # An explicitly priced resolution must not fall through to a base rate.
        has_resolution=any((match:=SECOND.fullmatch(key)) and match[3]==res for key in skus)
        if not has_resolution:
            for prefix in ('duration_seconds','cents_per_video_output_second','cents_per_second_output'):
                candidates += [f'{prefix}_{mode}',prefix]
        sku=next((key for key in candidates if key in skus),None)
        if not sku:raise ValueError('没有匹配声音/分辨率的单价，已阻止提交。')
        rate=money(skus[sku])/(100 if sku.startswith('cents_') else 1)
        total=rate*duration;units=Decimal(duration)
        formula=usd(rate)+'/秒 × '+str(duration)+'秒'
    fees=[]
    if frame_types:
        for key in ('cents_per_image_input','reference_images','reference_input_images'):
            if key in skus:
                fee=money(skus[key])/(100 if key.startswith('cents_') else 1)
                total+=fee*len(frame_types);fees.append(usd(fee)+'/张 × '+str(len(frame_types))+'张')
    return dict(total=str(total),rate=str(rate),sku=sku,units=str(units),
        formula=formula+(' + '+' + '.join(fees) if fees else ''),fetched_at=model['fetched_at'],
        note='按目录当前选定服务端的价格估算；路由、实际输出与计价更新可能影响最终费用，以接口账单为准。')


def build_body(model,params,prompt,frames):
    text=prompt.strip()
    if not text or len(text)>16000:raise ValueError('请输入1–16000字符的视频描述。')
    estimate(model,params,frames.keys())
    body=dict(model=model['id'],prompt=text,duration=params['duration'],generate_audio=params['generate_audio'])
    if token_model(model):body['size']=params['size']
    else:body.update(resolution=params['resolution'],aspect_ratio=params['aspect_ratio'])
    if frames:
        body['frame_images']=[dict(type='image_url',image_url={'url':value},frame_type=kind) for kind,value in frames.items()]
    return body
