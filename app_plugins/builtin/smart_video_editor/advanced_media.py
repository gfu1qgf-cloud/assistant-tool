"""Probe, compose and preview the editor's local supplemental tracks."""
from dataclasses import asdict
import json
import math
import os
from pathlib import Path
import re
import subprocess

from model.AppDataStorage import data_directory, data_file, data_io
from model.MediaStorage import CACHE_DIRECTORY, require_media_output
from model.MediaEncoding import filter_file_option
from model.node_workflow.render import resolve_tools
from .advanced_timeline import (MEDIA_TYPES, MIN_ITEM_MS, MIN_SOURCE_MS, MAX_MS, MAX_ITEMS, PROJECT_KEY,
                                _pack, active_tracks, main_spans, milliseconds, remap_tracks, new_id, Item)


def _probe(path, ffprobe):
    call = subprocess.run([ffprobe, "-v", "error", "-protocol_whitelist", "file,pipe",
                           "-show_entries", "format=duration:stream=codec_type,duration",
                           "-of", "json", str(path)], capture_output=True, timeout=20,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if call.returncode or len(call.stdout) > 1024 * 1024:
        raise ValueError(f"无法读取媒体：{Path(path).name}")
    return json.loads(call.stdout)


def _asset_duration(info, kind):
    if not isinstance(info, dict):
        raise ValueError("素材探测结果无效。")
    streams = [stream for stream in info.get("streams", ()) if stream.get("codec_type") == kind]
    if not streams:
        raise ValueError(f"选中的文件没有所需的{'音频' if kind == 'audio' else '视频'}轨。")
    for field in (streams[0].get("duration"), info.get("format", {}).get("duration")):
        value = milliseconds(field)
        if value and MIN_ITEM_MS <= value <= MAX_MS:
            return value
    raise ValueError("无法确定素材时长。")


_INTERVAL = re.compile(r"^(\d{2,3}):(\d\d):(\d\d)[,.](\d{3})\s+-->\s+(\d{2,3}):(\d\d):(\d\d)[,.](\d{3})(?:\s+.*)?$")


def _srt_records(path):
    from model.AppDataStorage import application_storage
    checked = application_storage().check(path)
    if checked.stat().st_size > 2 * 1024**2:
        raise ValueError("SRT 文件超过 2 MB。")
    content = data_file(checked).read_text(encoding="utf-8-sig")
    for block in re.split(r"\n[ \t]*\n", content.strip()):
        lines = block.splitlines()
        if lines and lines[0].strip().isdecimal():
            lines = lines[1:]
        match = _INTERVAL.fullmatch(lines[0].strip()) if lines else None
        if not match:
            raise ValueError("SRT 包含无法识别的时间行；未导入。")
        h, m, s, ms, h2, m2, s2, ms2 = map(int, match.groups())
        first, last = ((h * 60 + m) * 60 + s) * 1000 + ms, ((h2 * 60 + m2) * 60 + s2) * 1000 + ms2
        text = "\n".join(lines[1:]).strip()
        if not 0 <= first < last <= MAX_MS:
            raise ValueError("SRT 时间范围不正确。")
        if text and len(text) <= 1200:
            yield first, last, text
        elif len(text) > 1200:
            raise ValueError("SRT 单块过长，请先拆分。")


def load_track_media(payload, context):
    kind, start, limit = payload["kind"], payload["start"], payload["duration"]
    if kind in {"audio", "video"}:
        _, ffprobe = resolve_tools(payload.get("ffmpeg_path", ""))
    items = []
    for raw in payload["paths"]:
        context.check_canceled()
        path = Path(raw).expanduser().resolve(strict=True)
        if not path.is_file():
            raise ValueError("只支持选择本地文件。")
        if kind == "subtitle":
            if path.suffix.lower() != ".srt":
                raise ValueError("叠加字幕轨目前仅支持 UTF-8 SRT。")
            for first, last, text in _srt_records(path):
                at, end = start + first, min(start + last, limit)
                if end - at >= MIN_ITEM_MS:
                    items.append(Item(new_id(), at, end - at, text=text, placement="bottom"))
                    if len(items) > MAX_ITEMS:
                        raise ValueError("SRT 片段超出附加轨上限。")
        else:
            if path.suffix.lower() not in MEDIA_TYPES[kind]:
                raise ValueError(f"不支持该素材格式：{path.name}")
            length = 3000 if kind == "image" else _asset_duration(_probe(path, ffprobe), kind)
            if limit - start < MIN_ITEM_MS:
                break
            placed = min(length, limit - start)
            items.append(Item(new_id(), start, placed, str(path), source_length=length,
                              placement="corner" if kind in {"image", "video"} else "center"))
            start += placed
    if not items:
        raise ValueError("从播放头到主轨末尾没有可放入的素材或字幕。")
    return {"items": [asdict(item) for item in items]}


def _image_tile(path, max_width, max_height, target):
    from PIL import Image, ImageOps
    with Image.open(path) as image:
        if image.width * image.height > 50_000_000:
            raise ValueError("叠加图片超过 5000 万像素，请先缩小。")
        content = ImageOps.exif_transpose(image).convert("RGBA")
        content.thumbnail((max_width, max_height), Image.Resampling.LANCZOS)
        with data_file(target).atomic_writer(binary=True) as out:
            content.save(out, "PNG")


def _text_tile(text, width, height, compact, target):
    from PIL import Image, ImageDraw, ImageFont
    fonts = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
    candidates = [fonts / name for name in ("msyh.ttc", "simhei.ttf", "arial.ttf")]
    font_path = next((path for path in candidates if path.is_file()), None)
    nominal = max(18, round(min(height * (.047 if compact else .063), width * .077)))
    maximum = max(48, round(width * .85))
    for size in range(nominal, 7, -2):
        font = ImageFont.truetype(str(font_path), size) if font_path else ImageFont.load_default(size=size)
        rows = []
        for original in text.strip().splitlines():
            line = ""
            # Prefer boundaries between words; also wrap continuous CJK text.
            for part in re.findall(r"[a-zA-ZÀ-ž0-9]+|.", original):
                if line and font.getlength(line + part) > maximum:
                    rows.append(line.rstrip())
                    line = ""
                if font.getlength(part) > maximum:
                    for ch in part:
                        if line and font.getlength(line + ch) > maximum:
                            rows.append(line.rstrip())
                            line = ""
                        line += ch
                else:
                    line += part.lstrip() if not line else part
            rows.append(line)
        if len(rows) * (size + 4) < height * .78:
            break
    content = "\n".join(rows)
    image = Image.new("RGBA", (1, 1))
    stroke = max(1, size // 12)
    x0, y0, x1, y1 = ImageDraw.Draw(image).multiline_textbbox(
        (0, 0), content, font=font, spacing=4, stroke_width=stroke, align="center")
    padding = 4 + size // 6
    image = Image.new("RGBA", (max(1, math.ceil(x1 - x0 + padding * 2)),
                              max(1, math.ceil(y1 - y0 + padding * 2))))
    ImageDraw.Draw(image).multiline_text((padding - x0, padding - y0), content,
        font=font, spacing=4, align="center", fill=(255, 255, 255, 255),
        stroke_fill=(15, 20, 28, 255), stroke_width=stroke)
    with data_file(target).atomic_writer(binary=True) as out:
        image.save(out, "PNG")


class TrackCompositor:
    """Extend each existing primary segment before its one video encode."""

    def __init__(self, tracks, directory, ffmpeg, width, height, fps, cancelled):
        self.tracks, self.directory = tracks, Path(directory)
        self.width, self.height, self.fps = width, height, fps
        self.ffmpeg, self.ffprobe = resolve_tools(ffmpeg)
        self.cancelled = cancelled
        self.tiles, self.sources = {}, {}
        self.intervals = tuple((track.kind, sorted(track.items, key=lambda item: item.at))
                               for track in reversed(tracks))

    def _tile(self, kind, item):
        corner = item.placement == "corner"
        key = (kind, item.source, item.text, corner)
        if key not in self.tiles:
            target = self.directory / f"track_tile_{len(self.tiles)}.png"
            if kind == "image":
                width = round(self.width * (.4 if corner else 1))
                height = round(self.height * (.4 if corner else 1))
                _image_tile(item.source, width, height, target)
            else:
                _text_tile(item.text, self.width, self.height, kind == "subtitle" or corner, target)
            self.tiles[key] = str(target)
        return self.tiles[key]

    def _asset(self, path):
        if path not in self.sources:
            if self.cancelled():
                raise InterruptedError("用户已请求停止多轨渲染。")
            self.sources[path] = _probe(path, self.ffprobe)
        return self.sources[path]

    def segment(self, source, timing, base_extra, base_args):
        """Layer times use logical output ms; including a join never adds time."""
        logical_start, logical_end, frames = timing
        played = frames / self.fps
        logical_length = logical_end - logical_start
        extra = list(base_extra)
        pad = 1 + extra.count("-i")
        if "-filter_complex" in base_args:
            filters = [base_args[base_args.index("-filter_complex") + 1]]
            video = base_args[base_args.index("-map") + 1]
        else:
            filters = [f"[0:v:0]{base_args[base_args.index('-vf') + 1]}[base]"]
            video = "[base]"
        normal_audio = "aformat=sample_rates=48000:channel_layouts=stereo"
        has_voice = any(stream.get("codec_type") == "audio" for stream in self._asset(source).get("streams", ()))
        original = f"[0:a:0]asetpts=PTS-STARTPTS,{normal_audio},apad" if has_voice else "anullsrc=r=48000:cl=stereo"
        filters.append(f"{original},atrim=duration={played:.9f},asetpts=PTS-STARTPTS[mainvoice]")
        sounds = ["[mainvoice]"]
        fps = f"{self.fps:.3f}"
        for kind, items in self.intervals:
            for item in items:
                if item.at >= logical_end:
                    break
                first, end = max(item.at, logical_start), min(item.end, logical_end)
                if end <= first:
                    continue
                if self.cancelled():
                    raise InterruptedError("用户已请求停止多轨渲染。")
                a = (first - logical_start) * played / logical_length
                b = (end - logical_start) * played / logical_length
                original_offset = (item.source_in + first - item.at) / 1000
                d = b - a
                index, pad = pad, pad + 1
                if kind in {"audio", "video"}:
                    asset_length = _asset_duration(self._asset(item.source), kind)
                    if item.source_in + item.length > asset_length + 15:
                        raise ValueError(f"素材时长发生变化，请在多轨界面重新添加：{Path(item.source).name}")
                    extra += ["-protocol_whitelist", "file,pipe", "-ss", f"{original_offset:.9f}",
                              "-t", f"{d + .12:.9f}", "-i", item.source]
                else:
                    extra += ["-loop", "1", "-framerate", fps, "-t", f"{d + .12:.9f}", "-i", self._tile(kind, item)]
                if kind == "audio":
                    samples = round(a * 48000)
                    filters.append(f"[{index}:a:0]{normal_audio},atrim=duration={d:.9f},asetpts=PTS-STARTPTS,"
                                   f"volume={item.gain / 100:.3f},adelay={samples}S:all=1,"
                                   f"apad,atrim=duration={played:.9f}[ta{index}]")
                    sounds.append(f"[ta{index}]")
                    continue
                chain = "format=rgba"
                if kind == "video":
                    corner = item.placement == "corner"
                    w = max(2, round(self.width * (.4 if corner else 1)))
                    h = max(2, round(self.height * (.4 if corner else 1)))
                    chain = f"scale={w}:{h}:force_original_aspect_ratio=decrease,setsar=1,{chain}"
                chain += f",fps={fps},trim=duration={d:.9f},setpts=PTS-STARTPTS+{a:.9f}/TB"
                x, y = ("W-w-W*0.04", "H*0.05") if item.placement == "corner" else (
                    "(W-w)/2", "H-h-H*0.09" if item.placement == "bottom" else "(H-h)/2")
                if item.placement == "cover":
                    x, y = "(W-w)/2", "(H-h)/2"
                filters.append(f"[{index}:v:0]{chain}[tv{index}]")
                filters.append(f"{video}[tv{index}]overlay=x={x}:y={y}:eof_action=pass:repeatlast=0:"
                               f"enable='gte(t,{max(0, a-1e-6):.9f})*lt(t,{b-1e-6:.9f})'[canvas{index}]")
                video = f"[canvas{index}]"
        audio = sounds[0]
        if len(sounds) > 1:
            filters.append("".join(sounds) + f"amix=inputs={len(sounds)}:duration=first:normalize=0,"
                           "alimiter=limit=0.97:level=0:latency=1[mix]")
            audio = "[mix]"
        if pad > 96:
            raise ValueError("同一切段内的媒体输入过多；请减少重叠素材后再渲染。")
        filter_path = self.directory / "layers.ffgraph"
        data_file(filter_path).write_text(";\n".join(filters), encoding="utf-8")
        # FFmpeg 9 removed the legacy script flag; share the compatibility gate.
        return extra, ["-filter_complex_threads", "2", filter_file_option(self.ffmpeg), str(filter_path),
                       "-map", video, "-map", audio]


def preview_path(task, token):
    if not re.fullmatch("[a-f0-9]{32}", token):
        raise ValueError("预览标识无效。")
    return Path(task["task_dir"]) / CACHE_DIRECTORY / "smart-edit-preview" / token / "preview.mp4"


def _preview_task(task, path, start, stop):
    spans, clips, mapping = main_spans(task), [], []
    cursor = 0
    for span in spans:
        first, last = max(start, span.at), min(stop, span.end)
        if last - first < MIN_SOURCE_MS:
            continue
        source = span.first + first - span.at
        clips.append(dict(task["clips"][span.clip_index], export_order=len(clips), source_index=len(clips),
                          kept_ranges=[[source / 1000, (source + last - first) / 1000]]))
        mapping.append((first, last, cursor))
        cursor += last - first
    if not clips:
        raise ValueError("播放头附近没有可播放区间。")
    preview = dict(task, output_dir=str(path.parent), clips=clips)
    preview[PROJECT_KEY] = _pack(remap_tracks(active_tracks(task, spans), mapping), main_spans(preview))
    return preview, cursor, mapping[0][0]


def render_preview(payload, context):
    from model.BackgroundTasks import BackgroundTaskCanceled
    from model.TaskDeliveryBackground import version_of
    from .engine import _export_task, _resolve_ffmpeg, normalize_smart_video_editor_settings
    task, token = payload["task"], payload["token"]
    path = preview_path(task, token)
    started = False
    try:
        context.check_canceled()
        for source, version in payload["versions"].items():
            if version_of(source) != version:
                raise ValueError(f"排队期间素材变化：{Path(source).name}")
        sliced, length, timeline_start = _preview_task(task, path, payload["start"], payload["stop"])
        require_media_output(path)
        data_directory(path.parent).ensure(parents=True, exist_ok=False)
        started = True
        settings = normalize_smart_video_editor_settings(dict(payload["settings"], export_mode="video_only"))
        result = _export_task(sliced, settings, _resolve_ffmpeg(settings),
            lambda message: context.report(message, None), context.is_canceled,
            output_basename="preview", generate_srt=False, preview_max_edge=840)
        context.check_canceled()
        return {"preview": result["video"], "duration": length / 1000, "timeline_start_ms": timeline_start}
    except InterruptedError as error:
        if started:
            data_io.rmtree(path.parent, ignore_errors=True)
        raise BackgroundTaskCanceled(str(error)) from error
    except BaseException:
        if started:
            data_io.rmtree(path.parent, ignore_errors=True)
        raise
