"""Deduplicate dropped local files by size + head/tail pre-filter + full-content verification (Recycle Bin by default, optional permanent delete)."""
from collections import defaultdict
import hashlib
import os
from pathlib import Path

from qt_compat import QtCore

from model.AppDataStorage import data_file
from model.BackgroundTasks import BackgroundTaskResultError
from model.PrivateDataCatalog import no_reparse
from model.ProtectedStorage import StorageUnavailable
from model.TaskFileDrop import local_file_stamp


EDGE_BYTES = 64 * 1024
VERIFY_CHUNK_BYTES = 1024 * 1024


def _normalized_unique_paths(raw_files):
    seen = set()
    unique = []
    for raw in raw_files:
        path = Path(raw)
        key = os.path.normcase(os.path.abspath(str(path)))
        if key in seen:
            continue
        seen.add(key)
        unique.append(path)
    return tuple(unique)


def head_tail_hash(path, expected_stamp, check=lambda: None, *, edge_bytes=EDGE_BYTES):
    """Return a SHA-256 pre-filter fingerprint of file size plus head/tail bytes (never sole basis for deletion)."""
    check()
    source = no_reparse(Path(path), Path(path).anchor)
    size = expected_stamp[2]
    digest = hashlib.sha256()
    digest.update(f"{size}:".encode("ascii"))
    with data_file(source).open("rb") as stream:
        check()
        if size <= edge_bytes * 2:
            data = stream.read()
            if len(data) != size:
                raise ValueError("文件在读取期间已变化，未删除。")
            digest.update(data)
        else:
            head = stream.read(edge_bytes)
            check()
            stream.seek(size - edge_bytes)
            tail = stream.read(edge_bytes)
            if len(head) != edge_bytes or len(tail) != edge_bytes:
                raise ValueError("文件在读取期间已变化，未删除。")
            digest.update(head)
            digest.update(b":")
            digest.update(tail)
    if local_file_stamp(source) != expected_stamp:
        raise ValueError("文件在读取期间已变化，未删除。")
    return digest.hexdigest()


def _files_identical(keeper, keeper_stamp, source, source_stamp, check=lambda: None, *, chunk_bytes=VERIFY_CHUNK_BYTES):
    """Verify full byte-for-byte equality between keeper and source before moving to trash."""
    check()
    keeper = no_reparse(Path(keeper), Path(keeper).anchor)
    source = no_reparse(Path(source), Path(source).anchor)
    if local_file_stamp(keeper) != keeper_stamp:
        raise ValueError("保留的原文件已变化，已跳过删除。")
    if local_file_stamp(source) != source_stamp:
        raise ValueError("文件在比对前已变化，已跳过删除。")
    if keeper_stamp[2] != source_stamp[2]:
        return False
    expected_size = source_stamp[2]
    total_read = 0
    with data_file(keeper).open("rb") as left, data_file(source).open("rb") as right:
        while True:
            check()
            chunk_a = left.read(chunk_bytes)
            chunk_b = right.read(chunk_bytes)
            if chunk_a != chunk_b:
                return False
            if not chunk_a:
                break
            total_read += len(chunk_a)
    if total_read != expected_size:
        raise ValueError("文件在比对期间已变化，已跳过删除。")
    if local_file_stamp(keeper) != keeper_stamp:
        raise ValueError("保留的原文件在比对期间已变化，已跳过删除。")
    if local_file_stamp(source) != source_stamp:
        raise ValueError("文件在比对期间已变化，已跳过删除。")
    return True


def _move_to_trash(path):
    """Move a verified duplicate file to the OS Recycle Bin; never permanently delete on failure."""
    target = Path(path)
    if QtCore.QFile.moveToTrash(str(target)) and not target.exists():
        return
    raise OSError("无法将重复文件移入回收站，已保留原文件未删除。")


def _delete_duplicate(source, stamp, keeper, keeper_stamp, check=lambda: None, *, permanent=False):
    check()
    keeper = no_reparse(keeper, keeper.anchor)
    if local_file_stamp(keeper) != keeper_stamp:
        raise ValueError("保留的原文件已变化，已跳过删除。")
    source = no_reparse(source, source.anchor)
    if local_file_stamp(source) != stamp:
        raise ValueError("文件在删除前已变化，已跳过删除。")
    if permanent:
        data_file(source).unlink()
    else:
        _move_to_trash(source)


def run_file_dedupe(payload, context):
    files = _normalized_unique_paths(payload["files"])
    permanent = payload.get("permanent_delete") is True
    result = {
        "paths": [],
        "deleted": [],
        "failures": [],
        "completed": 0,
        "brief": "去重完成",
    }
    if len(files) < 2:
        result["paths"] = [str(path) for path in files]
        result["brief"] = "至少需要 2 个文件"
        result["summary"] = "至少需要 2 个不同文件才能去重。"
        context.log(result["summary"])
        return result

    total = len(files)
    entries = []
    by_size = defaultdict(list)
    for index, path in enumerate(files, 1):
        context.check_canceled()
        context.report(f"检查文件大小 {index}/{total} · {path.name}", (index - 1) * 30 // total)
        try:
            if not path.is_absolute():
                raise ValueError("只接收本地文件。")
            safe_path = no_reparse(path, path.anchor)
            stamp = local_file_stamp(safe_path)
        except StorageUnavailable:
            raise
        except (OSError, ValueError) as error:
            message = f"{path.name}：{error}"
            result["failures"].append(message)
            context.log(message)
            continue
        entry = (safe_path, stamp)
        entries.append(entry)
        by_size[stamp[2]].append(entry)

    candidates = [entry for entry in entries if len(by_size[entry[1][2]]) >= 2]
    kept = []
    seen_buckets = defaultdict(list)
    candidate_total = len(candidates) or 1
    hashed_index = 0
    duplicates_found = 0

    for safe_path, stamp in entries:
        context.check_canceled()
        size = stamp[2]
        if len(by_size[size]) < 2:
            kept.append(safe_path)
            continue
        hashed_index += 1
        context.report(
            f"核对文件内容 {hashed_index}/{candidate_total} · {safe_path.name}",
            30 + (hashed_index - 1) * 70 // candidate_total,
        )
        try:
            fingerprint = head_tail_hash(safe_path, stamp, context.check_canceled)
        except StorageUnavailable:
            raise
        except (OSError, ValueError) as error:
            message = f"{safe_path.name}：{error}"
            result["failures"].append(message)
            context.log(message)
            kept.append(safe_path)
            continue

        bucket_key = (size, fingerprint)
        keepers = seen_buckets[bucket_key]
        if not keepers:
            keepers.append((safe_path, stamp))
            kept.append(safe_path)
            continue

        matched_keeper = None
        verify_failed = False
        for keeper, keeper_stamp in keepers:
            try:
                if _files_identical(keeper, keeper_stamp, safe_path, stamp, context.check_canceled):
                    matched_keeper = (keeper, keeper_stamp)
                    break
            except StorageUnavailable:
                raise
            except (OSError, ValueError) as error:
                message = f"{safe_path.name}：{error}"
                result["failures"].append(message)
                context.log(message)
                verify_failed = True
                break

        if verify_failed:
            kept.append(safe_path)
            continue

        if matched_keeper is None:
            keepers.append((safe_path, stamp))
            kept.append(safe_path)
            continue

        keeper, keeper_stamp = matched_keeper
        duplicates_found += 1
        try:
            _delete_duplicate(safe_path, stamp, keeper, keeper_stamp, context.check_canceled, permanent=permanent)
        except StorageUnavailable:
            raise
        except (OSError, ValueError) as error:
            message = f"{safe_path.name}：{error}"
            result["failures"].append(message)
            context.log(message)
            kept.append(safe_path)
            continue

        result["deleted"].append(str(safe_path))
        result["completed"] += 1
        action_label = "已永久删除" if permanent else "已移入回收站"
        context.log(f"{action_label}：{safe_path.name}（完整比对一致，保留：{keeper.name}）")

    result["paths"] = [str(path) for path in kept]
    if result["completed"]:
        if permanent:
            result["brief"] = f"已永久删除 {result['completed']} 个重复"
            result["summary"] = f"已永久删除 {result['completed']} 个重复文件，保留 {len(kept)} 个文件。"
        else:
            result["brief"] = f"已移入回收站 {result['completed']} 个重复"
            result["summary"] = f"已将 {result['completed']} 个重复文件移入回收站，保留 {len(kept)} 个文件。"
    elif duplicates_found:
        action_name = "永久删除" if permanent else "移入回收站"
        result["brief"] = f"{action_name}失败（{duplicates_found} 个重复）"
        result["summary"] = f"发现 {duplicates_found} 个重复文件，{action_name}失败，原件已保留。"
    else:
        result["brief"] = "无重复文件"
        result["summary"] = f"检查了 {len(entries)} 个文件，未发现重复文件。"
    if result["failures"]:
        result["summary"] += f" {len(result['failures'])} 项未完成，请查看详情。"
    context.log(result["summary"])
    if result["failures"]:
        raise BackgroundTaskResultError(result["summary"], result)
    return result
