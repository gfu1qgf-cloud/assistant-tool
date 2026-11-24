"""Move or permanently delete selected files within explicitly configured libraries."""
import logging
from pathlib import Path
import uuid

from model.AppDataStorage import application_storage, data_directory, data_file, data_io


def delete_library_files(paths, roots, progress, cancelled, *, suffixes, retained_folder,
                         media_label, permanent=False, expected_stats=None):
    storage = application_storage()
    roots = [storage.check(Path(root).expanduser()).resolve() for root in roots]
    deleted, moved, failures, failure_reasons = [], [], [], []
    batch = "批次-" + uuid.uuid4().hex[:12]
    number_processed = 0
    for number, raw in enumerate(paths, 1):
        if cancelled():
            break
        try:
            path = storage.check(raw)
            if path.is_symlink() or not path.is_file():
                raise OSError(f"原{media_label}不存在、不是文件或是符号链接")
            resolved = path.resolve()
            matches = [root for root in roots if root in resolved.parents]
            if not matches or retained_folder in resolved.parts:
                raise OSError(f"{media_label}不在当前选定的库内")
            if path.suffix.lower() not in suffixes:
                raise OSError(f"不是支持的{media_label}文件")
            if expected_stats is not None:
                stat = path.stat()
                if (stat.st_size, stat.st_mtime_ns) != tuple(expected_stats[raw]):
                    raise OSError(f"原{media_label}已改变，请更新索引后重新选择")
            if permanent:
                data_file(path).remove()
            else:
                root = max(matches, key=lambda candidate: len(candidate.parts))
                deleted_root = storage.check(root / retained_folder)
                if deleted_root.resolve() != deleted_root:
                    raise OSError("已删除文件夹指向其他位置，已停止移动")
                target = deleted_root / batch / resolved.relative_to(root)
                if not target.resolve().is_relative_to(deleted_root):
                    raise OSError("保留位置超出已删除文件夹")
                data_directory(target.parent).ensure(parents=True, exist_ok=True)
                target = storage.check(target)
                if not target.resolve().is_relative_to(deleted_root):
                    raise OSError("保留位置超出已删除文件夹")
                if target.exists() or target.is_symlink():
                    raise FileExistsError("保留位置已有同名文件，原文件未移动")
                # Keep the original on the same filesystem. This fails safely
                # if a configured library crosses a mount point.
                data_io.rename(path, target)
                moved.append({"source": raw, "target": str(target)})
            deleted.append(raw)
        except (OSError, RuntimeError, ValueError) as error:
            failures.append(f"{raw}：{error}")
            failure_reasons.append(str(error))
            logging.getLogger(__name__).warning("%s删除失败：%s：%s", media_label, raw, error)
        number_processed = number
        progress(number, len(paths), f"删除{media_label} {number}/{len(paths)}，已处理 {len(deleted)}")
    return {"kind": "delete", "deleted": deleted, "moved": moved, "failures": failures,
            "failure_reasons": failure_reasons, "cancelled": number_processed < len(paths),
            "permanent": permanent}
