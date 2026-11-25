"""Move explicitly dropped local files into one bound task directory."""
import errno
import os
from pathlib import Path
import shutil
import stat

from model.AppDataStorage import application_storage, data_directory, data_file, data_io
from model.BackgroundTasks import BackgroundTaskResultError
from model.InventoryArchive import ARCHIVE_ERRORS, decode_archive, finish_download, suffix as archive_suffix
from model.TaskReferenceDownloader import safe_path_component, task_directory_for


KEEP_ARCHIVE_FOLDERS_KEY = "task_drop_keep_archive_folders"


def task_drop_directory(project, task_type, task_id):
    root = Path(project).resolve()
    expected = root / safe_path_component(task_type, "任务类型") / safe_path_component(task_id, "任务序号")
    if task_directory_for(root, task_type, task_id) != expected:
        raise ValueError("任务目录被链接到其他位置，未移动文件。")
    return expected


def _stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _same_file(path, initial):
    if _stamp(path.lstat()) != _stamp(initial):
        raise ValueError("拖入的源文件已变化，原件保留。")


def _rename_file(source, target):
    if os.name == "nt":
        # Windows rename is atomic and refuses an existing target.
        data_io.rename(source, target)
    else:
        # Keep the same no-overwrite guarantee in source tests on Unix.
        data_io.link(source, target)
        data_file(source).unlink()


def _publish(source, root, name, verify, check, next_numbers=None):
    compound = archive_suffix(name)
    suffix = name[-len(compound):] if compound else Path(name).suffix
    stem = name[:-len(suffix)] if suffix else name
    key = name.casefold()
    start = 1 if next_numbers is None else next_numbers.get(key, 1)
    for sequence in range(start, start + 10000):
        check()
        verify()
        target = root / (name if sequence == 1 else f"{stem} ({sequence}){suffix}")
        if target.exists() or target.is_symlink():
            continue
        try:
            _rename_file(source, target)
            if next_numbers is not None:
                next_numbers[key] = sequence + 1
            return target
        except FileExistsError:
            continue
    raise ValueError("同名文件过多，未移动源文件。")


def _move_file(source, root, initial, verify, check):
    _same_file(source, initial)
    try:
        return _publish(source, root, source.name, verify, check), ""
    except OSError as error:
        if error.errno != errno.EXDEV and getattr(error, "winerror", None) != 17:
            raise

    # Cross-volume drops copy into a private staging folder first. Never
    # remove the source until the complete file is published in the target.
    if shutil.disk_usage(root).free < initial.st_size:
        raise OSError("任务目录所在磁盘空间不足，原件保留。")
    application_storage().check_capacity(root, initial.st_size)
    with data_io.TemporaryDirectory(prefix=".task-drop-", dir=str(root)) as staging:
        staged = Path(staging) / "file"
        copied = 0
        with data_file(source).open("rb") as incoming, data_file(staged).open("xb") as output:
            if _stamp(os.fstat(incoming.fileno())) != _stamp(initial):
                raise ValueError("源文件已变化，原件保留。")
            while block := incoming.read(1024 * 1024):
                check()
                copied += len(block)
                if copied > initial.st_size or output.write(block) != len(block):
                    raise OSError("未完整写入，原件保留。")
        if copied != initial.st_size:
            raise OSError("未完整写入，原件保留。")
        os.utime(staged, ns=(initial.st_atime_ns, initial.st_mtime_ns))
        _same_file(source, initial)
        target = _publish(staged, root, source.name, verify, check)
    try:
        check()
        verify()
        _same_file(source, initial)
        data_file(source).unlink()
    except (OSError, ValueError) as error:
        return target, f"已放到任务目录，未删除原件：{error}"
    return target, ""


def _unpack_flat(archive, root, verify, check):
    outputs = []
    try:
        initial = archive.lstat()
        if not stat.S_ISREG(initial.st_mode):
            raise ValueError("压缩包不是普通文件。")
        verify()
        with data_io.TemporaryDirectory(prefix=".task-unpack-", dir=str(root)) as temporary:
            stage = Path(temporary)
            with data_file(archive).open("rb") as stream:
                if _stamp(os.fstat(stream.fileno())) != _stamp(initial):
                    raise ValueError("压缩包已变化。")
                decode_archive(stream, stage, archive_suffix(archive), check)
            # Even CRC failures after the last stored member stay inside staging.
            _same_file(archive, initial)
            next_numbers = {}
            for member in sorted(stage.rglob("*")):
                check()
                if member.is_file():
                    outputs.append(_publish(member, root, member.name, verify, check, next_numbers))
        check()
        verify()
        _same_file(archive, initial)
        data_file(archive).unlink()
        return outputs, ""
    except ARCHIVE_ERRORS as error:
        progress = f"已解出 {len(outputs)} 个文件；" if outputs else ""
        return [*outputs, archive], f"{archive.name}：{progress}未完整解压或未能删除，压缩包保留。{error}"


def run_task_file_drop(payload, context):
    project = Path(payload["project_root"])
    root = Path(payload["task_dir"])
    if not project.is_absolute() or not root.is_absolute() or not project.is_dir():
        raise ValueError("已加载的项目目录不可用，未移动文件。")
    task_type, task_id = payload["task_type"], payload["task_id"]
    project_info = project.stat()

    def verify():
        current = project.stat()
        if (current.st_dev, current.st_ino) != (project_info.st_dev, project_info.st_ino):
            raise ValueError("已加载的项目目录已被替换，未继续移动文件。")
        if project.resolve() != project or task_drop_directory(project, task_type, task_id) != root:
            raise ValueError("任务目录已变化，未继续移动文件。")

    verify()
    paths, notes, failures = [], [], []
    moved = extracted = already = 0
    sources = payload["sources"]
    keep_folders = payload.get("keep_archive_folders") is True
    seen = set()
    for index, value in enumerate(sources, 1):
        context.check_canceled()
        source = Path(value)
        context.report(f"{index}/{len(sources)} · {source.name}", (index - 1) * 100 // len(sources))
        try:
            if not source.is_absolute():
                raise ValueError("只接收绝对路径的本地文件。")
            initial = source.lstat()
            if (not stat.S_ISREG(initial.st_mode) or source.suffix.casefold() in {".lnk", ".url"}
                    or getattr(initial, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
                raise ValueError("只接收普通文件，文件夹、快捷链接和占位文件未移动。")
            source = source.resolve(strict=True)
            if source in seen:
                continue
            seen.add(source)
            verify()
            if source.parent != root:
                data_directory(root).ensure()
                target, note = _move_file(source, root, initial, verify, context.check_canceled)
                moved += 1
                if note:
                    notes.append(f"{source.name}：{note}")
            else:
                target = source
                already += 1
            if not archive_suffix(target):
                paths.append(str(target))
                continue
            verify()
            if keep_folders:
                messages = []
                unpacked_path, unpacked = finish_download(target, True, log=messages.append, cancelled=context.is_canceled)
                unpacked_paths = [unpacked_path]
                note = "" if unpacked else (messages[-1] if messages else f"{source.name}：原包已保留。")
            else:
                unpacked_paths, note = _unpack_flat(target, root, verify, context.check_canceled)
            extracted += int(not note)
            paths.extend(map(str, unpacked_paths))
            if note:
                notes.append(note)
        except (OSError, ValueError, RuntimeError) as error:
            failures.append(f"{source.name}：{error}")
    context.check_canceled()
    summary = f"任务 {task_id}：移入 {moved} 项，解压 {extracted} 包，已在目录中 {already} 项"
    if failures or notes:
        summary += f"；{len(failures)} 项未移入，{len(notes)} 项请查看详情"
    result = {"summary": summary, "paths": paths, "failures": failures, "notes": notes}
    for line in (*notes, *failures):
        context.log(line)
    context.log(summary)
    if failures or notes:
        raise BackgroundTaskResultError(summary, result)
    return result
