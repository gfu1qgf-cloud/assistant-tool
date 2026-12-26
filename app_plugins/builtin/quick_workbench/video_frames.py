"""Save only the first displayed frame of a local video, without overwriting."""
import stat
from pathlib import Path

from model.AppDataStorage import application_storage, data_file, data_io
from model.BackgroundTasks import BackgroundTaskResultError
from model.MediaThumbnail import resolve_thumbnail_ffmpeg
from model.PrivateDataCatalog import no_reparse
from model.ProtectedStorage import StorageUnavailable
from model.video_retrieval.frames import VIDEO_SUFFIXES, run_process
from .images import _publish_file, _stamp


VIDEO_EXTENSIONS = VIDEO_SUFFIXES | {".ts", ".ogv"}
_VIDEO_FORMATS = "mov,matroska,webm,avi,flv,asf,mpegts,mpeg,mpegvideo,m4v,ogg"
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _source_stamp(source):
    info = no_reparse(source, source.anchor).lstat()
    if not stat.S_ISREG(info.st_mode) or not info.st_size:
        raise ValueError("请选择非空的本地视频文件。")
    if application_storage().check(source) != source:
        raise ValueError("视频路径已变化。")
    return _stamp(info)


def extract_first_frame(path, ffmpeg, check=lambda: None):
    source = Path(path)
    if not source.is_absolute() or source.suffix.casefold() not in VIDEO_EXTENSIONS:
        raise ValueError("请选择本地视频文件。")
    check()
    initial = _source_stamp(source)

    def canceled():
        check()  # Raises the host's normal cancellation exception.
        return False

    with data_io.TemporaryDirectory(prefix=".quick-frame-", dir=str(source.parent)) as temporary:
        stage = Path(temporary) / "frame.png"
        try:
            # No seek or scene filtering: a black first frame is still the
            # first frame. Uppercase V excludes artwork attached to the video.
            run_process([ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-n",
                         "-protocol_whitelist", "file,pipe", "-format_whitelist", _VIDEO_FORMATS,
                         "-threads", "1", "-max_pixels", "48000000", "-i", str(source),
                         "-map", "0:V:0", "-frames:v", "1", "-an", "-sn", "-dn",
                         "-c:v", "png", "-threads", "1", "-f", "image2", "-update", "1", str(stage)],
                        canceled=canceled, timeout=25)
        except StorageUnavailable:
            raise
        except TimeoutError as error:
            raise TimeoutError("读取首帧超时，原视频保留。") from error
        except RuntimeError as error:
            raise ValueError(f"无法解码首帧：{error}") from error

        if not stage.is_file():
            raise ValueError("视频中没有可保存的画面。")
        with data_file(stage).open("rb") as stream:
            if stream.read(len(_PNG_SIGNATURE)) != _PNG_SIGNATURE:
                raise ValueError("未生成有效的首帧图片。")
        for number in range(1, 10001):
            check()
            suffix = "" if number == 1 else f" ({number})"
            target = source.with_name(f"{source.stem}_首帧{suffix}.png")
            if target.exists() or target.is_symlink():
                continue
            if _source_stamp(source) != initial:
                raise ValueError("视频在读取时已变化，未保存。")
            try:
                _publish_file(stage, target)
            except FileExistsError:
                continue
            return target
    raise ValueError("同名图片太多，未保存。")


def run_video_first_frames(payload, context):
    ffmpeg = resolve_thumbnail_ffmpeg()
    if not ffmpeg:
        raise ValueError("找不到程序的 FFmpeg，无法提取首帧。")
    files = tuple(dict.fromkeys(payload["files"]))
    result = {"paths": [], "failures": [], "completed": 0, "brief": "首帧已保存"}
    for index, path in enumerate(files, 1):
        context.check_canceled()
        context.report(f"提取首帧 {index}/{len(files)} · {Path(path).name}", (index - 1) * 100 // len(files))
        try:
            image = extract_first_frame(path, ffmpeg, context.check_canceled)
        except StorageUnavailable:
            raise
        except (OSError, ValueError) as error:
            message = f"{Path(path).name}：{error}"
            result["failures"].append(message)
            context.log(message)
        else:
            result["paths"].append(str(image))
            result["completed"] += 1
    result["summary"] = f"已保存 {result['completed']} 张首帧 PNG，原视频未修改。"
    if result["failures"]:
        result["summary"] += f" {len(result['failures'])} 个视频未完成。"
    context.log(result["summary"])
    if result["failures"]:
        raise BackgroundTaskResultError(result["summary"], result)
    return result
