"""Move dropped videos or unpack archives into an explicit task root."""
import os
from pathlib import Path
import stat

from model.AppDataStorage import data_directory, data_file, data_io
from model.InventoryArchive import ARCHIVES, suffix, _unpack_zip_tar
from .engine import VIDEO_SUFFIXES


def accepts_file(path):
    return Path(path).suffix.lower() in VIDEO_SUFFIXES or bool(suffix(path))


def _stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _inside(path, root):
    if not path.resolve().is_relative_to(root):
        raise ValueError("目标路径超出任务根目录。")


def _publish(staged, destination, root):
    """Windows rename refuses existing targets, including collision races."""
    for number in range(1, 10001):
        target = destination if number == 1 else destination.with_name(
            f"{destination.stem} ({number}){destination.suffix}")
        _inside(target.parent, root)
        if target.exists() or target.is_symlink():
            continue
        try:
            data_io.rename(staged, target)
            return target
        except FileExistsError:
            continue
    raise ValueError("同名文件过多，无法导入。")


def _video(source, root, stage, initial, check, published):
    if source.resolve().parent == root:
        return "already", [str(source)], "文件已在任务根目录中，未重复移动。"
    staged = stage / "video"
    with data_file(source).open("rb") as incoming, data_file(staged).open("xb") as output:
        if _stamp(os.fstat(incoming.fileno())) != _stamp(initial):
            raise ValueError("导入前源文件已变化。")
        while block := incoming.read(1024 * 1024):
            check()
            output.write(block)
        if _stamp(os.fstat(incoming.fileno())) != _stamp(initial):
            raise ValueError("复制时源文件发生变化，原件保留。")
    check()
    if _stamp(source.lstat()) != _stamp(initial):
        raise ValueError("复制时源文件发生变化，原件保留。")
    target = _publish(staged, root / source.name, root)
    published.append(str(target))
    try:
        if _stamp(source.lstat()) != _stamp(initial):
            raise ValueError("原件已变化")
        data_file(source).unlink()
    except (OSError, ValueError) as error:
        return "copied", [str(target)], f"已保存到 {target}；原件未删除：{error}"
    return "moved", [str(target)], ""


def _archive(source, root, stage, initial, check, published):
    ext = suffix(source)
    if ext not in ARCHIVES:
        raise ValueError("当前支持 ZIP、7z 和 TAR 系列；此压缩格式未解压，原包保留。")
    with data_file(source).open("rb") as stream:
        if _stamp(os.fstat(stream.fileno())) != _stamp(initial):
            raise ValueError("导入前压缩包已变化。")
        if ext == ".7z":
            try:
                from model.InventorySevenZip import unpack_seven_zip
            except ImportError as error:
                raise ValueError("当前安装缺少7z解码依赖，请使用ZIP或TAR包；原压缩包保留。") from error
            unpack_seven_zip(stream, stage, check)
        else:
            _unpack_zip_tar(stream, stage, ext, check)
    check()
    if _stamp(source.lstat()) != _stamp(initial):
        raise ValueError("解压时压缩包发生变化，未导入，原包保留。")
    entries = sorted(stage.rglob("*"), key=lambda item: (len(item.parts), str(item)))
    # Validate the whole merge before publishing any archive files. The shared
    # decoder has already rejected traversal, links, encryption and size abuse.
    for entry in entries:
        check()
        target = root / entry.relative_to(stage)
        _inside(target.parent, root)
        if entry.is_dir() and target.exists() and not target.is_dir():
            raise ValueError(f"文件与解压目录重名，未导入：{target.name}")
        if entry.is_dir():
            _inside(target, root)
    added = []
    for entry in entries:
        check()
        target = root / entry.relative_to(stage)
        _inside(target.parent, root)
        if entry.is_dir():
            data_directory(target).ensure()
        else:
            target = _publish(entry, target, root)
            published.append(str(target))
            added.append(str(target))
    return "unpacked", added, "原压缩包保留。"


def import_files(paths, task_root, *, check=lambda: None, log=lambda _text: None, blocked_sources=()):
    if not str(task_root or "").strip() or not Path(task_root).is_absolute():
        raise ValueError("当前任务没有明确的绝对根目录，未导入。")
    root = Path(task_root).resolve()
    if not root.is_dir() or root == Path(root.anchor):
        raise ValueError("当前任务根目录不存在或无效，未导入。")
    result = {"root": str(root), "paths": [], "completed": [], "failed": []}
    blocked = {os.path.normcase(str(Path(path).resolve())) for path in blocked_sources}
    seen = set()
    for raw in paths:
        check()
        source = Path(raw).absolute()
        key = os.path.normcase(str(source.resolve()))
        if key in seen:
            continue
        seen.add(key)
        try:
            initial = source.lstat()
            if not stat.S_ISREG(initial.st_mode):
                raise ValueError("只接收本地普通视频文件和压缩包。")
            if source.suffix.lower() not in VIDEO_SUFFIXES and not suffix(source):
                raise ValueError("只接收视频和压缩包。")
            if source.suffix.lower() in VIDEO_SUFFIXES and key in blocked and source.resolve().parent != root:
                raise ValueError("此视频正在当前核对中使用，未移动，以免破坏已有片段定位。")
            log(f"正在导入 {source.name} → {root}")
            with data_io.TemporaryDirectory(prefix=".smart-import-", dir=str(root)) as temporary:
                stage = Path(temporary)
                action, added, note = (_archive if suffix(source) else _video)(
                    source, root, stage, initial, check, result["paths"])
            row = {"source": str(source), "action": action, "paths": added, "note": note}
            result["completed"].append(row)
            if action == "copied":
                result["failed"].append({"source": str(source), "error": note})
            log(f"已导入 {source.name}：{action}；{note}")
        except Exception as error:
            check()  # Cancellation propagates; already published files survive.
            result["failed"].append({"source": str(source), "error": str(error)})
            log(f"未完整导入 {source.name}：{error}")
    return result


def run_task_import(payload, context):
    from model.BackgroundTasks import BackgroundTaskResultError
    context.report("正在将拖入文件导入任务目录", None)
    def progress(message):
        context.report(message, None)
        context.log(message)
    result = import_files(payload["sources"], payload["task_root"],
                          check=context.check_canceled, log=progress,
                          blocked_sources=payload.get("blocked_sources", ()))
    if result["failed"]:
        raise BackgroundTaskResultError("部分文件未能导入；查看结果和日志。", result)
    return result
