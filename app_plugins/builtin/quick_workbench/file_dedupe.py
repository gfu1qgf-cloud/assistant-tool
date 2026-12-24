"""Deduplicate dropped local files by size plus head/tail hash, keeping the first in order."""
from collections import defaultdict
import hashlib
import os
from pathlib import Path

from model.AppDataStorage import data_file
from model.BackgroundTasks import BackgroundTaskResultError
from model.PrivateDataCatalog import no_reparse
from model.ProtectedStorage import StorageUnavailable
from model.TaskFileDrop import local_file_stamp


EDGE_BYTES = 64 * 1024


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
    """Return a SHA-256 fingerprint of file size plus its head and tail bytes."""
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


def _delete_duplicate(source, stamp, keeper, keeper_stamp, check=lambda: None):
    check()
    keeper = no_reparse(keeper, keeper.anchor)
    if local_file_stamp(keeper) != keeper_stamp:
        raise ValueError("保留的原文件已变化，已跳过删除。")
    source = no_reparse(source, source.anchor)
    if local_file_stamp(source) != stamp:
        raise ValueError("文件在删除前已变化，已跳过删除。")
    data_file(source).unlink()


def run_file_dedupe(payload, context):
    files = _normalized_unique_paths(payload["files"])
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
        context.report(f"检查文件大小 {index}/{total} · {path.name}", (index - 1) * 40 // total)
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
    seen_hashes = {}
    candidate_total = len(candidates) or 1
    hashed_index = 0

    for safe_path, stamp in entries:
        context.check_canceled()
        size = stamp[2]
        if len(by_size[size]) < 2:
            kept.append(safe_path)
            continue
        hashed_index += 1
        context.report(
            f"比对首尾哈希 {hashed_index}/{candidate_total} · {safe_path.name}",
            40 + (hashed_index - 1) * 60 // candidate_total,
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
        if bucket_key not in seen_hashes:
            seen_hashes[bucket_key] = (safe_path, stamp)
            kept.append(safe_path)
            continue

        keeper, keeper_stamp = seen_hashes[bucket_key]
        try:
            _delete_duplicate(safe_path, stamp, keeper, keeper_stamp, context.check_canceled)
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
        context.log(f"已删除重复文件：{safe_path.name}（保留：{keeper.name}）")

    result["paths"] = [str(path) for path in kept]
    if result["completed"]:
        result["brief"] = f"已删 {result['completed']} 个重复"
        result["summary"] = f"已删除 {result['completed']} 个重复文件，保留 {len(kept)} 个文件。"
    else:
        result["brief"] = "无重复文件"
        result["summary"] = f"检查了 {len(entries)} 个文件，未发现重复文件。"
    if result["failures"]:
        result["summary"] += f" {len(result['failures'])} 项未完成，请查看详情。"
    context.log(result["summary"])
    if result["failures"]:
        raise BackgroundTaskResultError(result["summary"], result)
    return result
