"""Paid, explicit TTS compute node; credentials stay in the existing host service."""
import asyncio
from functools import partial
from pathlib import Path
import re
from uuid import uuid4

from app_plugins.api import NodeDefinition, NodeParameter as P, NodePort
from model.AppDataStorage import application_storage, data_directory, data_io
from model.node_workflow.contracts import ResourceRef
from model.node_workflow.python_values import PythonValue

KIND = 'task_audio_subtitle.generate_speech'
MODELS = {
    'eleven_v4': ('Eleven v4', 10000),
    'eleven_v4_turbo': ('Eleven v4 Turbo', 10000),
    'eleven_v3': ('Eleven v3', 5000),
    'eleven_multilingual_v2': ('Multilingual v2', 10000),
    'eleven_flash_v2_5': ('Flash v2.5', 40000),
    'eleven_turbo_v2_5': ('Turbo v2.5', 40000),
}
V4 = frozenset(('eleven_v4', 'eleven_v4_turbo'))
CLASSIC = frozenset(MODELS) - V4 - {'eleven_v3'}
EDGE_VOICES = {'sk-SK-LukasNeural': '斯洛伐克语 · 男声（Lukas）',
               'sk-SK-ViktoriaNeural': '斯洛伐克语 · 女声（Viktoria）'}
FORMATS = (('mp3_44100_128', 'MP3 · 44.1 kHz / 128 kbps'),
           ('mp3_22050_32', 'MP3 · 22.05 kHz / 32 kbps'),
           ('mp3_44100_192', 'MP3 · 44.1 kHz / 192 kbps（Creator+）'),
           ('wav_24000', 'WAV · 24 kHz'),
           ('wav_44100', 'WAV · 44.1 kHz（Pro+）'))
YES_NO = (('no', '关闭'), ('yes', '开启'))
DICTIONARY_FIELDS = tuple((f'dictionary_{i}', f'dictionary_version_{i}') for i in range(1, 4))


def choice(key, title, default, choices=YES_NO):
    return P(key, title, 'choice', default, choices=choices)


PARAMETERS = (
    choice('provider', '配音服务', 'elevenlabs', (('elevenlabs', 'ElevenLabs'), ('edge', 'Edge TTS'))),
    P('text', '配音文案', 'multiline', required=False),
    P('directory', '保存目录', 'directory_file', required=False),
    P('name', '输出文件名前缀', default='配音'),
    choice('model', 'ElevenLabs 模型', 'eleven_v4', tuple((k, v[0]) for k, v in MODELS.items())),
    P('voice_id', '声音 / Voice ID', required=False),
    choice('format', '输出格式', FORMATS[0][0], FORMATS),
    choice('override', '声音设置', 'no', (('no','沿用声音默认设置'), ('yes','覆盖本次生成'))),
    P('stability', '稳定性', 'number', .5, 0, 1),
    choice('stability_v3', '稳定性', 'natural', (('creative','富有表现力'), ('natural','自然'), ('robust','稳定'))),
    P('similarity', '声音相似度', 'number', .75, 0, 1),
    P('style', '风格夸张', 'number', 0., 0, 1),
    P('speed', '语速', 'number', 1., .7, 1.2),
    choice('speaker_boost', '说话者增强', 'yes'),
    choice('clone_override', '专业克隆声音强度', 'no', (('no','沿用声音设置'), ('yes','覆盖（仅 v4 专业克隆）'))),
    P('clone_strength', '克隆强度', 'number', 0., 0, 1),
    P('language', '语言代码（如 sk、en）', required=False),
    choice('normalization', '文本标准化（数字、日期等）', 'auto', (('auto','自动'), ('on','开启'), ('off','关闭'))),
    P('seed', '随机种子（留空随机）', required=False),
    P('previous_text', '上文（只作衔接参考）', 'multiline', required=False),
    P('next_text', '下文（只作衔接参考）', 'multiline', required=False),
    choice('timestamps', '另存逐词时间戳', 'no'),
    choice('effects', 'ElevenLabs 音效', 'no'),
    P('distance', '距离感', 'number', 0., 0, 1),
    P('pan', '声像（左 −1 / 右 +1）', 'number', 0., -1, 1),
    P('filter_preset_id', '声音滤镜 ID', required=False),
    P('environment_id', '空间混响 ID', required=False),
    P('send_level', '混响量', 'number', .5, 0, 1),
    P('background_noise_id', '背景声 ID', required=False),
    *(P(key, f'发音词典 {i} · {label}', required=False)
      for i, pair in enumerate(DICTIONARY_FIELDS, 1)
      for key, label in zip(pair, ('词典 ID', '版本 ID'))),
    P('edge_voice', 'Edge 声音', default=next(iter(EDGE_VOICES))),
    P('edge_rate', '语速 (%)', 'integer', 0, -50, 100),
    P('edge_pitch', '音高 (Hz)', 'integer', 0, -100, 100),
    P('edge_volume', '音量 (%)', 'integer', 0, -100, 100),
)
DEFAULTS = {p.key: p.default for p in PARAMETERS}
ID = re.compile(r'[A-Za-z0-9_-]{1,100}')
NEURAL = re.compile(r'[a-z]{2,3}(?:-[A-Za-z0-9]{2,12}){1,3}[A-Za-z0-9-]*Neural', re.ASCII)


def _local_options(params):
    base = params['name'].strip() or '配音'
    if (len(base) > 64 or re.search(r'[<>:"/\\|?*\x00-\x1f]', base)
            or base in {'.', '..'} or base.endswith('.')):
        raise ValueError('文件名前缀请填写最多 64 个字符，不要填写路径或扩展路径符号。')
    return base


def _dicts(params):
    result = []
    for dict_key, version_key in DICTIONARY_FIELDS:
        dictionary, version = params[dict_key].strip(), params[version_key].strip()
        if dictionary or version:
            if not ID.fullmatch(dictionary) or not ID.fullmatch(version):
                raise ValueError('发音词典需要同时填写有效的词典 ID 和版本 ID。')
            result.append((dictionary, version))
    return result


def validate_parameters(params):
    _local_options(params)
    if params['provider'] != 'elevenlabs':
        return
    language, seed = params['language'].strip(), params['seed'].strip()
    if params['model'] != 'eleven_multilingual_v2' and language and not re.fullmatch(r'[a-zA-Z]{2}', language):
        raise ValueError('语言代码使用两个字母，例如 sk、en，留空自动识别。')
    if seed and (not re.fullmatch(r'[0-9]{1,10}', seed) or int(seed) > 4294967295):
        raise ValueError('随机种子须为 0–4294967295 的整数，或留空。')
    if params['model'] != 'eleven_v3' and any(len(params[k]) > 2000 for k in ('previous_text','next_text')):
        raise ValueError('上文／下文各最多 2000 字符，未截断。')
    _dicts(params)
    if params['effects'] == 'yes':
        for key in ('filter_preset_id', 'environment_id', 'background_noise_id'):
            if params[key].strip() and not ID.fullmatch(params[key].strip()):
                raise ValueError('音效预设只接受 ElevenLabs 的 ID，不能填写网址。')


def eleven_options(params, text, voice):
    from elevenlabs import PronunciationDictionaryVersionLocator, VoiceSettings
    model = params['model']
    settings, options = {}, {'model_id': model, 'voice_id': voice, 'text': text,
        'output_format': params['format'], 'request_options': {'max_retries': 0, 'timeout_in_seconds': 150}}
    if params['override'] == 'yes':
        if model == 'eleven_v3':
            settings['stability'] = {'creative': 0., 'natural': .5, 'robust': 1.}[params['stability_v3']]
        else:
            settings.update(stability=params['stability'], similarity_boost=params['similarity'])
        if model in CLASSIC:
            settings.update(style=params['style'], speed=params['speed'],
                            use_speaker_boost=params['speaker_boost'] == 'yes')
        if model in V4 and params['clone_override'] == 'yes':
            settings['clone_strength'] = params['clone_strength']
    if settings:
        options['voice_settings'] = VoiceSettings(**settings)
    if model != 'eleven_multilingual_v2' and params['language'].strip():
        options['language_code'] = params['language'].strip().lower()
    if params['normalization'] != 'auto':
        options['apply_text_normalization'] = params['normalization']
    if params['seed'].strip():
        options['seed'] = int(params['seed'])
    if model != 'eleven_v3':
        for key in ('previous_text', 'next_text'):
            if params[key].strip():
                options[key] = params[key]
    locators = _dicts(params)
    if locators:
        options['pronunciation_dictionary_locators'] = [
            PronunciationDictionaryVersionLocator(pronunciation_dictionary_id=key, version_id=version)
            for key, version in locators]
    if params['effects'] == 'yes':
        effects = {key: params[key].strip() for key in ('filter_preset_id','environment_id','background_noise_id')
                   if params[key].strip()}
        effects.update(pan=params['pan'], distance=params['distance'])
        if 'environment_id' in effects:
            effects['send_level'] = params['send_level']
        options['request_options']['additional_body_parameters'] = {'audio_effects': effects}
    return options


def prepare(_task, params, services):
    validate_parameters(params)
    if params['provider'] == 'elevenlabs':
        if not services:
            raise ValueError('请从主程序提交，节点使用共用 ElevenLabs 密钥。')
        return {'binding': services.prepare_elevenlabs()}
    return {}


def generate_elevenlabs(params, text, voice, target, context):
    from model.AudioHelper import _save_audio_with_api_keys
    from model.ElevenLabsService import credentials_for_tts
    from model.ElevenLabsSpeech import timed_response
    options = eleven_options(params, text, voice)
    binding = getattr(context, 'node_prepared', {}).get('binding')
    if not binding:
        raise ValueError('没有主程序 ElevenLabs 会话，请重新提交。')
    keys, config_path = credentials_for_tts(binding)
    last_detail = ''

    def report(message):
        nonlocal last_detail
        if not message.startswith(('错误:', '正在尝试', '音频已保存', '付费备用未动用')):
            last_detail = message
        context.report(message, None)

    def convert(client):
        context.check_canceled()
        if params['timestamps'] == 'yes':
            return timed_response(client.text_to_speech.convert_with_timestamps(**options))
        def chunks():
            for chunk in client.text_to_speech.convert(**options):
                context.check_canceled()
                yield chunk
        return chunks()

    ok = _save_audio_with_api_keys(keys, str(target), convert,
                                api_key_status_config=config_path, progress_callback=report)
    context.check_canceled()
    if not ok:
        raise ValueError('ElevenLabs 未生成音频。' + (last_detail or '请检查声音、模型与配音权限。'))


async def write_edge(params, text, voice, target, context):
    from edge_tts import Communicate
    service = Communicate(text, voice, rate=f"{params['edge_rate']:+d}%",
        pitch=f"{params['edge_pitch']:+d}Hz", volume=f"{params['edge_volume']:+d}%",
        connect_timeout=10, receive_timeout=30)
    with data_io.open(target, 'wb') as stream:
        async for chunk in service.stream():
            context.check_canceled()
            if chunk['type'] == 'audio':
                stream.write(chunk['data'])


def generate_edge(params, text, voice, target, context):
    from model.OfflineMode import require_online
    require_online('Edge TTS 音频生成')
    context.report('Edge TTS：正在生成音频。', None)

    async def write():
        async with asyncio.timeout(150):
            await write_edge(params, text, voice, target, context)
    try:
        asyncio.run(write())
    except Exception as error:
        context.check_canceled()
        if isinstance(error, OSError) and not isinstance(error, TimeoutError):
            raise
        raise ValueError(f'Edge TTS 生成失败（{type(error).__name__}）；请检查网络和声音 ID。') from None


def build(inputs, params, context):
    flags = getattr(context, 'workflow_globals', None)
    if flags is None or flags.is_preview is not False:
        raise ValueError('预览不会联网生成音频。请将「配音结果」接到「数据输出」并正式运行。')
    context.check_canceled()
    validate_parameters(params)
    is_eleven = params['provider'] == 'elevenlabs'
    text = params['text'] if inputs.get('text') is None else inputs['text']
    voice = params['voice_id' if is_eleven else 'edge_voice'] if inputs.get('voice') is None else inputs['voice']
    model = params['model'] if is_eleven else 'edge'
    limit = MODELS[model][1] if is_eleven else 40000
    if not isinstance(text, str) or not text.strip() or '\x00' in text or len(text) > limit:
        raise ValueError(f'配音文案须为非空文本，每次最多 {limit} 字符；未截断、未提交。')
    if not isinstance(voice, str) or not (ID if is_eleven else NEURAL).fullmatch(voice.strip()):
        raise ValueError('请选定声音或输入有效的 Voice ID；不会替换成其他声音。')
    voice = voice.strip()
    config_dir = params['directory'].strip()
    connected = inputs.get('directory')
    if connected is not None:
        root = data_directory(connected.verify().path)
    elif config_dir:
        selected = Path(config_dir).expanduser()
        if not selected.is_absolute() or not selected.is_dir():
            raise ValueError('请重新选择一个已存在的本地保存目录。')
        root = data_directory(selected)
    elif getattr(context, 'task', None):
        root = data_directory(context.task.directory).directory('节点配音')
    else:
        root = application_storage().for_plugin('task_audio_subtitle').directory('节点配音')
    root.ensure()
    suffix = '.wav' if is_eleven and params['format'].startswith('wav_') else '.mp3'
    # Use a unique take per execution, including loop iterations and concurrent jobs.
    name = _local_options(params) + '-' + uuid4().hex[:16] + suffix
    with data_io.TemporaryDirectory(prefix='.tts-', dir=str(root.path)) as stage:
        temporary = Path(stage) / name
        generator = generate_elevenlabs if is_eleven else generate_edge
        generator(params, text, voice, temporary, context)
        context.check_canceled()
        if not temporary.is_file() or not temporary.stat().st_size:
            raise ValueError('配音服务没有返回有效的音频文件。')
        target = root.file(name).path
        data_io.replace(temporary, target)
        for artifact in sorted(Path(stage).iterdir(), key=lambda item: item.suffix == '.json'):
            if artifact.name.startswith(temporary.stem+'[动态') and artifact.suffix in {'.srt', '.json'}:
                # Keep useful speech if only optional sidecar promotion fails.
                try:
                    data_io.replace(artifact, root.file(artifact.name).path)
                except OSError:
                    context.report('音频已保存，但未能归档部分时间戳；不会重新生成。', None)
                    break
    audio = ResourceRef.capture(target, 'audio')
    context.report('配音已保存：' + audio.path, None)
    return {'audio': audio, 'path': audio.path, 'result': PythonValue.capture(audio.path)}


def inspector(context, params, changed, parent):
    from .speech_workflow_ui import SpeechInspector
    return SpeechInspector(context, params, changed, parent)


def register_speech_node(context):
    context.register_node(NodeDefinition(KIND, '音频生成 · 文字转语音',
        inputs=(NodePort.bound('text', '配音文案', 'text'),
                NodePort.bound('voice', '声音 ID', 'text', 'voice_id', 'edge_voice'),
                NodePort.bound('directory', '保存目录', 'directory')),
        outputs=(NodePort('audio', '生成音频', 'audio'), NodePort('path', '音频文件路径', 'text'),
                 NodePort('result', '配音结果 · 接数据输出', 'data')),
        parameters=PARAMETERS, prepare=prepare, build=build, validate_parameters=validate_parameters,
        inspector_factory=partial(inspector, context), category='音频', execution='compute',
        keywords=('配音', 'ELE', 'Edge', 'TTS', 'ElevenLabs', '语音'),
        description='复用现有 ElevenLabs 密钥和 Edge TTS。正式执行才发送文案，ElevenLabs 可能消耗额度；'
                    '预览不联网。已接线的输入只用上游值；断开后可继续使用原面板设置。'
                    '输出音频资源与实际路径，不覆盖旧成品。'))
