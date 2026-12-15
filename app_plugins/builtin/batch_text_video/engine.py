"""One composition pipeline; preparation and final encoding can be scheduled separately."""
from model.AppDataStorage import data_directory, data_file, data_io
from contextlib import contextmanager, ExitStack
import copy
from functools import lru_cache
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

from .layout import render_overlay
from .layers import ImageCache
from .store import file_identity
from app_paths import APP_ROOT
from .adaptation import adaptation_plan, base_filter, prepare_cycle, source_fps, target_duration
from .mixing import audio_graph
from .effects import blur_filter
from .audio_sources import resolve_voice

VIDEO_SUFFIXES = frozenset({".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v", ".mts"})
AUDIO_SUFFIXES = frozenset({".mp3", ".wav", ".flac", ".aac", ".m4a", ".ogg", ".opus", ".wma"})
_LAYER_CACHE = threading.local()


def _compact_video_overlay(image):
    width, height = image.width(), image.height()
    if width < 2 or height < 2 or width % 2 or height % 2:
        return image, 0, 0
    if image.pixelColor(0, 0).alpha() and image.pixelColor(width-1, height-1).alpha():
        return image, 0, 0  # Full-canvas tint or opacity.
    from .watermark_render import alpha_bounds
    bounds = alpha_bounds(image)
    if bounds.isEmpty():
        # Keep the overlay's RGBA format negotiation, with only one 4:2:0 cell.
        return image.copy(0, 0, 2, 2), 0, 0
    # Align the origin and edge to the chroma grid and include a clear border.
    left = max(0, bounds.left()//2*2 - 4)
    top = max(0, bounds.top()//2*2 - 4)
    right = min(width, (bounds.right()+2)//2*2 + 4)
    bottom = min(height, (bounds.bottom()+2)//2*2 + 4)
    if (right-left)*(bottom-top)*8 >= width*height*7:
        return image, 0, 0
    return image.copy(left, top, right-left, bottom-top), left, top


def _background_decoder_args(video, width, height, parallelism):
    if parallelism < 8 or not video or video.get('codec_name') != 'h264':
        return []
    # The original and cached crossfade are separate H.264 inputs. Keep each
    # decoder small when many 1080p-class jobs share the filter/encoder CPUs.
    pixels = (video.get('width') or 0)*(video.get('height') or 0)
    if not 0 < pixels <= 1920*1080 or width*height > 1920*1080:
        return []
    return ['-threads:v', str(max(1, min(2, (os.cpu_count() or 2)//parallelism)))]


class Cancelled(Exception):
    pass


def resolve_tools(configured=""):
    ffmpeg = str(configured or "").strip()
    if ffmpeg:
        if Path(ffmpeg).suffix.casefold() == ".sha":
            raise ValueError("本插件使用标准FFmpeg，请选择ffmpeg.exe，或留空使用随程序提供的版本。")
        ffmpeg = ffmpeg if Path(ffmpeg).is_file() else shutil.which(ffmpeg)
    else:
        roots = [APP_ROOT, Path(getattr(sys, "_MEIPASS", APP_ROOT / "_internal"))]
        ffmpeg = next((str(root / "runtime" / "ffmpeg" / "ffmpeg.exe") for root in roots
                       if (root / "runtime" / "ffmpeg" / "ffmpeg.exe").is_file()), None)
        ffmpeg = ffmpeg or shutil.which("ffmpeg")
    if not ffmpeg:
        raise FileNotFoundError("找不到FFmpeg，请在本插件参数中指定。")
    sibling = Path(ffmpeg).with_name("ffprobe.exe" if os.name == "nt" else "ffprobe")
    ffprobe = str(sibling) if sibling.is_file() else shutil.which("ffprobe")
    if not ffprobe:
        raise FileNotFoundError("找不到FFprobe，请放到FFmpeg同目录或PATH中。")
    return str(ffmpeg), str(ffprobe)


def _run(args, cancel=None, progress=None, duration=0, timeout=3600, *, cwd=None):
    from .matting_live import Inputs
    with Inputs(args, cancel=cancel, progress=progress) as inputs:
        return _run_inputs(inputs, cancel, progress, duration, timeout, cwd=cwd)


def stable_video_inputs(args):
    """Keep one composition clock when decoded frame colour tags change.

    FFmpeg otherwise rebuilds the entire shared graph: STARTPTS, concat,
    generated canvases and animations restart while demux timestamps continue.
    Apply only to video streams; audio format changes retain normal handling.
    Inputs remain native and no frames are dropped or pre-transcoded.
    """
    if not any(value in args for value in ('-filter_complex', '-filter_complex_script', '-/filter_complex', '-vf', '-filter:v')):
        return args
    stable = []
    for value in args:
        if value == '-i':
            stable += ['-reinit_filter:v', '0']
        stable.append(value)
    return stable


def _run_inputs(inputs, cancel=None, progress=None, duration=0, timeout=3600, *, cwd=None):
    args = inputs.args
    from model.MediaStorage import require_media_output
    from model.AppDataStorage import application_storage
    output = Path(args[-1]) if args and str(args[-1]).lower().endswith(('.mp4','.mkv','.mov','.webm','.flac','.wav','.mp3','.m4a','.ogg')) else None
    if output is not None and cwd is not None and not output.is_absolute():
        output = Path(cwd) / output
    if output is not None: require_media_output(output)
    if cancel and cancel.is_set():
        raise Cancelled("已取消。")
    with data_io.TemporaryDirectory(prefix="text-video-log-") as directory:
        path = Path(directory) / "ffmpeg.log"
        # Independent handles: reading progress must not move FFmpeg's write offset.
        with data_file(path).open("wb") as writer, data_file(path).open("rb") as log:
            if cwd is not None:
                args = list(args)
                for index, value in enumerate(args[:-1]):
                    if (value == '-i' and args[max(0, index-2):index] != ['-f', 'lavfi']
                            and not str(args[index+1]).startswith('\\\\.\\pipe\\')):
                        args[index+1] = str(Path(args[index+1]).resolve())
            process = subprocess.Popen(stable_video_inputs(args), stdin=subprocess.DEVNULL, stdout=writer, stderr=writer, cwd=cwd,
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            started = time.monotonic()
            from .encoding_watchdog import EncodingWatchdog
            watchdog = EncodingWatchdog() if duration and '-progress' in args else None
            last_percent = None
            idle_bucket = 0
            try:
                while process.poll() is None:
                    inputs.check()
                    if path.stat().st_size > 4 * 1024 * 1024:
                        raise RuntimeError('媒体日志超过4 MB，已停止处理。')
                    if application_storage().protected: application_storage().check(path, write=True)
                    if output is not None: require_media_output(output)
                    if cancel and cancel.is_set():
                        raise Cancelled("已取消；本次未消耗音乐轮换进度。")
                    if time.monotonic() - started > timeout:
                        raise TimeoutError("媒体处理超时。")
                    if watchdog is not None:
                        now = time.monotonic()
                        elapsed = watchdog.observe(log.read().decode('utf-8', 'replace'), now)
                        idle = int((now - watchdog.last_advance) // 15) if watchdog.last_advance is not None else 0
                        if idle != idle_bucket:
                            from .render_progress import stage
                            stage(progress, f'编码等待：{idle*15}秒未推进' if idle else '编码中')
                            idle_bucket = idle
                        percent = min(99, int(elapsed / 1e6 / duration * 100))
                        if progress and percent != last_percent:
                            progress(percent)
                            last_percent = percent
                    # Wake as soon as FFmpeg exits while keeping the existing
                    # cancellation, storage and progress polling interval.
                    try:
                        process.wait(timeout=0.1)
                    except subprocess.TimeoutExpired:
                        pass
            except BaseException:
                process.kill()
                process.wait(timeout=10)
                raise
            if path.stat().st_size > 4 * 1024 * 1024:
                raise RuntimeError("媒体日志异常过大，停止处理，未忽略检测结果。")
            log.seek(0)
            text = log.read().decode("utf-8", "replace")
    if process.returncode:
        raise RuntimeError("FFmpeg处理失败：" + text[-2000:])
    if cancel and cancel.is_set():
        raise Cancelled("已取消。")
    return text


@lru_cache(maxsize=8)
def filter_file_option(ffmpeg):
    """FFmpeg 9 removed the legacy script option; slash syntax reads a file."""
    result = subprocess.run([ffmpeg, "-version"], capture_output=True, timeout=15,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    text = (result.stdout + result.stderr).decode("utf-8", "replace")
    version = re.search(r"ffmpeg version (\d+)", text)
    return "-/filter_complex" if version and int(version.group(1)) >= 7 else "-filter_complex_script"


def _probe_media(path, ffprobe):
    result = subprocess.run([ffprobe, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
                            capture_output=True, timeout=30,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode:
        raise ValueError("无法读取媒体：" + Path(path).name)
    return result.stdout


def probe(path, ffprobe, audio_only=False):
    from .probe_metadata import read_probe
    data = json.loads(read_probe(path, ffprobe, _probe_media))
    stream = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), None)
    duration_stream = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), None) if audio_only else stream
    raw_duration = (duration_stream or {}).get("duration") or data.get("format", {}).get("duration")
    duration = float(raw_duration or 0)
    if not math.isfinite(duration) or not 0 < duration <= 24 * 3600:
        raise ValueError("媒体时长无效：" + Path(path).name)
    return {"duration": duration, "video": stream,
            "audio": any(s.get("codec_type") == "audio" for s in data.get("streams", []))}


def output_size(settings, media=None):
    from .canvas_settings import output_size as canvas_size
    return canvas_size(settings, media)


def output_folder(job, settings):
    """No source is valid; no destination must never silently mean the working directory."""
    from .export_destination import folder
    return folder(job, settings)


def audible_ranges(text, duration):
    quiet, start = [], None
    for event, raw in re.findall(r"silence_(start|end):\s*(-?[\d.]+)", text):
        value = max(0, min(duration, float(raw)))
        if event == "start":
            start = value
        elif start is not None:
            quiet.append((start, max(start, value)))
            start = None
    if start is not None:
        quiet.append((start, duration))
    # Keep a short transition cushion rather than cutting into music attacks.
    result, cursor = [], 0.0
    for start, end in quiet:
        keep_until = min(duration, start + 0.04) if start > 0 else 0
        if keep_until - cursor > 0.04:
            result.append((cursor, keep_until))
        cursor = max(cursor, end - 0.04 if end < duration else duration)
    if duration - cursor > 0.04:
        result.append((cursor, duration))
    return result


def clean_music(path, settings, cache, ffmpeg, ffprobe, cancel=None):
    path = Path(path)
    from .music_preparation import music_key
    key = music_key(path, settings)
    cache = Path(cache)
    data_directory(cache).ensure(parents=True, exist_ok=True)
    cleaned, metadata = cache / (key + ".flac"), cache / (key + ".json")
    from model.MediaCacheLeases import media_cache_build
    try:
        with media_cache_build(cleaned, cancel):
            result = _clean_music_cached(path, settings, cache, ffmpeg, ffprobe, cancel, cleaned, metadata, key)
            if music_key(path, settings) != key:
                raise ValueError('音乐准备期间原文件发生变化，请重新提交：' + path.name)
            return result
    except InterruptedError as error:
        raise Cancelled(str(error)) from error


def _clean_music_cached(path, settings, cache, ffmpeg, ffprobe, cancel, cleaned, metadata, key):
    if cancel and cancel.is_set():
        raise Cancelled('已取消音乐准备。')
    from .music_analysis import from_index
    index = cache / (key + '.index.json')
    if index.is_file():
        try:
            return from_index(path, key, data_file(index).read_json())
        except (OSError, ValueError, KeyError, TypeError):
            pass
    if metadata.is_file():
        try:
            cached = json.loads(data_file(metadata).read_text("utf-8"))
            cached_duration = float(cached["duration"])
            if math.isfinite(cached_duration) and 0.5 <= cached_duration <= 24 * 3600:
                if cached.get('direct') is True:
                    return path, cached_duration, key
                if settings['skip_silence'] and cleaned.is_file() and cleaned.stat().st_size > 0:
                    os.utime(cleaned, None)
                    return cleaned, cached_duration, key
        except (OSError, ValueError, KeyError, TypeError):
            pass  # Rebuild a damaged generated cache; never discard the source music.
    from .music_preparation import processing_slot
    with processing_slot(cancel):
        return _build_music_cache(path, settings, cache, ffmpeg, ffprobe, cancel, cleaned, metadata, key)


def _build_music_cache(path, settings, cache, ffmpeg, ffprobe, cancel, cleaned, metadata, key):
    info = probe(path, ffprobe, audio_only=True)
    if not info['audio']:
        raise ValueError('音乐文件没有音轨：' + path.name)
    duration = info['duration']
    if settings["skip_silence"]:
        text = _run([ffmpeg, "-nostdin", "-hide_banner", "-nostats", "-i", str(path), "-vn", "-af",
                     f"silencedetect=noise={float(settings['silence_db'])}dB:d={float(settings['silence_seconds'])}",
                     "-f", "null", "-"], cancel, timeout=900)
        ranges = audible_ranges(text, duration)
    else:
        ranges = [(0, duration)]
    audible = sum(end - start for start, end in ranges)
    if audible < 0.5:
        raise ValueError("音乐没有足够的非静音内容：" + path.name)
    if ranges == [(0, duration)]:
        # FFmpeg can mix MP3/AAC/WAV/FLAC directly. Do not decode and rewrite
        # an entire track unless silence actually needs to be cut out.
        data_file(metadata).write_text(json.dumps({'duration': duration, 'direct': True}), 'utf-8')
        return path, duration, key
    from .music_analysis import from_index
    value = {'version': 1, 'source_duration': duration, 'ranges': ranges}
    # Separate from legacy FLAC metadata so size-limited audio pruning never
    # deletes the inexpensive scan result and forces a whole-library rescan.
    data_file(cache / (key + '.index.json')).write_json(value)
    return from_index(path, key, value)


def _materialize_music_cycle(path, ranges, cache, ffmpeg, ffprobe, cancel, cleaned, metadata, key):
    """Compatibility fallback only for more than 64 cuts/repeats in one output."""
    with data_io.TemporaryDirectory(dir=cache, prefix="prepare-") as folder:
        folder = Path(folder)
        from .music_inputs import append_pieces
        chunks = []
        for group in range(0, len(ranges), 32):
            graph = []
            args = [ffmpeg, '-y', '-nostdin', '-hide_banner', '-loglevel', 'error',
                    '-filter_complex_threads', '1']
            append_pieces(args, graph, path, ranges[group:group+32], 0, 'out')
            script = folder / 'audio.filter'
            data_file(script).write_text(';\n'.join(graph), 'utf-8')
            chunk = folder / f'part-{len(chunks)}.flac'
            _run(args + [filter_file_option(ffmpeg), str(script), '-map', '[out]',
                         '-c:a', 'flac', str(chunk)], cancel, timeout=900)
            chunks.append(chunk)
        temporary = folder / "clean.flac"
        if len(chunks) == 1:
            data_io.replace(chunks[0], temporary)
        else:
            listing = folder / 'cycle.ffconcat'
            # Only our own simple relative filenames enter the concat script.
            data_file(listing).write_text('ffconcat version 1.0\n' +
                ''.join(f"file '{chunk.name}'\n" for chunk in chunks), 'utf-8')
            _run([ffmpeg, '-y', '-nostdin', '-hide_banner', '-loglevel', 'error',
                  '-f', 'concat', '-safe', '1', '-i', str(listing), '-c:a', 'flac', str(temporary)], cancel, timeout=900)
        actual = probe(temporary, ffprobe)["duration"]
        data_io.replace(temporary, cleaned)
        data_file(metadata).write_text(json.dumps({"duration": actual, 'direct': False}), "utf-8")
    # The export's lease trims generated cache after all readers release it.
    return cleaned, actual, key


def choose_music(state, duration, cache, ffmpeg, ffprobe, cancel, report):
    if not state["settings"].get("music_enabled", True):
        return None
    from .custom_pools import music_source
    from .shared_music import is_shared
    items, next_id, pool = music_source(state)
    if not items:
        return None
    start = next((i for i, item in enumerate(items) if item["id"] == next_id), 0)
    for offset in range(len(items)):
        item = items[(start + offset) % len(items)]
        try:
            report("检查音乐：" + Path(item["path"]).name)
            from .music_preparation import current_music_session
            session = current_music_session()
            if session is None:
                analysis = clean_music(item["path"], state["settings"], cache, ffmpeg, ffprobe, cancel)
            else:
                analysis = session.get(item['path'], state['settings'], cache,
                                               ffmpeg, ffprobe, cancel, report)
            path, total, key = analysis
            cursor = float(item.get("cursor") or 0) % total if item.get("audio_key") == key else 0
            if '_assigned_music_start' in state:
                cursor = float(state['_assigned_music_start']) % total
            return {"id": item["id"], "path": str(path), "start": cursor, "pool_id": pool["id"] if pool else "",
                    **({'shared_revision':pool['revision']} if pool and is_shared(pool['id']) else {}),
                    "cursor": (cursor + duration) % total, "audio_key": key,
                    "name": Path(item["path"]).name, "duration": total,
                    'source_ranges': getattr(analysis, 'ranges', ()),
                    'generated': file_identity(path) != file_identity(item['path'])}
        except Cancelled:
            raise
        except (OSError, ValueError, RuntimeError) as error:
            report("跳过不可用音乐：" + str(error))
    raise ValueError("音乐列表没有可用的非静音音频，请检查音乐或静音阈值。")


def source_paths(state):
    """Protect registered source media even when it has not been paired yet."""
    inputs = list(state.get('backgrounds', []))
    for job in state.get('jobs',[]):
        assigned=job.get('render_assignment') or {}
        inputs.extend((assigned.get('background'),assigned.get('voice')))
        inputs.extend(v['value'] for v in assigned.get('sources',{}).values() if v.get('field') in {'path','caption_file'})
        inputs.extend(assigned.get('cursor_sources',{}).values())
        music=assigned.get('music') or job.get('shared_music_assignment')
        if music:inputs.append(music['item'].get('path'))
    inputs.extend(item['path'] for pool in state.get('shared_music_pools',[]) for item in pool['items'])
    for key in ('jobs', 'copy_pool', 'music', 'image_pool'):
        for item in state.get(key, []):
            inputs.extend(item.get(field) for field in (
                'path', 'voice_path', 'task_voice_path', 'task_subtitle_path', 'subtitle_path', 'srt_path'))
    inputs.extend(item['path'] for pool in state.get('resource_pools', []) for item in pool['items'])
    from .components import walk_components
    from .chroma_key import active_mask
    for layer in walk_components(state.get('settings', {}).get('layers', [])):
        binding = layer.get('_matting_binding')
        if binding:
            from .matting_assets import record_files
            inputs.extend(record_files(binding))
        inputs.extend(layer.get(key) for key in ('path', 'source_file', 'caption_file','caption_cursor_image'))
        if layer.get('kind') == 'image' and active_mask(layer):
            inputs.append(active_mask(layer))
        inputs.extend(item.get('path') for item in layer.get('sequence_items', []))
        inputs.extend(item.get('path') for item in layer.get('caption_cursor_items', []))
        for entry in layer.get('caption_variants',[]):
            style=entry['settings'];inputs.append(style.get('caption_cursor_image'))
            inputs.extend(item.get('path') for item in style.get('caption_cursor_items',[]))
    return [path for path in inputs if path]


def safe_output(folder, name, inputs, *, input_identities=None):
    from .source_identities import source_identities
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(name)).strip(" .")
    if not name:
        raise ValueError("输出文件名为空。")
    if name.lower().endswith(".mp4"):
        name = name[:-4]
    if name.split(".", 1)[0].upper() in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}:
        name = "_" + name
    result = Path(folder).resolve() / (name + ".mp4")
    identities = (input_identities if input_identities is not None else
                  source_identities(inputs, identify=file_identity))
    if file_identity(result) in identities:
        raise ValueError("输出会覆盖源文件，已阻止。请另选目录或文件名。")
    return result


@contextmanager
def _prepare_static_text(job, state, directory, cancel=None, progress=None, report=None, preview=False, *, node_effects=None, preview_limit=None, reserve_assignment=None):
    started = time.monotonic()
    if preview_limit is not None and (not preview or isinstance(preview_limit, bool) or
            not isinstance(preview_limit, (int, float)) or not math.isfinite(preview_limit) or
            not 0 < preview_limit <= 86400):
        raise ValueError('预览时长限制只用于播放预览，须为0–86400秒之间的正数；不会截短正式导出。')
    if cancel and cancel.is_set():
        raise Cancelled("已取消。")
    from .background_visual import background_job
    if state['settings'].get('pool_exclusions'):
        from .pool_exclusion import attach
        state = {**state, 'settings': {**state['settings'], 'layers': attach(state['settings']['layers'], state)}}
    from .task_associations import for_state as refresh_associations
    discovered=refresh_associations(job,state,cancel=cancel)
    job=discovered['job']
    from .task_render_config import apply as apply_config
    _,association_state=apply_config(job,state)
    from .task_render_config import capture as capture_config
    config=capture_config(job,state) if not preview else {}
    original_sources = source_paths(state) if job.get('render_assignment') else []
    from .render_assignment import apply as apply_assignment
    job, state = apply_assignment(job, state)
    job = background_job(job, state)
    settings = dict(state["settings"])
    settings.pop("_background_trim", None)
    from .voice_effects import active as voice_fx_active, normalized as normalize_voice_fx, PRESETS
    settings.update(normalize_voice_fx(settings))
    from model.MediaEncoding import normalize_export_settings, resolve_video_encoders, video_encoding_args, filter_thread_args, encoder_label, video_pixel_format, quality_label
    normalize_export_settings(settings)
    workers = 1 if preview else settings['export_workers']
    if node_effects is not None and not preview:
        from .export_pipeline import pipeline_workers
        workers = pipeline_workers(settings, node_effects)
    from .node_effects import active_effects
    effects = active_effects(settings)
    if effects and node_effects is None:
        raise ValueError('当前配置有节点效果，但未准备工作流快照；请从文案视频窗口提交。')
    if node_effects is not None: node_effects.start_job(job, preview=preview)
    from .text_colors import job_color_scope
    settings["_color_scope"] = job_color_scope(job)
    from .palette_rules import palette_scope
    settings['_palette_scope']=palette_scope(job)
    from .palette_rules import resolve_settings
    settings=resolve_settings(settings,settings['_color_scope'])
    from .components import resolve_sources
    from .audio_visualizer import bind_pools as bind_visualizer_pools
    layers = bind_visualizer_pools(settings['layers'], state)
    settings["layers"], sequence_plan = resolve_sources(layers, job.get("title", ""), job.get("body", ""), job=job)
    settings=resolve_settings(settings,settings['_color_scope'])
    from .pool_exclusion import freeze_resolved
    settings["layers"] = freeze_resolved(settings["layers"])
    report = report or (lambda _text: None)
    from .render_progress import stage, observe_report
    report = observe_report(report, progress)
    stage(progress, '准备素材')
    ffmpeg, ffprobe = resolve_tools(settings["ffmpeg_path"])
    report("编码器：" + ffmpeg)
    try:
        encoder_settings = settings
        if preview and settings['video_encoder'] == 'hybrid':
            encoder_settings = dict(settings, video_encoder='auto')
        encoders = resolve_video_encoders(ffmpeg, encoder_settings, cancel, report)
        encoder = encoders[0]
    except InterruptedError as error:
        raise Cancelled(str(error)) from error
    report('视频编码：'+' + '.join(map(encoder_label, encoders))+'；'
        + ('播放预览采用快速编码；成品质量：' if preview else '导出质量：')
        + quality_label(settings['export_quality']))
    if job.get("path") and not Path(job["path"]).is_file():
        raise ValueError("背景素材不存在：" + Path(job["path"]).name)
    from .image_background import probe_background, duration as image_duration, materialize, motion_filter, FPS
    media = probe_background(job["path"], ffprobe, settings)
    if media.get("_background_trim"): settings["_background_trim"] = media["_background_trim"]
    still = media.get("still_image", False)
    empty = media.get("empty_background", False)
    settings['_still_background'] = still
    if not media["video"]:
        raise ValueError("文件没有视频轨道。")
    from model.MediaColor import sdr_input_filter, sdr_output_filter, sdr_output_args
    settings['_source_color_filter'] = sdr_input_filter(media['video'])
    if settings['_source_color_filter']:
        report('检测到HDR／宽色域背景：先转换为SDR Rec.709，再合成图片和字幕，避免成片偏色。')
    width, height = output_size(settings, media)
    from .background_framing import prepare_background_settings, framing_filter, preview_size
    encoded_width, encoded_height = preview_size(width, height) if preview else (width, height)
    duration = image_duration(settings) if still or empty else target_duration(media["duration"], settings)
    voice_path, adaptation = resolve_voice(job, state, discover=True), None
    from .captions import active_captions, task_word_timings, static_planes, write_caption_ass, filter_path
    captions = active_captions(settings["layers"])
    if captions and not voice_path:
        from .export_validation import missing_voice
        raise missing_voice(settings['layers'],job)
    if voice_path:
        if not Path(voice_path).is_file():
            raise FileNotFoundError("任务人声不存在：" + voice_path)
        voice_info = probe(voice_path, ffprobe, audio_only=True)
        if not voice_info["audio"]:
            raise ValueError("任务人声文件没有音轨。")
        duration = target_duration(media["duration"], settings, voice_info["duration"])
        if settings["keep_audio"]:
            report("已添加任务人声，自动忽略背景视频原声，避免叠音。")
    if empty:
        report(f"无底层背景：{duration:.2f}秒；由控件合成画面。")
    elif still:
        report(f"图片背景：{duration:.2f}秒；无视频中间缓存。")
    elif voice_path or settings["unvoiced_duration_mode"] == "fixed":
        fps = source_fps(media)
        adaptation = adaptation_plan(media["duration"], duration, settings, fps)
        report(f"{'人声' if voice_path else '固定成品'} {duration:.2f}秒；背景 {media['duration']:.2f}秒；速度 {adaptation['speed']:.2f}×；"
               f"{'循环叠化' if adaptation['fade'] else '循环直切' if adaptation['repeating'] else '单次播放'}")
    from .copy_binding import imported_task
    if imported_task(job) and not job.get("task_dir") and settings.get("output_destination", "auto") == "auto":
        raise ValueError("表格任务缺少绑定的任务目录，请重新导入；未写入其他目录。")
    from .export_destination import settings_for, OutputNames
    routing = settings_for({**state, "settings": settings})
    folder = output_folder(job, routing)
    inputs = original_sources + source_paths(state) + source_paths({'settings': settings})
    if job.get('path'):inputs.append(job['path'])
    if voice_path:
        inputs.append(voice_path)
    from .export_destination import output_stem
    name = job["name"] if preview else output_stem(job, routing)
    from .source_identities import source_identities
    identities = source_identities(inputs, identify=file_identity)
    requested_output = safe_output(folder, name, inputs, input_identities=identities)
    output = requested_output if settings['overwrite'] else OutputNames().choose(requested_output, input_identities=identities)
    report("成品目录："+str(output.parent))
    from model.MediaStorage import require_media_output
    require_media_output(output)
    data_directory(output.parent).ensure(parents=True, exist_ok=True)
    from .media_cache import choose_root
    cache_root = choose_root(directory, settings, source=job.get('path'), voice=voice_path, destination=output.parent)
    report('媒体缓存目录：'+str(cache_root))
    media_directory = cache_root
    from .music_preparation import current_music_session
    music_session = current_music_session()
    if music_session is not None:
        media_directory = music_session.media_cache.directory(media_directory, keep=settings.get('keep_media_cache', True))
        music_session.prime(state, media_directory / 'music-cache', ffmpeg, ffprobe)
    from .render_assignment import capture as capture_assignment
    from .task_associations import dependencies

    def assignment_for(music):
        assignment = capture_assignment(job, state, settings['layers'], music, voice_path)
        effective_assignment = copy.deepcopy(discovered['job'].get('render_assignment') or assignment)
        effective_assignment.setdefault('cursor_sources', {}).update(assignment.get('cursor_sources', {}))
        signature = dependencies({**discovered['job'], 'render_assignment': effective_assignment}, association_state['settings'])[0]
        change = discovered['proposal']['fields'].setdefault('association_signature', dict(
            present='association_signature' in discovered['job'], before=discovered['job'].get('association_signature')))
        change['after'] = signature
        return assignment

    with (data_io.TemporaryDirectory(prefix=".text-video-", dir=output.parent) as output_temp,
          data_io.TemporaryDirectory(prefix="prepare-", dir=media_directory) as temporary,
          ExitStack() as leases):
        temporary = Path(temporary)
        from model.MediaCacheLeases import media_cache_lease, trim_generated_cache
        target = Path(output_temp) / "video.mp4"

        def prepare_music():
            stage(progress, '准备音乐')
            music_started = time.monotonic()
            track = choose_music(state, duration, media_directory / 'music-cache', ffmpeg, ffprobe, cancel, report)
            if track:
                report(f'音乐准备完成：{time.monotonic()-music_started:.2f}秒（含预取等待）。')
                if track.get('generated', False):
                    leases.callback(trim_generated_cache, Path(track['path']).parent, '.flac', 1024**3)
                    leases.enter_context(media_cache_lease(track['path']))
                    if music_session is not None:
                        music_session.release(track['path'])
            return track

        if reserve_assignment is not None:
            # Advance each pool in queue order, then release the expensive
            # image/ASS/FFmpeg preparation to this job's worker independently.
            from types import SimpleNamespace
            music = prepare_music()
            assignment = assignment_for(music)
            reservation = reserve_assignment(SimpleNamespace(output=output, duration=duration,
                overwrite=settings['overwrite'], requested_output=requested_output, source_paths=tuple(inputs),
                music=music, sequence_plan=sequence_plan, assignment=assignment, render_config=config,
                association_updates=discovered['proposal']))
            output = reservation.output
        settings = prepare_background_settings(job["path"], media, settings, ffmpeg, directory, cancel)
        if settings.get("_background_crop"):
            report("铺满画面：自动去除素材自带的稳定黑边（不修改原文件）。")
        if job.get('render_cache_token') or not hasattr(_LAYER_CACHE, "images"):
            # Keep the old aggregate image-cache budget across preparation lanes.
            _LAYER_CACHE.images = (ImageCache(limit=64*1024**2//workers)
                                   if reserve_assignment is not None else ImageCache())
        stage(progress, '生成文字／图层')
        from .visual_media import needs_plane, add_plane
        from .audio_visualizer import KIND as AUDIO_VISUALIZER, append as append_visualizer
        from .scrolling_text import is_scrolling, prepare_scroll_plane, add_scroll_plane
        from . import layer_timing
        split_planes = captions or any(
            (needs_plane(layer) or is_scrolling(layer) or layer['kind'] in {'node_effect', AUDIO_VISUALIZER}
             or layer_timing.active(layer)) and layer["enabled"] and layer["opacity"] for layer in settings["layers"])
        text_rasters = {} if split_planes and settings.get('_editor_timing') is None else None
        overlay, layout = render_overlay(job["title"], job["body"], width, height, settings, _LAYER_CACHE.images,
                                        text_rasters=text_rasters)
        if split_planes:
            del overlay
            planes = static_planes(job["title"], job["body"], width, height, settings, _LAYER_CACHE.images,
                                   text_rasters=text_rasters)
            del text_rasters
        else:
            planes = [("image", overlay)]
        prepared = []
        display_layers = {}
        for index, (kind, value) in enumerate(planes):
            if cancel and cancel.is_set():
                raise Cancelled("已取消。")
            if kind in {"visual", 'node_effect', AUDIO_VISUALIZER}:
                display_layers[index] = value
                prepared.append((kind, value))
                continue
            if kind == "scroll":
                display_layers[index] = value
                show = layer_timing.window(value, duration, clock='restart') if layer_timing.active(value) else None
                assets = prepare_scroll_plane(value, width, height, show.source_duration(duration) if show and show.end > show.start else duration, temporary)
                assets.update(canvas_width=width, canvas_height=height)
                prepared.append((kind, assets))
                continue
            if kind == 'timed_image':
                value, display_layers[index] = value
            if kind == "caption":
                display_layers[index] = value
                stage(progress, '准备字幕')
                cloud_code = value.get('caption_cloud_style')
                if cloud_code:
                    from .cloud_subtitles import CloudInput, load_client, write_words
                    client = load_client()
                words = task_word_timings(job,voice_path,value,job["title"],job["body"],duration,directory,cancel,report)
                stage(progress, '生成字幕')
                if cloud_code:
                    path = temporary / f'layer-{index}.srt'
                    write_words(path, words)
                    stream_duration = min(duration, preview_limit) if preview_limit is not None else duration
                    prepared.append(('cloud_caption', CloudInput(client, cloud_code, path,
                        encoded_width, encoded_height, source_fps(media), duration, stream_duration)))
                else:
                    path = temporary / f'layer-{index}.ass'
                    from .caption_ass_stream import checking
                    with checking(cancel):write_caption_ass(path, words, value, width, height, duration)
                    prepared.append((kind, (path, value)))
                continue
            path = temporary / f'layer-{index}.png'
            x = y = 0
            if not (still or empty or preview):
                value, x, y = _compact_video_overlay(value)
            if not value.save(str(path), "PNG"):
                raise RuntimeError("文字图层保存失败。")
            prepared.append((kind, (path, x, y)))
        if reserve_assignment is None:
            music = prepare_music()
        stage(progress, '组装画面与音轨')
        args = [ffmpeg, "-y", "-nostdin", "-hide_banner", "-loglevel", "error", "-progress", "pipe:1", *filter_thread_args(workers)]
        from .export_preparation import current_encoding_workers
        decoder_args = _background_decoder_args(media['video'], width, height, current_encoding_workers()) if not preview else []
        if not media.get("_background_trim") and adaptation and adaptation["repeating"] and (not adaptation["fade"] or
                media["audio"] and settings["keep_audio"] and not voice_path):
            args += ["-stream_loop", str(adaptation["loops"])]
        if empty:
            args += ['-f', 'lavfi', '-i', f'color=c=black:s={width}x{height}:r={FPS}:d={duration:.9f}']
        elif still:
            image_path = materialize(job["path"], temporary/"background.png")
            args += ["-framerate", str(FPS), "-i", image_path]
        else:
            from .background_trim import input_for
            args += [*decoder_args, "-i", input_for(job["path"], media, duration*(adaptation["speed"] if adaptation else 1.))]
        from .background_visual import control as background_control
        bottom = background_control(settings)
        static_composition = (still and bottom['visual_animation'] == 'none'
            and not layer_timing.active(bottom) and all(kind == 'image' for kind, _ in prepared))
        next_index = 1
        if empty:
            filters = ['[0:v]setpts=PTS-STARTPTS,setsar=1[background]']
        elif still:
            fit = framing_filter(width, height, settings)
            if static_composition:
                filters = [f"[0:v]{fit},setsar=1[background]"]
            else:
                motion = motion_filter(width, height, settings, duration)
                # Decode and fit once. Only one fitted frame lives in FFmpeg's RAM loop.
                filters = [f"[0:v]{fit},loop=loop=-1:size=1:start=0,setpts=N/({FPS}*TB),{motion}[background]"]
        elif adaptation and adaptation["fade"]:
            # These are large intermediates, owned only by the consuming batch.
            if music_session is not None:
                cycles = music_session.media_cache.directory(cache_root, keep=False)
            else:
                cycles = Path(leases.enter_context(data_io.TemporaryDirectory(prefix='temporary-', dir=cache_root)))
            cycle, cycle_duration = prepare_cycle(input_for(job["path"], media, media["duration"]), cycles, ffmpeg, ffprobe, width, height,
                settings, adaptation, fps, cancel, report, leases=leases)
            prefix = adaptation["clip_duration"] - adaptation["fade"]
            cycle_loops = max(0, math.ceil((duration-prefix)/cycle_duration)-1)
            args += ["-stream_loop", str(cycle_loops), *decoder_args, "-i", str(cycle)]
            next_index += 1
            filters = [f"[0:v]{base_filter(width,height,settings,adaptation,fps)},trim=duration={prefix:.9f}[prefix]",
                       f"[1:v]settb=AVTB,setpts=PTS-STARTPTS,trim=duration={duration-prefix:.9f}[cycles]",
                       f"[prefix][cycles]concat=n=2:v=1:a=0,trim=duration={duration:.9f}[background]"]
        elif adaptation:
            simple_plan = {**adaptation, "clip_duration": duration}
            filters = [f"[0:v]{base_filter(width,height,settings,simple_plan,fps)}[background]"]
        else:
            fit = framing_filter(width, height, settings)
            color = settings['_source_color_filter']
            from .background_trim import prefix as trim_prefix
            filters = [f"[0:v]{trim_prefix(settings)}setpts=PTS-STARTPTS,{color + ',' if color else ''}{fit},setsar=1[background]"]
        if not (still or empty) and bottom['visual_animation'] != 'none':
            filters.append(f"[background]{motion_filter(width, height, settings, duration, source_fps(media))}[moving_background]")
            background_base = "moving_background"
        else:
            background_base = "background"
        blur = blur_filter(settings, width)
        if blur:
            filters.append(f"[{background_base}]{blur}[blurred_background]")
        background = "blurred_background" if blur else background_base
        # Graphics are SDR RGB. Keep their full chroma until the final explicit
        # Rec.709 conversion; intermediate default 4:2:0 overlays may choose a
        # different YUV matrix and then get relabelled later.
        # End the master video clock explicitly. An unbounded color/image loop
        # can leave FFmpeg's interleaved audio/video scheduler waiting at EOF
        # when finite reverb/ducking branches finish, despite output -t.
        filters.append(f"[{background}]trim=duration={duration:.9f},format=rgba[composition_background]")
        background = 'composition_background'
        if layer_timing.active(bottom):
            filters += [f'color=c=black:s={width}x{height}:r={FPS}:d={duration:.9f},format=rgba[bottom_blank]',
                f"[bottom_blank][{background}]overlay=0:0:format=auto:eof_action=pass:repeatlast=0:"
                f"enable='{layer_timing.expression(bottom, duration)}'[bottom_timed]"]
            background = 'bottom_timed'
        visual_audio_specs = []
        visualizer_taps = {}
        from .scroll_follow import bindings as scroll_bindings, motion as scroll_motion
        scroll_assets = {display_layers[index]['id']: value for index, (kind, value) in enumerate(prepared)
                         if kind == 'scroll'}
        follow = {target: scroll_motion(source, scroll_assets[source['id']], duration).expression()
                  for target, source in scroll_bindings(display_layers.values()).items()}
        for index, (kind, path) in enumerate(prepared):
            label = f"layer{index}"
            control = display_layers.get(index, {})
            output_label = label
            gated = False
            if kind in {'caption', 'node_effect'}:
                background, label, gated = layer_timing.begin_gate(filters, background, label, control, duration)
            if kind == "caption":
                path,caption_layer=path
                from .caption_clip import append_caption
                next_index+=append_caption(args,filters,background,label,path,caption_layer,
                    width,height,duration,source_fps(media),next_index)
            elif kind == 'cloud_caption':
                from .cloud_subtitles import append_overlay
                next_index += append_overlay(args, filters, path, next_index, background, label,
                    control, width, height, duration)
            elif kind == 'node_effect':
                info = {'duration': duration, 'audio': False, 'video': {**media['video'],
                    'width': width, 'height': height, 'display_width': width, 'display_height': height,
                    'color_space': 'bt709', 'color_transfer': 'bt709', 'color_primaries': 'bt709', 'color_range': 'tv'}}
                next_index = node_effects.append(job, path, args, filters, background, next_index, label,
                    temporary, info, voice_path, ffmpeg)
            elif kind == "visual":
                next_index += add_plane(args, filters, path, next_index, background, label, width, height,
                    duration, source_fps(media), ffmpeg=ffmpeg, cancel=cancel, audio_specs=visual_audio_specs,
                    follow=follow.get(control['id'], ''))
            elif kind == AUDIO_VISUALIZER:
                next_index += append_visualizer(args, filters, control, next_index, background, label,
                    width, height, duration, source_fps(media), has_voice=bool(voice_path),
                    has_music=bool(music), taps=visualizer_taps, ffprobe=ffprobe, report=report, directory=temporary)
            elif kind == "scroll":
                show = layer_timing.window(control, duration, clock='restart') if layer_timing.active(control) else None
                if show and show.end <= show.start:
                    filters.append(f'[{background}]null[{label}]')
                else:
                    next_index += add_scroll_plane(args, filters, path, next_index, background, label, duration,
                                                   source_fps(media), timing=show, cancel=cancel)
            else:
                # Each generated PNG is immutable. Framesync holds the decoded overlay
                # on the main stream's clock, including when a visibility window is used.
                image_path, x, y = path
                args += ["-i", str(image_path)]
                enabled = f":enable='{layer_timing.expression(control, duration)}'" if kind == 'timed_image' else ''
                movement = follow.get(control.get('id'))
                position = f"'{y}+({movement})'" if movement else str(y)
                filters.append(f"[{background}][{next_index}:v]overlay={x}:{position}:format=auto:"
                               f"eof_action=repeat:repeatlast=1{enabled}[{label}]")
                next_index += 1
            if gated:
                layer_timing.end_gate(filters, output_label, control, duration)
            background = output_label
        downscale = f"scale={encoded_width}:{encoded_height}:flags=lanczos," if (encoded_width, encoded_height) != (width, height) else ""
        # Only a fully static composition can be repeated after color conversion.
        # Keep its normal output clock finite for interleaved video and audio.
        static_tail = (f",loop=loop=-1:size=1:start=0,setpts=N/({FPS}*TB),"
                       f"fps={FPS},trim=duration={duration:.9f}" if static_composition else "")
        filters.append(f"[{background}]{downscale}{sdr_output_filter()}{static_tail}[v]")
        from .visual_audio import append as append_visual_audio
        next_index, visual_audio_labels = append_visual_audio(args, filters, visual_audio_specs, next_index,
            duration, ffmpeg, ffprobe, report=report, voice_path=voice_path)
        voice_index = None
        if voice_path:
            voice_index = next_index
            args += ["-i", voice_path]
            next_index += 1
        music_index = None
        music_input, music_start = None, None
        if music:
            music_index = next_index
            from .music_inputs import append_inputs
            needed = duration
            if preview_limit is not None:
                from .audio_visualizer import SHAPED_SPECTRUM
                from .audio_visualizer_soft_bars import ANALYSIS_LOOKAHEAD
                reserve_context = 'music' in visualizer_taps and any(
                    kind == AUDIO_VISUALIZER and layer['source'] == 'music' and layer['visualizer_style'] in SHAPED_SPECTRUM
                    for kind, layer in prepared)
                needed = min(duration, preview_limit + (ANALYSIS_LOOKAHEAD if reserve_context else 0.))
            count, music_input, music_start = append_inputs(args, filters, music, next_index, needed,
                media_directory/'music-cache', ffmpeg, ffprobe, cancel, report, leases)
            next_index += count
        voice_ir_index = None
        if voice_path and voice_fx_active(settings):
            from .voice_reverb import write_ir
            stage(progress, '准备人声空间特效')
            report('人声空间特效：'+PRESETS[settings['voice_fx_preset']]['name'])
            response = write_ir(temporary/'voice-space.wav', settings, cancel)
            voice_ir_index = next_index
            args += ['-i', str(response)]
            next_index += 1
        original_input = None
        if media.get('_background_trim') and media['audio'] and settings['keep_audio'] and not voice_path:
            anchor = 'atrim=start=0.000001,' if media['_background_trim']['start'] > 0 else ''
            filters.append('[0:a]aselect=concatdec_select,'+anchor+'asetpts=PTS-STARTPTS[trimmed_original_audio]')
            original_input = '[trimmed_original_audio]'
        audio_filters, has_audio = audio_graph(settings, duration, voice_index, music_index, music, media["audio"],
            original_speed=adaptation["speed"] if adaptation and not voice_path else None, voice_ir_index=voice_ir_index,
            music_input=music_input, music_start=music_start, original_input=original_input,
            extra_sources=visual_audio_labels, visualizer_taps=visualizer_taps)
        filters += audio_filters
        script = temporary / "render.filter"
        data_file(script).write_text(";\n".join(filters), "utf-8")
        args += [filter_file_option(ffmpeg), str(script), "-map", "[v]"]
        if has_audio:
            args += ["-map", "[a]", "-c:a", "aac", "-b:a", "192k"]
        else:
            args += ["-an"]
        # Effects, scrolling, word alignment and resource choice keep the full
        # job clock. Limit only the encoded output, not the meaning of the job.
        encoded_duration = min(duration, preview_limit) if preview_limit is not None else duration
        if preview_limit is not None:
            report(f'快速预览：只编码开头{encoded_duration:.2f}秒；正式成品仍为{duration:.2f}秒。')
        args += ["-t", f"{encoded_duration:.6f}", *video_encoding_args(encoder, preview=preview, workers=workers, quality=settings['export_quality']),
                 "-pix_fmt", video_pixel_format(encoder), *sdr_output_args(), "-movflags", "+faststart", str(target)]
        report(f"生成中；标题字号{layout['title_size']:.0f} / 正文字号{layout['body_size']:.0f}" +
               (f"；音乐：{music['name']}，从{music['start']:.1f}秒继续" if music else "；无背景音乐"))
        if effects:
            node_effects.protect_output(output)
        if node_effects is not None:
            sequence_plan.extend(copy.deepcopy(node_effects.sequence_plan))
        from .prepared_export import PreparedExport
        from .caption_resources import memory_for_directory
        caption_memory = memory_for_directory(temporary) + sum(
            value.memory_bytes() for kind, value in prepared if kind == 'cloud_caption')
        if reserve_assignment is None:
            assignment = assignment_for(music)
        else:
            music, sequence_plan = reservation.music, reservation.sequence_plan
        stage(progress, '等待编码名额')
        yield PreparedExport(args, target, output, ffprobe, encoded_duration, has_audio, music,
            sequence_plan, cancel, progress, report, settings['overwrite'], encoder,
            settings['encoder_fallback'], preview, workers, effects=node_effects if effects else None,
            cwd=temporary if effects else None, timings={'prepare_seconds': time.monotonic()-started},
            quality=settings['export_quality'], render_scope='' if preview else file_identity(Path(directory)/'state.json'),
            source_paths=tuple(inputs), requested_output=requested_output, assignment=assignment,
            caption_memory_bytes=caption_memory, render_config=config,
            association_updates=discovered['proposal'], encoder_choices=encoders)


@contextmanager
def prepare_static_text(job, state, directory, cancel=None, progress=None, report=None, preview=False, *, node_effects=None, preview_limit=None, reserve_assignment=None):
    # Reject a malformed/forbidden proxy limit before reading state, creating
    # cache sessions or touching media. Keep formal export untruncated.
    if preview_limit is not None and (not preview or isinstance(preview_limit, bool) or
            not isinstance(preview_limit, (int, float)) or not math.isfinite(preview_limit) or
            not 0 < preview_limit <= 86400):
        raise ValueError('预览时长限制只用于播放预览，须为0–86400秒之间的正数；不会截短正式导出。')
    from .music_preparation import MusicPreparationSession, current_music_session, music_session
    from .alpha_bounds import cancel_scope
    from .probe_metadata import preparation_probes
    with ExitStack() as stack:
        if not state['settings'].get('keep_media_cache', True) and current_music_session() is None:
            session = stack.enter_context(MusicPreparationSession(cancel, 1))
            stack.enter_context(music_session(session))
        # Preparation and encoding/publication can live on different workers.
        # Restore this thread's cancellation scope before yielding the export.
        with cancel_scope(cancel), preparation_probes():
            prepared = stack.enter_context(_prepare_static_text(job, state, directory, cancel, progress, report, preview,
                node_effects=node_effects, preview_limit=preview_limit, reserve_assignment=reserve_assignment))
        yield prepared


def render_static_text(job, state, directory, cancel=None, progress=None, report=None, preview=False, *, node_effects=None, preview_limit=None):
    from .music_preparation import MusicPreparationSession, current_music_session, music_session
    with ExitStack() as stack:
        if current_music_session() is None:
            # This entry point renders one video; do not pre-process music for
            # unrelated future jobs. Batch read-ahead is owned by its pipeline.
            session = stack.enter_context(MusicPreparationSession(cancel, 1))
            stack.enter_context(music_session(session))
        prepared = stack.enter_context(prepare_static_text(job, state, directory, cancel, progress, report, preview,
            node_effects=node_effects, preview_limit=preview_limit))
        prepared.encode()
        return prepared.publish(), prepared.music


render_static_text.prepare_export = prepare_static_text
prepare_static_text.supports_early_assignment = True


RENDERERS = {"static_text": render_static_text}
