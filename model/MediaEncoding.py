"""Explicit H.264 encoding policy; hardware probes run only in render workers."""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
import re
import os
from pathlib import Path
import subprocess
import threading
import time

ENCODERS = (('cpu', 'CPU · H.264（兼容）'), ('nvenc', 'NVIDIA 显卡 · H.264 NVENC'),
            ('qsv', 'Intel 核显 · H.264 QSV'), ('auto', '自动 · NVIDIA → Intel → CPU'),
            ('hybrid', '双显卡混合 · NVIDIA NVENC + Intel QSV'))
EXPORT_QUALITIES = (('high', '高 · 画质优先'), ('medium', '中 · 画质与体积均衡'),
                    ('low', '低 · 体积优先'))
_QUALITY_VALUES = {'cpu': {'high': 20, 'medium': 23, 'low': 27},
                   'nvenc': {'high': 19, 'medium': 23, 'low': 27},
                   'qsv': {'high': 19, 'medium': 23, 'low': 27}}
_PROBES = {}
_LOCK = threading.Lock()
_ENCODER_LOAD_LOCK = threading.Lock()
_ACTIVE_ENCODERS = {'nvenc': 0, 'qsv': 0, 'cpu': 0}
_BATCH_ENCODERS = ContextVar("batch_video_encoder_choices", default=None)
MAX_EXPORT_WORKERS = 64


@lru_cache(maxsize=8)
def filter_file_option(ffmpeg):
    """FFmpeg 9 removed the legacy script option; slash syntax reads a file."""
    result = subprocess.run([ffmpeg, "-version"], capture_output=True, timeout=15,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    text = (result.stdout + result.stderr).decode("utf-8", "replace")
    # Official Windows autobuilds report n9.1-... instead of 9.1;
    # master snapshots report N-... plus their libavcodec version.
    version = re.search(r"ffmpeg version n?(\d+)\.", text, re.IGNORECASE)
    if version:
        return "-/filter_complex" if int(version.group(1)) >= 7 else "-filter_complex_script"
    codec = re.search(r"(?m)^\s*libavcodec\s+(\d+)\s*\.", text)
    if codec:
        return "-/filter_complex" if int(codec.group(1)) >= 61 else "-filter_complex_script"
    help_text = _ffmpeg_full_help(ffmpeg)
    return "-filter_complex_script" if re.search(r"(?m)^\s*-filter_complex_script\b", help_text) else "-/filter_complex"


@lru_cache(maxsize=8)
def _ffmpeg_full_help(ffmpeg):
    result = subprocess.run([ffmpeg, "-hide_banner", "-h", "full"], capture_output=True, timeout=15,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode:
        raise RuntimeError("无法读取 FFmpeg 选项清单，请检查所选编码器。")
    return (result.stdout + result.stderr).decode("utf-8", "replace")


def input_thread_queue_args(ffmpeg):
    """The newer scheduler exposes thread_queue_size for muxers only.

    Keep the original 2-packet cap for versions that support the input form.
    Never move the old input option to an output: that would change muxing,
    not the bounded producer pipe.
    """
    lines = re.findall(r"(?im)^\s*-thread_queue_size\b[^\r\n]*", _ffmpeg_full_help(ffmpeg))
    if any(re.search(r"\bdemuxer\b|\binput\b", line, re.IGNORECASE) for line in lines):
        return ["-thread_queue_size", "2"]
    return []


def normalize_export_settings(settings):
    settings.setdefault('video_encoder', 'auto')
    settings.setdefault('encoder_fallback', True)
    settings.setdefault('export_workers', 1)
    settings.setdefault('export_quality', 'high')
    if settings['video_encoder'] not in {key for key, _ in ENCODERS}:
        raise ValueError('视频编码方式无效。')
    if type(settings['encoder_fallback']) is not bool:
        raise ValueError('编码失败回退选项必须为开关。')
    if type(settings['export_workers']) is not int or not 1 <= settings['export_workers'] <= MAX_EXPORT_WORKERS:
        raise ValueError(f'同时导出数量须为1–{MAX_EXPORT_WORKERS}。')
    quality_label(settings['export_quality'])


def quality_label(quality):
    if not isinstance(quality, str) or quality not in dict(EXPORT_QUALITIES):
        raise ValueError('导出质量须为高、中或低。')
    return dict(EXPORT_QUALITIES)[quality]


def video_encoding_args(encoder, *, preview=False, cache=False, workers=1, quality='high'):
    quality_label(quality)
    if encoder not in _QUALITY_VALUES:
        raise ValueError('未解析的视频编码方式。')
    # Keep the original final-quality defaults. Preview/cache quality is a
    # separate policy; an export preset never reduces an intermediate's quality.
    value = '16' if cache else '25' if preview else str(_QUALITY_VALUES[encoder][quality])
    if encoder == 'cpu':
        args = ['-c:v', 'libx264', '-preset', 'veryfast', '-crf', value]
        if workers > 1:
            args += ['-threads', str(max(1, min(8, (os.cpu_count() or 4)//workers)))]
        return args
    if encoder == 'qsv':
        return ['-c:v', 'h264_qsv', '-preset', 'medium', '-global_quality',
                value]
    return nvenc_video_args(cq=value)


def nvenc_video_args(codec='h264', *, preset='p5', cq=19, rate_args=None):
    encoder = {'h264': 'h264_nvenc', 'hevc': 'hevc_nvenc'}[codec]
    if rate_args is None:
        # CQ and CRF are different controls even when using the same number.
        rate_args = ['-rc', 'vbr', '-cq', str(cq), '-b:v', '0', '-spatial-aq', '1', '-aq-strength', '8']
    return ['-c:v', encoder, '-preset', preset, '-tune', 'hq', *rate_args]


def encoder_label(encoder):
    return {'cpu':'CPU x264', 'nvenc':'NVIDIA NVENC', 'qsv':'Intel QSV'}[encoder]


def video_pixel_format(encoder):
    return 'nv12' if encoder == 'qsv' else 'yuv420p'


def filter_thread_args(workers):
    if workers == 1:
        return []  # Preserve the existing single-export threading policy.
    threads = max(1, min(4, (os.cpu_count() or 4)//workers))
    return ['-filter_threads', str(threads), '-filter_complex_threads', str(threads)]


def hardware_error(error):
    text = str(error).lower()
    return any(part in text for part in ('nvenc', 'nvcuda', 'nvencode', 'no capable devices',
        'openencodesessionex', 'no encode device', 'cannot load cuda', 'cuda_error',
        'qsv', 'mfx', 'libvpl', 'onevpl'))


def _is_canceled(cancel):
    return bool(cancel and (cancel() if callable(cancel) else cancel.is_set()))


def _probe_hardware(ffmpeg, encoder, cancel=None, *, codec='h264'):
    path = Path(ffmpeg).resolve()
    stat = path.stat()
    key = str(path), stat.st_size, stat.st_mtime_ns, encoder, codec
    with _LOCK:
        cached = _PROBES.get(key)
        if cached and time.monotonic()-cached[0] < (300 if cached[1] else 30):
            return cached[1:]
    encoding = nvenc_video_args(codec) if encoder == 'nvenc' and codec != 'h264' else video_encoding_args(encoder)
    args = [str(path), '-nostdin', '-hide_banner', '-loglevel', 'error', '-f', 'lavfi',
            '-i', 'color=c=blue:s=320x240:r=30:d=0.1', '-frames:v', '3', '-an',
            *encoding, '-pix_fmt', video_pixel_format(encoder), '-f', 'null', '-']
    process = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    started = time.monotonic()
    try:
        while True:
            if _is_canceled(cancel):
                raise InterruptedError('已取消硬件编码检测。')
            try:
                stdout, stderr = process.communicate(timeout=.1)
                break
            except subprocess.TimeoutExpired:
                if time.monotonic()-started > 15:
                    raise TimeoutError('显卡编码检测超过15秒。')
    except BaseException:
        process.kill()
        process.communicate(timeout=10)
        raise
    detail = (stderr+stdout).decode('utf-8', 'replace')[-3000:]
    value = process.returncode == 0, detail
    with _LOCK:
        _PROBES[key] = (time.monotonic(), *value)
    return value


def probe_nvenc(ffmpeg, cancel=None, *, codec='h264'):
    return _probe_hardware(ffmpeg, 'nvenc', cancel, codec=codec)


def probe_qsv(ffmpeg, cancel=None):
    return _probe_hardware(ffmpeg, 'qsv', cancel)


def run_nvenc_encode(ffmpeg, encode, *, codec='h264', cancel=None, report=None):
    """Run an unpublished encode or group, restarting it on CPU after a GPU error."""
    if codec is None:
        return encode(False)
    if _is_canceled(cancel):
        raise InterruptedError('已取消视频编码。')
    try:
        available, detail = probe_nvenc(ffmpeg, cancel, codec=codec)
    except InterruptedError:
        raise
    except OSError as error:
        available, detail = False, str(error)
    if available:
        if report:
            report('视频编码：NVIDIA NVENC')
        try:
            return encode(True)
        except RuntimeError as error:
            if not hardware_error(error) or _is_canceled(cancel):
                raise
            detail = str(error)
    if _is_canceled(cancel):
        raise InterruptedError('已取消视频编码。')
    if report:
        reason = next((line for line in detail.splitlines() if hardware_error(line)), detail)
        report('NVENC 视频编码不可用，切换 CPU。' + (f' {reason[:240]}' if reason else ''))
    return encode(False)


class HardwareEncoderUnavailable(RuntimeError):
    """An explicitly requested encoder failed its availability check."""


@contextmanager
def batch_encoder_session():
    """Reuse decisions for each FFmpeg binary and encoding policy in one batch."""
    token = _BATCH_ENCODERS.set({})
    try:
        yield
    finally:
        _BATCH_ENCODERS.reset(token)


@contextmanager
def encoder_slot(encoders):
    """Assign the next whole export to the least occupied compatible encoder."""
    with _ENCODER_LOAD_LOCK:
        encoder = min(encoders, key=_ACTIVE_ENCODERS.__getitem__)
        _ACTIVE_ENCODERS[encoder] += 1
    try:
        yield encoder
    finally:
        with _ENCODER_LOAD_LOCK:
            _ACTIVE_ENCODERS[encoder] -= 1


def resolve_video_encoder(ffmpeg, settings, cancel=None, report=None):
    return resolve_video_encoders(ffmpeg, settings, cancel, report)[0]


def resolve_video_encoders(ffmpeg, settings, cancel=None, report=None):
    normalize_export_settings(settings)
    requested = settings['video_encoder']
    if requested == 'cpu':
        return ('cpu',)
    if cancel and cancel.is_set():
        raise InterruptedError('已取消硬件编码检测。')
    choices = _BATCH_ENCODERS.get()
    fallback = settings['encoder_fallback']
    if choices is None:
        return _select_hardware_encoder(ffmpeg, requested, fallback, cancel, report)
    path = Path(ffmpeg).resolve()
    stat = path.stat()
    key = (os.path.normcase(str(path)), stat.st_size, stat.st_mtime_ns, requested,
           fallback if requested != 'auto' else True)
    if key not in choices:
        try:
            chosen = _select_hardware_encoder(str(path), requested, fallback, cancel, report)
        except HardwareEncoderUnavailable as error:
            choices[key] = (None, str(error))
            raise
        choices[key] = (chosen, '')
    chosen, error = choices[key]
    if error:
        raise HardwareEncoderUnavailable(error)
    return chosen


def _select_hardware_encoder(ffmpeg, requested, fallback, cancel, report):
    failures, available_encoders = [], []
    candidates = ('nvenc', 'qsv') if requested in {'auto', 'hybrid'} else (requested,)
    for encoder in candidates:
        try:
            available, detail = (probe_nvenc if encoder == 'nvenc' else probe_qsv)(ffmpeg, cancel)
        except (OSError, TimeoutError) as error:
            available, detail = False, str(error)
        if available:
            available_encoders.append(encoder)
            if requested != 'hybrid':
                break
            continue
        reason = encoder_label(encoder)+'硬件编码不可用；可能是驱动版本、编码会话或FFmpeg不兼容。'
        if encoder == 'nvenc' and 'required nvenc api version' in detail.lower():
            reason = '当前FFmpeg要求的NVENC API高于显卡驱动支持版本；若要使用NVIDIA需更新驱动，程序不会自动更新驱动。'
        failures.append(reason+'\n'+detail)
    if failures and requested != 'auto' and not fallback:
        raise HardwareEncoderUnavailable('\n'.join(failures))
    if report and failures:
        result = ('本次改用'+encoder_label(available_encoders[0])+'，不回退旧版FFmpeg。'
                  if available_encoders else '本次明确回退CPU。')
        report('\n'.join([*failures, result]))
    if report and len(available_encoders) > 1:
        report('双显卡已就绪：NVIDIA NVENC 与 Intel QSV 按整条成片分配任务。')
    return tuple(available_encoders) or ('cpu',)
