"""Convert a local WebM to a Resolve-compatible lossless QuickTime file."""
from fractions import Fraction
import json
from pathlib import Path
import time

from model.AppDataStorage import data_io
from model.BackgroundTasks import BackgroundTaskResultError
from model.MediaStorage import require_media_output, require_media_space
from model.ProtectedStorage import StorageUnavailable
from model.video_retrieval.frames import resolve_tools, run_process
from .images import _publish_file
from .video_frames import _source_stamp


WEBM_EXTENSIONS = frozenset({".webm"})
WEBM_DECODERS = {"vp8": "libvpx", "vp9": "libvpx-vp9", "av1": None}
EIGHT_BIT_FORMATS = frozenset({
    "yuv420p", "yuv422p", "yuv444p", "yuva420p", "yuva422p", "yuva444p",
    "yuvj420p", "yuvj422p", "yuvj444p", "gray", "gbrp", "gbrap",
})
MAX_PIXELS = 48_000_000


def _probe(path, ffprobe, format_names, canceled):
    output, _ = run_process([
        ffprobe, "-v", "error", "-protocol_whitelist", "file,pipe",
        "-format_whitelist", format_names, "-max_pixels", str(MAX_PIXELS),
        "-show_entries", "stream=index,codec_type,codec_name,pix_fmt,width,height,time_base,nb_frames"
        ":stream_tags=alpha_mode:stream_disposition=attached_pic:format=duration",
        "-of", "json", str(path),
    ], canceled=canceled, timeout=30)
    value = json.loads(output)
    streams = value.get("streams", [])
    videos = [stream for stream in streams if stream.get("codec_type") == "video"
              and not stream.get("disposition", {}).get("attached_pic")]
    audio = [stream for stream in streams if stream.get("codec_type") == "audio"]
    if len(videos) != 1:
        raise ValueError("需要恰好一条有效视频轨道，未丢弃或猜选轨道。")
    return videos[0], audio, value.get("format", {}).get("duration")


def convert_webm_to_mov(path, ffmpeg, ffprobe, check=lambda: None):
    source = Path(path)
    if not source.is_absolute() or source.suffix.casefold() not in WEBM_EXTENSIONS:
        raise ValueError("请选择本地 WebM 视频。")
    check()
    initial = _source_stamp(source)
    require_media_output(source.parent)
    next_space_check = 0

    def canceled():
        nonlocal next_space_check
        check()
        now = time.monotonic()
        if now >= next_space_check:
            require_media_space(source.parent)
            next_space_check = now + 1
        return False

    with data_io.TemporaryDirectory(prefix=".quick-mov-", dir=str(source.parent)) as temporary:
        # Do not expose a half-written .mov to task-folder scans.
        stage = Path(temporary) / "video.partial"
        try:
            video, audio, duration = _probe(source, ffprobe, "matroska,webm", canceled)
            codec = video.get("codec_name")
            if codec not in WEBM_DECODERS:
                raise ValueError("只支持 VP8、VP9 或 AV1 的 WebM 视频。")
            pixel_format = video.get("pix_fmt", "")
            if pixel_format not in EIGHT_BIT_FORMATS:
                raise ValueError(f"当前无损 MOV 不支持源视频像素格式 {pixel_format or '未知'}，未强制降位。")
            width, height = video.get("width", 0), video.get("height", 0)
            if not 0 < width * height <= MAX_PIXELS:
                raise ValueError("视频分辨率无效或超出转换上限。")
            alpha = (pixel_format.startswith(("yuva", "gbra")) or
                     str(video.get("tags", {}).get("alpha_mode", "")) == "1")
            decoder = WEBM_DECODERS[codec] if alpha else None
            if alpha and decoder is None:
                raise ValueError("此 WebM 的透明通道无法可靠读取，未生成不透明替代品。")
            packed_format = "argb" if alpha else "rgb24"
            try:
                time_base = Fraction(video["time_base"])
                if not 0 < time_base <= 1:
                    raise ValueError
            except (KeyError, TypeError, ValueError, ZeroDivisionError):
                raise ValueError("源视频时间基无效，未强制改帧率。") from None
            try:
                timeout = min(14400, max(120, float(duration) * 8 + 60))
            except (TypeError, ValueError):
                timeout = 3600
            run_process([
                ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-xerror", "-n",
                "-protocol_whitelist", "file,pipe", "-format_whitelist", "matroska,webm",
                "-max_pixels", str(MAX_PIXELS), "-noautorotate",
                *(["-c:v", decoder] if decoder else []), "-i", str(source),
                "-map", f"0:{video['index']}", "-map", "0:a?", "-sn", "-dn",
                "-c:v", "qtrle", "-pix_fmt", packed_format, "-fps_mode", "passthrough",
                "-enc_time_base", f"{time_base.numerator}:{time_base.denominator}",
                "-c:a", "pcm_f32le", "-movflags", "+faststart", "-f", "mov", str(stage),
            ], canceled=canceled, timeout=timeout)
            saved, saved_audio, _ = _probe(stage, ffprobe, "mov", canceled)
        except TimeoutError as error:
            raise TimeoutError("转换 WebM 超时，未保存半成品。") from error
        except RuntimeError as error:
            raise ValueError(f"无法转换 WebM：{error}") from error

        if (saved.get("codec_name") != "qtrle" or saved.get("pix_fmt") != packed_format
                or (saved.get("width"), saved.get("height")) != (width, height)
                or not str(saved.get("nb_frames", "")).isdigit() or int(saved["nb_frames"]) < 1
                or len(saved_audio) != len(audio)
                or any(track.get("codec_name") != "pcm_f32le" for track in saved_audio)):
            raise ValueError("输出的画面、透明通道或音轨未通过核对，未保存。")

        for number in range(1, 10001):
            check()
            suffix = "" if number == 1 else f" ({number})"
            target = source.with_name(f"{source.stem}{suffix}.mov")
            if target.exists() or target.is_symlink():
                continue
            if _source_stamp(source) != initial:
                raise ValueError("源视频在转换时已变化，未保存结果。")
            try:
                _publish_file(stage, target)
            except FileExistsError:
                continue
            return target
    raise ValueError("同名 MOV 太多，未保存。")


def run_webm_to_mov(payload, context):
    try:
        ffmpeg, ffprobe = resolve_tools()
    except FileNotFoundError as error:
        raise ValueError("无法转换为 MOV：需要程序附带的 FFmpeg 和 FFprobe。") from error
    files = tuple(dict.fromkeys(payload["files"]))
    result = {"paths": [], "failures": [], "completed": 0, "brief": "MOV 已保存"}
    for index, path in enumerate(files, 1):
        context.check_canceled()
        name = Path(path).name
        context.report(f"转换 MOV {index}/{len(files)} · {name}", None)
        try:
            target = convert_webm_to_mov(path, ffmpeg, ffprobe, context.check_canceled)
        except StorageUnavailable:
            raise
        except (OSError, ValueError) as error:
            message = f"{name}：{error}"
            result["failures"].append(message)
            context.log(message)
        else:
            result["paths"].append(str(target))
            result["completed"] += 1
        context.report(f"已处理 {index}/{len(files)} 个 WebM", index * 100 // len(files))
    result["summary"] = f"已保存 {result['completed']} 个 MOV，原 WebM 未修改。"
    if result["failures"]:
        result["summary"] += f" {len(result['failures'])} 个视频未完成。"
    context.log(result["summary"])
    if result["failures"]:
        raise BackgroundTaskResultError(result["summary"], result)
    return result
