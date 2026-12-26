"""Move each local file into its own newly created sibling folder."""
from pathlib import Path
import stat

from model.AppDataStorage import data_directory
from model.BackgroundTasks import BackgroundTaskResultError
from model.PrivateDataCatalog import no_reparse
from model.ProtectedStorage import StorageUnavailable
from model.TaskFileDrop import local_file_stamp, move_previewed_file, validate_resource_filename


def _directory_identity(path, boundary):
    info = no_reparse(path, boundary).lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("文件夹已变化，未移动文件。")
    return info.st_dev, info.st_ino


def wrap_file(path, check=lambda: None):
    source = Path(path)
    if not source.is_absolute():
        raise ValueError("只接收本地文件。")
    check()
    source = no_reparse(source, source.anchor)
    stamp = local_file_stamp(source)
    parent = source.parent
    parent_id = _directory_identity(parent, parent.anchor)
    stem = validate_resource_filename(source.stem.rstrip(" .") or "文件")

    def verify_parent():
        if _directory_identity(parent, parent.anchor) != parent_id:
            raise ValueError("原文件所在目录已变化，未移动文件。")

    for number in range(1, 10001):
        check()
        verify_parent()
        folder = parent / (stem if number == 1 else f"{stem} ({number})")
        try:
            folder.lstat()
        except FileNotFoundError:
            pass
        else:
            continue
        try:
            data_directory(folder).ensure(parents=False, exist_ok=False)
        except FileExistsError:
            continue
        created_id = _directory_identity(folder, parent)

        def verify():
            verify_parent()
            if _directory_identity(folder, parent) != created_id:
                raise ValueError("新建文件夹已变化，未移动文件。")

        moved = False
        try:
            target, note = move_previewed_file(source, folder, stamp, verify, check)
            moved = True
            return target, note
        finally:
            if not moved:
                try:
                    # Remove only the empty directory this operation just made.
                    verify()
                    data_directory(folder).remove()
                except (OSError, ValueError):
                    pass
    raise ValueError("同名文件夹过多，原文件没有移动。")


def run_file_wrap(payload, context):
    files = tuple(dict.fromkeys(map(Path, payload["files"])))
    result = {"paths": [], "failures": [], "completed": 0, "brief": "封装完成"}
    for index, path in enumerate(files, 1):
        context.check_canceled()
        context.report(f"封装文件 {index}/{len(files)} · {path.name}", (index - 1) * 100 // len(files))
        try:
            target, note = wrap_file(path, context.check_canceled)
        except StorageUnavailable:
            raise
        except (OSError, ValueError) as error:
            message = f"{path.name}：{error}"
            result["failures"].append(message)
            context.log(message)
            continue
        result["paths"].append(str(target))
        if note:
            result["failures"].append(f"{path.name}：{note}")
            context.log(result["failures"][-1])
        else:
            result["completed"] += 1
    result["summary"] = f"已将 {result['completed']} 个文件移入各自的同名文件夹。"
    if result["failures"]:
        result["summary"] += f" {len(result['failures'])} 项未完成，请查看详情。"
    context.log(result["summary"])
    if result["failures"]:
        raise BackgroundTaskResultError(result["summary"], result)
    return result
