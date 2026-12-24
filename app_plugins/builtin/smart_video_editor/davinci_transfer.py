"""Translate a confirmed smart-edit review to Resolve's source-range contract."""

from bisect import bisect_right
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from functools import partial
from hashlib import sha256
from importlib import import_module
from itertools import accumulate
import json
import math
from pathlib import Path
import re
import subprocess

from davinci_legacy.edit_timing import measure, timed, timing_scope, timing_sink, timing_task
from model.BackgroundTasks import BackgroundTaskResultError
from model.AppDataStorage import data_directory, data_file, data_io
from model.TaskReferenceDownloader import safe_path_component
from .engine import (
    _cache_path, _generate_final_aligned_srt, _resolve_ffmpeg, _source_cache_candidates,
    _task_analysis_signature, _task_report_path,
    _versioned_output, _write_srt, build_srt_cues,
    normalize_smart_video_editor_settings, smart_video_task_review_decision, subtitle_text_for_export,
    validate_smart_video_bundle_for_export,
)
from .review_reanalysis import analysis_summary, task_identity
from ..davinci_remote.smart_edit_client import SmartEditSession, request


def _timed_request(action, stage, *, session=None, **payload):
    sink = timing_sink()
    with measure(stage):
        if session is not None:
            return session.request(action, **payload)
        return request(action, timing_log=sink, **payload) if sink is not None else request(action, **payload)


def reviewed_tasks(bundle):
    validate_smart_video_bundle_for_export(bundle)
    from .advanced_timeline import require_layer_export
    require_layer_export((task for task in bundle.get("tasks", ())
                          if smart_video_task_review_decision(task) != "skipped"), "resolve")
    settings = normalize_smart_video_editor_settings(bundle.get("settings"))
    versions = {}
    tasks = []
    for task in bundle.get("tasks", []):
        if smart_video_task_review_decision(task) == "skipped":
            continue
        directory = str(task.get("task_dir") or "")
        task_id = str(task.get("task_id") or "")
        if not directory or not task_id:
            raise ValueError("任务缺少任务编号或目录，无法关联时间线占位。")
        task_dir = Path(directory).resolve(strict=True)
        if task_dir.name != safe_path_component(task_id, "任务编号"):
            raise ValueError(f"任务 {task_id} 的目录名不一致，无法确认媒体池归档位置。")
        key = f"{task_dir}|{task_id}"
        cuts = []
        clips = sorted(
            (clip for clip in task.get("clips", []) if clip.get("included", True)),
            key=lambda clip: (int(clip.get("export_order", 0)), int(clip.get("source_index", 0))),
        )
        for clip in clips:
            source = Path(clip["source"]).resolve(strict=True)
            if not source.is_file():
                raise ValueError(f"原始视频不存在：{source.name}")
            if source not in versions:
                info = source.stat()
                versions[source] = {"size": info.st_size, "mtime_ns": info.st_mtime_ns}
            last_end = 0.0
            for left, right in clip.get("kept_ranges") or []:
                if (not math.isfinite(left) or not math.isfinite(right)
                        or not 0 <= last_end <= left < right):
                    raise ValueError(f"{source.name} 含无效的保留区间，请回到核对页检查裁切。")
                cuts.append({"source": str(source), "start": left, "end": right,
                             "fingerprint": versions[source]})
                last_end = right
        if not cuts:
            raise ValueError(f"任务 {task_id} 没有可放入时间线的已保留区间。")
        cues = build_srt_cues(task, settings, retained_only=True)
        if not settings["srt_include_line_breaks"]:
            cues = [dict(cue, text=" ".join(cue["text"].split())) for cue in cues]
        tasks.append({"key": key, "task_id": task_id, "task_dir": str(task_dir),
                      "label": str(task.get("label") or task_id), "cuts": cuts, "subtitle_cues": cues,
                      "subtitle_text": subtitle_text_for_export(task), "language": task.get("language"),
                      "subtitle_settings": {name: settings[name] for name in (
                          "srt_include_line_breaks", "srt_max_words_per_block", "srt_max_chars_per_block",
                          "srt_block_gap_ms", "whisper_model_size", "ffmpeg_path",
                      )},
                      "output_folder_name": settings["output_folder_name"]})
    return tasks


def saved_reviews(targets, settings):
    """Open saved media decisions directly, with a read-only source check."""
    tasks = []
    for target in targets:
        entry = target["task"]
        task_dir = Path(target["target_dir"])
        task_id = str(entry.task_id)
        report_path = _task_report_path({"task_dir": task_dir}, settings)
        try:
            report = json.loads(data_file(report_path).read_text(encoding="utf-8-sig"))
        except FileNotFoundError as error:
            raise ValueError(f"任务 {task_id} 尚无智能剪辑核对报告。请先完成核对并保存。") from error
        task = report["task"]
        if task_identity(task) != task_identity({"task_dir": task_dir, "task_id": task_id}):
            raise ValueError(f"任务 {task_id} 的报告与所选任务不符。")
        if str(getattr(entry, "task_audio_text", "") or "").strip() != str(task.get("script") or "").strip():
            raise ValueError(f"任务 {task_id} 的文案已变化，请先核对。")
        source_settings = normalize_smart_video_editor_settings(report.get("settings"))
        clips = sorted(task["clips"], key=lambda clip: int(clip.get("source_index", 0)))
        sources = [Path(clip["source"]) for clip in clips]
        if _task_analysis_signature(task, sources, source_settings) != task.get("analysis_signature"):
            # A saved manual review may use different trim settings than the
            # analysis signature. Independently check each ASR cache by content.
            for clip, source in zip(clips, sources):
                cache_path = _cache_path(task_dir, source, source_settings)
                if not any(
                    value.get("language") == task.get("language")
                    and str(value.get("text") or "").strip() == str(clip.get("recognized_text") or "").strip()
                    for _path, value in _source_cache_candidates(cache_path, source, ".json")
                ):
                    raise ValueError(f"任务 {task_id} 无法确认原素材版本：{source.name}。请先核对。")
        tasks.append(task)
    bundle = {"settings": settings, "tasks": tasks}
    bundle["summary"] = analysis_summary(bundle)
    return bundle


def music_api():
    try:
        return import_module("app_plugins.builtin.batch_text_video.shared_music_api")
    except ImportError as error:
        raise RuntimeError("共享音乐接口尚未就绪") from error


def list_libraries(enabled):
    if not enabled:
        raise RuntimeError("文案视频插件已关闭。")
    libraries = music_api().list_libraries()
    return [(str(row["id"]), str(row["name"])) for row in libraries]


def read_timeline(_payload, context):
    context.check_canceled()
    context.report("正在读取 Resolve 当前工程的时间线", None)
    return request("timelines")


def _skipped_cut_indices(task, skipped_cuts):
    if any(type(index) is not int or not 0 <= index < len(task["cuts"]) for index in skipped_cuts):
        raise ValueError("Resolve 返回了无效的空尾区间标记。")
    return set(skipped_cuts)


@timed("准备字幕用的剪后人声")
def _decode_placed_audio(task, row, fps, context):
    import numpy as np

    sample_rate = 16000
    rate = Fraction(fps)
    ranges = row["source_ranges"]
    frames = row["cut_frames"]
    skipped = _skipped_cut_indices(task, row.get("skipped_cuts", ()))
    cuts = [cut for index, cut in enumerate(task["cuts"]) if index not in skipped]
    if len(cuts) != len(ranges) or len(ranges) != len(frames) or any(count <= 0 for count in frames):
        raise ValueError("缺少 Resolve 读回的音频保留范围。")
    boundaries = [0, *(round(Fraction(count * sample_rate, 1) / rate) for count in accumulate(frames))]
    args = [_resolve_ffmpeg(task["subtitle_settings"]), "-hide_banner", "-loglevel", "error", "-nostdin"]
    filters = []
    for index, (cut, (left, right, source_fps)) in enumerate(zip(cuts, ranges)):
        original_rate = Fraction(source_fps)
        if not 0 <= left < right or original_rate <= 0:
            raise ValueError("Resolve 返回了无效的源音频范围。")
        duration = float((right - left) / original_rate)
        offset = float(left / original_rate)
        args.extend(["-ss", f"{offset:.9f}", "-t", f"{duration:.9f}", "-vn", "-sn", "-dn",
                     "-i", cut["source"]])
        samples = boundaries[index + 1] - boundaries[index]
        filters.append(f"[{index}:a:0]aresample={sample_rate},aformat=channel_layouts=mono,"
                       f"apad=whole_len={samples},atrim=end_sample={samples},asetpts=N/SR/TB[a{index}]")
    joined = "".join(f"[a{index}]" for index in range(len(filters)))
    filters.append(f"{joined}concat=n={len(filters)}:v=0:a=1[out]")
    args.extend(["-filter_complex", ";".join(filters),
                 "-map", "[out]", "-c:a", "pcm_f32le", "-f", "f32le", "pipe:1"])
    context.check_canceled()
    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as process:
        try:
            while True:
                try:
                    samples, error = process.communicate(timeout=0.25)
                    break
                except subprocess.TimeoutExpired:
                    context.check_canceled()
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()
    context.check_canceled()
    if process.returncode != 0:
        detail = error.decode("utf-8", errors="replace").strip().splitlines()
        raise RuntimeError(f"无法读取剪后人声：{detail[-1] if detail else process.returncode}")
    if len(samples) != boundaries[-1] * 4:
        raise ValueError("内存音频时长与 Resolve 的实际剪口不一致。")
    return np.frombuffer(samples, dtype="<f4").copy()


def _read_aligned_srt(path):
    def seconds(stamp):
        hours, minutes, seconds, ms = map(int, re.split("[:,]", stamp))
        return (hours * 3600 + minutes * 60 + seconds) + ms / 1000

    for block in re.split(r"\n[ \t]*\n", data_file(path).read_text(encoding="utf-8-sig").strip()):
        index, interval, text = block.split("\n", 2)
        first, last = interval.split(" --> ")
        yield {"start": seconds(first), "end": seconds(last), "text": text}


def _subtitle_alignment_runner(context):
    from globalValue import globalValue
    from .recognition import CudaWhisperUnavailable, run_cuda_whisper

    use_cpu = False

    def run(model_name, operation):
        nonlocal use_cpu
        context.check_canceled()
        if not use_cpu:
            context.report("正在用 GPU 对齐达芬奇字幕", None)
            try:
                with measure("GPU 字幕模型对齐"):
                    return run_cuda_whisper(model_name, operation, check_canceled=context.check_canceled)
            except CudaWhisperUnavailable as error:
                use_cpu = True
                context.check_canceled()
                context.log(f"[智能剪辑／达芬奇] GPU 字幕对齐不可用，本批切换 CPU：{error}")

        context.report("正在用 CPU 对齐达芬奇字幕", None)
        model = globalValue.get_whisper_model(model_name)
        context.check_canceled()
        with measure("CPU 字幕模型对齐"):
            return operation(model)

    return run


def _aligned_cache_path(task, row, fps, output):
    settings = task["subtitle_settings"]
    identity = [2, task["cuts"], row.get("skipped_cuts", ()), row["source_ranges"], row["cut_frames"], fps,
                task["subtitle_text"], task["language"], settings]
    digest = sha256(json.dumps(identity, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    cache_dir = output / ".smart_edit_cache"
    data_directory(cache_dir).ensure(parents=True, exist_ok=True)
    return cache_dir / f"resolve_aligned_{digest}.srt"


def _aligned_subtitle_cues(task, row, fps, output, context, alignment_runner=None, *, prefetched_audio=None):
    if not task.get("subtitle_text"):
        raise ValueError("没有可用于按音频对齐的核对文案。")
    for path, expected in {cut["source"]: cut["fingerprint"] for cut in task["cuts"]}.items():
        info = Path(path).stat()
        if expected != {"size": info.st_size, "mtime_ns": info.st_mtime_ns}:
            raise ValueError(f"素材已变化：{Path(path).name}")
    settings = task["subtitle_settings"]
    saved = _aligned_cache_path(task, row, fps, output)
    if saved.is_file():
        try:
            cached = list(_read_aligned_srt(saved))
            if cached:
                return cached
        except (OSError, ValueError):
            pass
    if prefetched_audio is not None:
        audio = prefetched_audio
    else:
        context.report(f"正在拼接剪后人声 · {task['task_id']}", None)
        audio = _decode_placed_audio(task, row, fps, context)

    run_alignment = alignment_runner or _subtitle_alignment_runner(context)
    with measure("字幕模型对齐及排版"):
        _generate_final_aligned_srt(None, saved, task, settings, lambda message: context.report(message, None),
                                    audio_samples=audio, cancelled=context.is_canceled,
                                    alignment_model_runner=partial(run_alignment, settings["whisper_model_size"]))
    context.check_canceled()
    return list(_read_aligned_srt(saved))


def _write_placed_subtitles(task, cut_frames, fps, *, skipped_cuts=(), aligned_row=None, context=None,
                            alignment_runner=None, prefetched_audio=None):
    durations = [cut["end"] - cut["start"] for cut in task["cuts"]]
    rate = Fraction(fps)
    skipped = _skipped_cut_indices(task, skipped_cuts)
    if len(cut_frames) + len(skipped) != len(durations) or any(frames <= 0 for frames in cut_frames):
        raise ValueError("Resolve 未返回全部剪口时长，无法核对子帧。")
    original = [0.0, *accumulate(durations)]
    # Map original review times through the removed interval, instead of
    # shifting the subtitle of the next clip onto the preceding clip.
    frame_iter = iter(cut_frames)
    mapped_frames = (0 if index in skipped else next(frame_iter) for index in range(len(durations)))
    placed = [0.0, *(float(frames / rate) for frames in accumulate(mapped_frames))]

    def to_placed(value):
        value = min(max(0.0, value), original[-1])
        index = min(bisect_right(original, value) - 1, len(durations) - 1)
        fraction = (value - original[index]) / durations[index]
        return placed[index] + fraction * (placed[index + 1] - placed[index])

    def to_frame(seconds):
        return int(Fraction(str(seconds)) * rate + Fraction(1, 2))

    task_dir = Path(task["task_dir"]).resolve(strict=True)
    output = (task_dir / task["output_folder_name"]).resolve()
    if output.parent != task_dir:
        raise ValueError("字幕结果目录超出当前任务。")
    data_directory(output).ensure(parents=True, exist_ok=True)
    frame_cues = []
    if aligned_row is not None:
        cues = _aligned_subtitle_cues(task, aligned_row, fps, output, context, alignment_runner,
                                      prefetched_audio=prefetched_audio)
        end_frame = sum(cut_frames)
        for cue in cues:
            left = max(0, to_frame(cue["start"]), frame_cues[-1][1] if frame_cues else 0)
            right = min(end_frame, max(left + 1, to_frame(cue["end"])))
            if right <= left:
                raise ValueError("有字幕无法放进当前任务的画面时长，请核对文案和保留区间。")
            frame_cues.append((left, right, cue["text"]))
    else:
        for cue in task["subtitle_cues"]:
            start, end = to_placed(cue["start"]), to_placed(cue["end"])
            left, right = to_frame(start), to_frame(end)
            if end - start >= 0.05 and right > left:
                frame_cues.append((left, right, cue["text"]))
    if not frame_cues:
        raise ValueError("核对结果中没有可放入达芬奇的有效字幕。")
    task_id = safe_path_component(task["task_id"], "任务编号")
    path = _versioned_output(output / f"{task_id}_达芬奇字幕.srt", "version")
    with data_io.TemporaryDirectory(prefix=".resolve_srt_", dir=str(output)) as temporary:
        staged = Path(temporary) / "subtitles.srt"
        # Emit times at the centre of a frame's rounding interval. Resolve
        # can round a millisecond timestamp exactly halfway down or up.
        cues = [{"start": float(left / rate), "end": float(right / rate), "text": text}
                for left, right, text in frame_cues]
        _write_srt(staged, cues, minimum_duration=0)
        data_io.replace(staged, path)
    return path, frame_cues


def _send_subtitles(reference, entries, fps, *, session=None):
    if len(entries) == 1:
        return {entries[0]["placed"]["key"]: _timed_request("subtitle", "字幕写入回执", session=session, reference=reference, **entries[0])}
    ordered = sorted(entries, key=lambda entry: entry["placed"]["start"])
    rows = [entry["placed"] for entry in ordered]
    if any(left["end"] > right["start"] for left, right in zip(rows, rows[1:])):
        return _timed_request("subtitles", "字幕写入回执", session=session, reference=reference, entries=ordered)
    rate = Fraction(fps)
    origin = rows[0]["start"]
    directory = Path(ordered[0]["source"]).parent
    with data_io.TemporaryDirectory(prefix=".resolve_subtitle_batch_", dir=str(directory)) as temporary:
        batch_path = Path(temporary) / "批量字幕.srt"
        cues = [
            {"start": float((row["start"] - origin + left) / rate),
             "end": float((row["start"] - origin + right) / rate), "text": text}
            for entry, row in zip(ordered, rows) for left, right, text in entry["cues"]
        ]
        _write_srt(batch_path, cues, minimum_duration=0)
        info = batch_path.stat()
        combined = {"source": str(batch_path), "fingerprint": {"size": info.st_size, "mtime_ns": info.st_mtime_ns}}
        return _timed_request("subtitles", "字幕写入回执", session=session, reference=reference, entries=ordered, combined=combined)


def run_transfer(payload, context):
    if payload.get("number_slots"):
        tasks = payload["tasks"]
        ids = [str(task.get("task_id") or "") for task in tasks]
        if all(task_id.isascii() and task_id.isdecimal() for task_id in ids):
            payload = dict(payload, tasks=sorted(tasks, key=lambda task: int(task["task_id"])))
    with timing_scope(getattr(context, "log", None)):
        with measure(f"导出整批 · {len(payload['tasks'])} 项"):
            return _run_transfer(payload, context)


def _run_transfer(payload, context):
    """One write at a time over a single live Resolve worker session."""
    context.check_canceled()
    slots = payload.get("number_slots")
    numbers = set()
    slot_note = ""
    with SmartEditSession(timing_log=timing_sink()) as session:
        if slots:
            slots = dict(slots, pending=[task["task_id"] for task in payload["tasks"] if task.get("task_id")])
            reserved = _timed_request("number_slots", "写入已确认的编号占位", session=session,
                                      reference=payload["reference"], before=True, **slots)
            numbers.update(reserved["numbers"])
        context.report("在 Resolve 临时轨试排并核对 V1／A1", None)
        numbering = {"begin": slots["begin"]} if slots else {}
        data = _timed_request("apply", "试排及剪辑写入回执", session=session, reference=payload["reference"],
                              tasks=payload["tasks"], **numbering,
                              keep_short_music=payload.get("keep_short_music") is True)
        rows = data["rows"]
        for task in payload["tasks"][len(rows):]:
            rows.append({"key": task["key"], "label": task["label"], "state": "not_started",
                         "message": "前一任务的写入或恢复未确认，未继续提交。"})
        pool_id = payload.get("music_pool_id")
        used = []
        uncertainty = any(row.get("recovery_unconfirmed") for row in rows)
        music_entries = []
        for row in sorted((row for row in rows if row["state"] == "placed"), key=lambda row: row["start"]):
            if row.get("music") != "available":
                continue
            row["music"] = "pending"
            if not pool_id or uncertainty or context.is_canceled():
                row["message"] = row.get("message") or "A2 留空，补齐后再批量导出。"
                continue
            try:
                music = music_api().select_music_segment(
                    pool_id, row["duration_seconds"], avoid_item_ids=tuple(used)
                )
                if not music or music["pool_id"] != pool_id or not music.get("item_id") or music["item_id"] in used:
                    row["message"] = "共享音乐库未返回能使用的曲目，补齐后再批量导出。"
                    continue
            except Exception as error:
                row["message"] = f"共享音乐接口不可用：{error}。补齐后再批量导出。"
                continue
            used.append(music["item_id"])
            music_entries.append({"placed": row, "music": music})
        if music_entries and not uncertainty and not context.is_canceled():
            context.report(f"正在批量核对并配乐 · {len(music_entries)} 项", None)
            try:
                if len(music_entries) == 1:
                    only = music_entries[0]
                    music_results = {
                        only["placed"]["key"]: _timed_request(
                            "music", "新增配乐写入回执", session=session,
                            reference=payload["reference"], placed=only["placed"], music=only["music"]
                        )
                    }
                else:
                    music_results = _timed_request(
                        "music_batch", "批量新增配乐写入回执", session=session,
                        reference=payload["reference"], entries=music_entries
                    )
            except Exception as error:
                music_results = {entry["placed"]["key"]: {
                    "music": "pending", "message": f"A2 写入状态未确认：{error}", "recovery_unconfirmed": True,
                } for entry in music_entries}
            for entry in music_entries:
                row = entry["placed"]
                result = music_results.get(row["key"]) or {"music": "pending", "message": "未返回配乐结果。"}
                row.update(result)
                uncertainty |= bool(result.get("recovery_unconfirmed"))
        jobs = {task["key"]: task for task in payload["tasks"]}
        subtitle_entries = []
        align_subtitles = payload.get("align_subtitles", False)
        alignment_runner = _subtitle_alignment_runner(context) if align_subtitles else None
        eligible_sub_rows = []
        for row in rows:
            task = jobs[row["key"]]
            if row["state"] != "placed" or "subtitle_cues" not in task:
                continue
            row["subtitle"] = "pending"
            if not (task.get("subtitle_text") if align_subtitles else task["subtitle_cues"]):
                row["subtitle_note"] = "没有已核对的字幕。"
                continue
            eligible_sub_rows.append((row, task))

        fps = data["reference"]["fps"]
        # Pipeline 1-ahead FFmpeg audio decoding on CPU while GPU runs alignment (bit-exact PCM, 0 precision loss).
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="btv-audio-prefetch") as prefetcher:
            def _schedule_prefetch(item_index):
                if not align_subtitles or item_index >= len(eligible_sub_rows) or context.is_canceled():
                    return None
                next_row, next_task = eligible_sub_rows[item_index]
                try:
                    tdir = Path(next_task["task_dir"]).resolve(strict=True)
                    out_dir = (tdir / next_task["output_folder_name"]).resolve()
                    if out_dir.parent == tdir and _aligned_cache_path(next_task, next_row, fps, out_dir).is_file():
                        return None
                except Exception:
                    return None
                return prefetcher.submit(_decode_placed_audio, next_task, next_row, fps, context)

            pending_audio = _schedule_prefetch(0) if len(eligible_sub_rows) > 1 else None
            for idx, (row, task) in enumerate(eligible_sub_rows):
                if context.is_canceled():
                    row["subtitle_note"] = "本批已取消后续工作，字幕未写出。"
                    continue
                prefetched = None
                if pending_audio is not None:
                    try:
                        prefetched = pending_audio.result()
                    except Exception:
                        prefetched = None
                pending_audio = _schedule_prefetch(idx + 1)
                try:
                    with timing_task(task.get("task_id")), measure("生成并保存任务字幕"):
                        path, cues = _write_placed_subtitles(
                            task, row["cut_frames"], fps,
                            skipped_cuts=row.get("skipped_cuts", ()),
                            aligned_row=row if align_subtitles else None, context=context,
                            alignment_runner=alignment_runner, prefetched_audio=prefetched,
                        )
                    row["srt"] = str(path)
                    row["subtitle"] = "saved"
                    if uncertainty:
                        row["subtitle_note"] = "前一次写入或恢复未确认，已保存 SRT，未继续写入时间线。"
                        continue
                    info = path.stat()
                except Exception as error:
                    row["subtitle_note"] = f"字幕处理未完成：{error}"
                    continue
                subtitle_entries.append({"task_dir": task["task_dir"], "source": str(path),
                                         "fingerprint": {"size": info.st_size, "mtime_ns": info.st_mtime_ns},
                                         "placed": row, "cues": cues})
        if subtitle_entries and not context.is_canceled():
            context.report(f"正在对齐达芬奇字幕 · {len(subtitle_entries)} 项", None)
            try:
                subtitle_results = _send_subtitles(payload["reference"], subtitle_entries, fps, session=session)
            except Exception as error:
                subtitle_results = {entry["placed"]["key"]: {
                    "subtitle_note": f"字幕写入状态未确认：{error}", "recovery_unconfirmed": True,
                } for entry in subtitle_entries}
            for entry in subtitle_entries:
                row = entry["placed"]
                result = subtitle_results[row["key"]]
                row.update(result)
                uncertainty |= bool(result.get("recovery_unconfirmed"))
        elif subtitle_entries:
            for entry in subtitle_entries:
                entry["placed"]["subtitle_note"] = "本批已取消后续工作，SRT 已保存。"
        if slots and not uncertainty and not context.is_canceled():
            try:
                reserved = _timed_request("number_slots", "扫描已放置任务之间的缺号", session=session,
                                          reference=payload["reference"], **slots)
                numbers.update(reserved["numbers"])
                slot_note = reserved["summary"]
            except Exception as error:
                slot_note = f"补缺号结果未确认：{error}"
                uncertainty = True
    placed = sum(row["state"] == "placed" for row in rows)
    pending = sum(row.get("music") == "pending" for row in rows)
    summary = f"已放置 V1／A1 {placed} 项，待补配乐 {pending} 项，未放置 {len(rows) - placed} 项"
    if numbers:
        summary += "，已占号 " + "、".join(map(str, sorted(numbers)))
    if slot_note:
        summary += f"。{slot_note}"
    subtitles = [row for row in rows if row.get("subtitle")]
    if subtitles:
        aligned = sum(row["subtitle"] == "placed" for row in subtitles)
        summary += f"，字幕已对齐 {aligned} 项"
        if aligned < len(subtitles):
            summary += f"，字幕待处理 {len(subtitles) - aligned} 项"
    if uncertainty:
        summary += "。有写入或恢复未确认，请先在 Resolve 核对"
    failed_by_reason = {}
    for row in rows:
        if row["state"] != "placed" or row.get("recovery_unconfirmed"):
            reason = row.get("message") if row["state"] != "placed" else row.get("subtitle_note") or row.get("message")
            task = jobs[row["key"]]
            failed_by_reason.setdefault(reason or "Resolve 未返回具体原因。", []).append(
                str(task.get("task_id") or row["label"])
            )
    failures = [f"任务 {'、'.join(ids)}：{reason}" for reason, ids in failed_by_reason.items()]
    result = {"summary": summary, "rows": rows, "reference": data["reference"], "failures": failures,
              "paths": [row["srt"] for row in rows if row.get("srt")]}
    context.report(summary, 100)
    if placed != len(rows) or uncertainty:
        raise BackgroundTaskResultError("\n".join([summary, *failures]), result)
    return result
