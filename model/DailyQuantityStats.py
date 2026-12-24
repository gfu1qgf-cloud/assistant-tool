"""Reconcile uploaded video counts with an existing daily Google Sheet.

The upload ledger is the source of video/date identity.  Local task ODS files
are read afresh on every run so a missing or corrected category can be fixed
without uploading the video again.  Only the three period input cells are
owned here; quotas and SUM formulas are never written.
"""

from model.AppDataStorage import data_io, data_file, data_directory

import copy
import json
import logging
import os
import re
import threading
import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

from app_paths import DATA_ROOT as APP_ROOT
from model.DailyQuantityCategories import CategoryStore
from model.DailyQuantityLocalTasks import LocalTaskClassifications
from model.DailyQuantityStore import DailyQuantityStore
from model.GoogleSheetsHelper import (
    column_to_letter,
    extract_spreadsheet_id,
    load_sheets_service,
    sheet_range,
)
from model.OdsHelper import ReadTaskOds2
from model.ReviewSubmissionHistory import canonical_review_link, read_review_history
from model.TaskTableSchema import load_task_table_schema
from model.TaskIdentity import DEFAULT_CREATOR_LOCATION, default_task_creator
from model.VideoUploadHistory import (
    VIDEO_SUFFIXES,
    all_video_upload_records,
    normalize_video_identity,
)
from model.DailyQuantityDedup import (
    deduplicate_video_groups, video_content_fields, video_content_key,
)


def _prepare_video_content(groups, records, cache, drive_service=None, verify=False,
                           verify_keys=None):
    """Recover legacy fingerprints; verify unresolved items before live counting.

    History and versioned metadata cache avoid fetching the same hashes on every
    refresh. Only metadata is requested, never video content. Verification fails
    closed before any Sheets write rather than silently allowing an overcount.
    """
    historical = {}
    for record in sorted(records, key=lambda item: str(item.get("recorded_at") or "")):
        file_id = str(record.get("drive_file_id") or "")
        if file_id and video_content_key(record):
            historical[file_id] = record
    result = {}
    service = drive_service
    for key, videos in groups.items():
        prepared = []
        for original in videos:
            video = dict(original)
            file_id = str(video.get("drive_file_id") or "")
            version = str(video.get("duration_version") or "")
            cache_key = json.dumps([file_id, version])
            if not video_content_key(video):
                source = cache.get(cache_key) or historical.get(file_id) or {}
                if video_content_key(source):
                    video.update(video_content_fields(source))
            if verify and (verify_keys is None or key in verify_keys) and not video_content_key(video):
                label = str(video.get("file_name") or "未知视频")
                if not file_id:
                    raise ValueError(f"{label}：缺少网盘文件 ID，无法核实重复内容；本次未写入数量。")
                try:
                    if service is None:
                        from model.GoogleDriveHelper import load_drive_service
                        service = load_drive_service()
                    from model.MaterialDriveSync import _execute_with_retry
                    metadata = _execute_with_retry(lambda: service.files().get(
                        fileId=file_id, fields="md5Checksum,size,trashed", supportsAllDrives=True))
                    if metadata.get("trashed") or not video_content_key(metadata):
                        raise ValueError("文件不可用或缺少内容哈希")
                    video.update(video_content_fields(metadata))
                except (Exception, SystemExit) as exc:
                    # Do not print credential-bearing API URLs or response bodies.
                    raise RuntimeError(f"{label}：重复内容核验失败（{type(exc).__name__}）；"
                                       "为避免虚报，本次未写入数量。请检查网盘访问后重试。") from None
            if file_id and video_content_key(video):
                cache[cache_key] = video_content_fields(video)
            prepared.append(video)
        result[key] = prepared
    return result


STATE_FILE = APP_ROOT / "DailyQuantityStats.sqlite3"
_LOCK = threading.RLock()
_STATE_IO_LOCK = threading.RLock()
_PERIOD_LABELS = {
    "01": ("12点", "12:00"),
    "02": ("18点", "18:00"),
    "03": ("24点", "24:00"),
}
MANUAL_REVIEW_STATES = {"passed": "已通过", "needs_changes": "需修改", "pending": "待审核"}


def effective_batch_slot(value):
    """Missing period means the last period; malformed explicit values stay invalid."""
    raw = str(value or "").strip()
    return "03" if raw in {"", "00"} else raw.zfill(2)


def _key(value):
    return re.sub(r"\s+", "", str(value or "")).casefold()


def _valid_video_duration(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        duration = int(value)
        if isinstance(value, float) and value != duration:
            return None
        return duration if duration > 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def _duration_fields(record, cache=None):
    """Keep the video version beside its duration, independently of delivery date."""
    metadata = record.get("videoMediaMetadata") or {}
    duration = _valid_video_duration(record.get("duration_millis"))
    if duration is None and isinstance(metadata, dict):
        duration = _valid_video_duration(metadata.get("durationMillis"))
    version = str(record.get("duration_version") or "")
    modified = record.get("drive_modified_at") or record.get("modifiedTime")
    checksum = record.get("md5") or record.get("md5Checksum")
    if not version and (modified or checksum):
        version = json.dumps([modified, checksum, record.get("size")], ensure_ascii=False)
    fields = {
        **video_content_fields(record),
        "duration_millis": duration,
        "duration_drive_file_id": str(record.get("duration_drive_file_id")
                                      or record.get("drive_file_id") or record.get("id") or ""),
        "duration_version": version,
    }
    if duration is None and fields["duration_drive_file_id"] and version and isinstance(cache, dict):
        key = json.dumps([fields["duration_drive_file_id"], version])
        fields["duration_millis"] = _valid_video_duration(cache.get(key))
    return fields


def _adjust_fl_oral_counts(groups, category_options=None, duration_cache=None,
                           drive_service=None, read_remote=False):
    """Classify FL oral counts in both directions without editing task ODS data."""
    from model.TaskSubmissionHelper import ORAL_SHORT_MAX_DURATION_MILLIS

    cache = duration_cache if isinstance(duration_cache, dict) else {}
    result, warnings, adjustments = defaultdict(list), [], []
    used_cache, run_cache = {}, {}
    remote_failed = False
    for key, videos in groups.items():
        sheet, day, slot, category, creator = key
        is_short = _key(category) == "fl短口播"
        if not is_short and _key(category) != "fl长口播":
            result[key].extend(videos)
            continue
        target_kind = "长口播" if is_short else "短口播"
        desired_label = re.sub(r"[短长]\s*口\s*播", target_kind, category)
        labels = (category_options or {}).get(sheet, [])
        matching_labels = [label for label in labels if _key(label) == _key(desired_label)]
        target_label = matching_labels[0] if len(matching_labels) == 1 else desired_label
        for video in videos:
            source = _duration_fields(video)
            file_id = source["duration_drive_file_id"]
            version = source["duration_version"]
            cache_key = json.dumps([file_id, version]) if file_id and version else ""
            duration = source["duration_millis"]
            if duration is None and cache_key:
                duration = _valid_video_duration(cache.get(cache_key))
            if duration is None and file_id in run_cache:
                duration = run_cache[file_id]
            if duration is None and read_remote and file_id and file_id not in run_cache and not remote_failed:
                try:
                    from model.GoogleDriveHelper import load_drive_service
                    from model.MaterialDriveSync import _execute_with_retry
                    if drive_service is None:
                        drive_service = load_drive_service()
                    metadata = _execute_with_retry(lambda: drive_service.files().get(
                        fileId=file_id, fields="id,videoMediaMetadata(durationMillis)",
                        supportsAllDrives=True,
                    ))
                    duration = _duration_fields(metadata)["duration_millis"]
                    run_cache[file_id] = duration
                except Exception as error:
                    logging.getLogger("assistant_tool").exception("每日数量：网盘视频时长读取失败")
                    # Avoid retrying the same broken credentials/network for every video.
                    status = getattr(getattr(error, "resp", None), "status", None)
                    remote_failed = status not in {403, 404, 410}
                    run_cache[file_id] = None
            if duration is not None and cache_key:
                used_cache[cache_key] = duration
            target = category
            should_switch = duration is not None and (
                (is_short and duration > ORAL_SHORT_MAX_DURATION_MILLIS)
                or (not is_short and duration <= ORAL_SHORT_MAX_DURATION_MILLIS)
            )
            if should_switch:
                if category_options is not None and len(matching_labels) != 1:
                    length_note = "超过" if is_short else "不超过"
                    warnings.append(f"{video.get('file_name') or file_id}：{length_note} 60 秒，但统计分页 {sheet} "
                                    f"中的 {target_kind}匹配到 {len(matching_labels)} 行；"
                                    "暂按原类别计数，请核对类别")
                else:
                    target = target_label
                    adjustments.append({"file_name": video.get("file_name", file_id),
                                        "date": day, "from": category, "to": target,
                                        "duration_millis": duration})
            elif duration is None and read_remote:
                warnings.append(f"{video.get('file_name') or file_id}：口播时长未能确认，"
                                f"暂按原类别 {category} 计数；请重新扫描网盘目录后刷新核对")
            result[(sheet, day, slot, target, creator)].append(video)
    cache.clear()
    cache.update(dict(list(used_cache.items())[-5000:]))
    return result, warnings, adjustments


def _date(value):
    if isinstance(value, (int, float)):
        try:
            return (date(1899, 12, 30) + timedelta(days=int(value))).isoformat()
        except (ValueError, OverflowError):
            return ""
    text = str(value or "").strip()
    try:
        return date.fromisoformat(text[:10]).isoformat()
    except ValueError:
        return ""


def _value(rows, row, col):
    if row < 0 or row >= len(rows) or col < 0 or col >= len(rows[row]):
        return ""
    return rows[row][col]


def _number(value):
    if value in ("", None):
        return 0
    if isinstance(value, bool) or isinstance(value, str) and value.startswith("="):
        raise ValueError("目标格不是手填数字格")
    number = float(str(value).replace(",", ""))
    if not number.is_integer() or number < 0:
        raise ValueError("目标格不是非负整数")
    return int(number)


def _project_ods(root, record, table_name):
    # Windows may report the same TEMP directory with an 8.3 short name in
    # upload history while ``root.resolve()`` expands it to the long name.
    local_file = Path(str(record.get("local_file") or "")).resolve()
    try:
        relative = local_file.relative_to(root)
    except ValueError:
        return None
    if len(relative.parts) < 3:
        return None
    return root / relative.parts[0] / table_name


def _review_upload(record, folder_name):
    review_name = _key(folder_name or "review")
    for field in ("remote_prefix", "relative_path"):
        parts = [part for part in re.split(r"[\\/]+", str(record.get(field) or "")) if part]
        if parts:
            return _key(parts[0]) == review_name
    return False


def _review_index(history=None):
    """Index the original and rework Drive IDs under the same review result."""
    items = (history if history is not None else read_review_history()).get("items", {})
    statuses = {}
    for key, item in items.items():
        if not str(key).startswith("google:"):
            continue
        status = str(item.get("status") or "pending")
        statuses[str(key).removeprefix("google:")] = status
        rework = canonical_review_link(item.get("rework_link"))
        if rework.startswith("google:"):
            statuses[rework.removeprefix("google:")] = status
    return statuses


def _review_counts_allowed(item, include_pending_reviews=False):
    status = item["review_status"]
    return (not item["review_required"] or status == "passed"
            or (include_pending_reviews and status in {"pending", "untracked"}))


def collect_assignments(config, root, records=None, allowed_dates=None,
                        include_unapproved_reviews=False, inspection_records=None,
                        ignored_file_ids=None, classification_overrides=None, review_overrides=None,
                        manual_review=None, read_only=False, review_history=None,
                        include_pending_reviews=False):
    """Return one first-delivery assignment per logical finished video."""
    root = Path(root).resolve()
    table_name = str(config.get("task_table_file_name") or "任务登记表格.ods").strip()
    creator = default_task_creator(config)
    warnings = []
    records = all_video_upload_records(config) if records is None else records
    review_history = read_review_history() if review_history is None else review_history
    review_statuses = _review_index(review_history)
    first, latest = {}, {}
    ignored_file_ids = set(ignored_file_ids or ())
    classification_overrides = classification_overrides or {}
    ods_by_path = {}
    for record in records:
        if record.get("source") != "upload":
            continue
        day = _date(record.get("batch_date"))
        slot = effective_batch_slot(record.get("batch_slot"))
        logical = str(record.get("logical_key") or "").strip()
        if not day or slot not in _PERIOD_LABELS or not logical:
            continue
        local_path = str(record.get("local_file") or "")
        if local_path not in ods_by_path:
            ods_by_path[local_path] = _project_ods(root, record, table_name)
        ods = ods_by_path[local_path]
        if ods is None:
            continue
        # _project_ods already derives this parent from the resolved source.
        identity = f"{ods.parent}|{logical}"
        order = (day, slot, str(record.get("recorded_at") or ""))
        if identity not in latest or order >= latest[identity][0]:
            latest[identity] = (order, record)
        if identity not in first or order < first[identity][0]:
            first[identity] = (order, record, ods)

    tasks_by_ods = {}
    groups = defaultdict(list)
    first_ids = {str(record.get("drive_file_id") or "")
                 for _, record, _ in first.values()}
    rework_to_original = {}
    for key, item in review_history.get("items", {}).items():
        rework = canonical_review_link(item.get("rework_link"))
        if str(key).startswith("google:") and rework.startswith("google:"):
            rework_to_original[rework.removeprefix("google:")] = (
                str(key).removeprefix("google:")
            )
    for identity, ((day, slot, _), record, ods) in first.items():
        # Cloud date columns limit where a result can be written, not when
        # a delivery first happened. Never promote its newer revision.
        if allowed_dates is not None and day not in allowed_dates:
            continue
        if include_pending_reviews and str(record.get("drive_action") or "").startswith("updated"):
            # If only an overwrite survives in the ledger, it is not proof of a new delivery.
            continue
        file_id = str(record.get("drive_file_id") or "")
        if rework_to_original.get(file_id) in first_ids:
            continue
        if file_id in ignored_file_ids and inspection_records is None:
            continue
        override = classification_overrides.get(file_id, {})
        candidate = {
            **_duration_fields(latest[identity][1]), **video_content_fields(record),
            "id": "upload:" + uuid.uuid5(uuid.NAMESPACE_URL, identity).hex,
            "upload_history": True, "identity": identity,
            "drive_file_id": file_id,
            "drive_link": str(record.get("drive_link") or
                              (f"https://drive.google.com/file/d/{file_id}/view" if file_id else "")),
            "file_name": str(record.get("file_name") or identity.rsplit("|", 1)[-1]),
            "folder_name": ods.parent.name, "batch_date": day, "batch_slot": slot,
            "detected_batch_slot": slot,
            "sheet": str(override.get("sheet") or ""),
            "category": str(override.get("category") or ""), "included": True,
            "task_table": str(ods),
            "review_path": bool(_review_upload(record, config.get("review_folder_name"))
                                or file_id in review_statuses),
        }
        apply_quantity_review(candidate, review_statuses, review_overrides, manual_review)
        if inspection_records is not None:
            inspection_records.append(candidate)
        if not include_unapproved_reviews and not _review_counts_allowed(candidate, include_pending_reviews):
            continue
        if ods not in tasks_by_ods:
            if not ods.is_file():
                tasks_by_ods[ods] = None
            else:
                try:
                    tasks, report = ReadTaskOds2(
                        ods, schema=(load_task_table_schema(migrate_legacy=False)
                                     if read_only or inspection_records is not None else load_task_table_schema()),
                        return_report=True,
                    )
                    task_index = defaultdict(list)
                    for task in tasks:
                        task_index[_key(task.task_id)].append(task)
                    tasks_by_ods[ods] = task_index
                    absent = [label for field, label in (
                        ("daily_stat_sheet", "每日统计分页"),
                        ("daily_stat_category", "每日统计类别"),
                    ) if not report["matched_headers"].get(field)]
                    if absent:
                        warnings.append(
                            f"{ods}：缺少列 {'、'.join(absent)}；"
                            "请在本地任务表末尾新增列后再刷新"
                        )
                except Exception as exc:
                    tasks_by_ods[ods] = None
                    warnings.append(f"{ods.parent.name}：任务表读取失败：{exc}")
        tasks = tasks_by_ods[ods]
        label = str(record.get("file_name") or identity.rsplit("|", 1)[-1])
        if tasks is None:
            warnings.append(f"{label}：找不到可读取的本地任务表 {ods}")
            continue
        info = record.get("task") or {}
        task_id = _key(info.get("id"))
        row = info.get("row")
        candidates = tasks.get(task_id, ()) if task_id else ()
        if row is not None:
            narrowed = [task for task in candidates if str(task.source_row) == str(row)]
            if narrowed:
                candidates = narrowed
        if len(candidates) != 1:
            warnings.append(f"{label}：本地任务编号匹配到 {len(candidates)} 行，未计数")
            continue
        task = candidates[0]
        sheet = task.daily_stat_sheet
        category = task.daily_stat_category
        override = classification_overrides.get(file_id, {})
        if not sheet or not category:
            sheet = str(override.get("sheet") or sheet or "").strip()
            category = str(override.get("category") or category or "").strip()
        candidate.update(sheet=sheet, category=category)
        if not sheet or not category:
            warnings.append(f"{label}：每日统计分页/类别未填，暂不计数；填好后点刷新")
            continue
        groups[(sheet, day, slot, category, creator)].append({
            **_duration_fields(latest[identity][1]),
            **video_content_fields(record),
            "identity": identity,
            "file_name": label,
            "event_id": str(record.get("event_id") or ""),
            "drive_file_id": str(record.get("drive_file_id") or ""),
        })
    return groups, warnings


def _period_columns(rows):
    """Index the same first date block used by the numeric-cell writer."""
    if len(rows) < 2:
        return {}
    dates = [(col, _date(raw)) for col, raw in enumerate(rows[0]) if _date(raw)]
    result, seen = {}, set()
    for index, (start, date_text) in enumerate(dates):
        if date_text in seen:
            continue
        seen.add(date_text)
        end = dates[index + 1][0] if index + 1 < len(dates) else len(rows[1])
        for slot, labels in _PERIOD_LABELS.items():
            result[(date_text, slot)] = [col for col in range(start, end)
                if any(label in str(_value(rows, 1, col)) for label in labels)]
    return result


def _retired_period(columns, day, slot, date_headers=()):
    """Only a missing historical prefix is retired, never a gap or bad match.

    Each sheet/period has its own retention boundary. Existing (including
    duplicated) columns, current/future dates and unrecognizable headers keep
    the normal validation path rather than being silently treated as removed.
    """
    if (slot not in _PERIOD_LABELS or _date(day) != day
            or day >= date.today().isoformat() or columns.get((day, slot))
            or date_headers.count(day) > 1):
        return False
    dates = {current for current, _slot in columns}
    if dates and day < min(dates):
        return True
    period_dates = {current for (current, current_slot), matches in columns.items()
                    if current_slot == slot and matches}
    return bool(period_dates and day < min(period_dates))


def _find_cell(rows, day, slot, creator, category, label_rows=None, period_columns=None):
    if len(rows) < 2:
        raise ValueError("缺少日期/时段表头")
    header = _period_columns(rows) if period_columns is None else period_columns
    columns = header.get((day, slot), [])
    if len(columns) != 1:
        raise ValueError(f"{day} / {slot} 时段列匹配到 {len(columns)} 列")

    labels = label_rows if label_rows is not None else rows
    matches = [row for row in _creator_category_rows(labels, creator)
               if _key(_value(labels, row, 2)) == _key(category)]
    if len(matches) != 1:
        raise ValueError(f"类别 {category} 在本人区块匹配到 {len(matches)} 行")
    row, col = matches[0], columns[0]
    if str(_value(rows, row, col)).startswith("="):
        raise ValueError("目标格有公式，不会覆盖")
    return row, col


def _creator_category_rows(rows, creator):
    """Match explicit owners first; A may repeat on every category row.

    Blank B is inherited only within the older blank-A continuation layout.
    Header/quota rows are excluded without skipping a person's first category.
    """
    wanted = _key(creator)
    if not wanted:
        return []
    active, result = False, []
    headers = {_key(text) for text in ("全时间", "尽本分时间", "类别", "统计类别",
                                       "合计", "总计", "一天总数", "定额")}
    for row in range(2, len(rows)):
        group = str(_value(rows, row, 0)).strip()
        owner = str(_value(rows, row, 1)).strip()
        category = str(_value(rows, row, 2)).strip()
        if owner:
            active = _key(owner) == wanted
        elif group:
            # An unlabeled new section must not inherit someone else's owner.
            active = False
        if not active or not category or _key(category) in headers:
            continue
        try:
            float(category)
        except ValueError:
            result.append(row)
    return result


def _category_options(snapshots, creator):
    """Read only category labels inside the configured creator's block."""
    result = {}
    for sheet, rows in snapshots.items():
        categories = sorted({str(_value(rows, row, 2)).strip()
                             for row in _creator_category_rows(rows, creator)
                             if str(_value(rows, row, 2)).strip()})
        if categories:
            result[sheet] = categories
    return result


def read_daily_quantity_categories(config, service=None):
    """Compatibility API: choices are local even if a Sheets service is passed."""
    return CategoryStore(config).load()[0]


def _sqlite_store(path):
    path = Path(path)
    return DailyQuantityStore(path) if path.suffix.casefold() == ".sqlite3" else None


def _load_state(path, strict=False, *, scope=None):
    if store := _sqlite_store(path):
        return store.load(scope)
    # Explicit legacy JSON paths are still usable by old diagnostic tools.
    try:
        with _STATE_IO_LOCK:
            content = data_file(Path(path)).read_text(encoding="utf-8")
        data = json.loads(content)
    except (OSError, ValueError):
        if strict and Path(path).exists():
            raise ValueError("每日数量记录文件无法读取或已损坏，请先恢复备份；未清空或覆盖。") from None
        data = {}
    if strict and not isinstance(data, dict):
        raise ValueError("每日数量记录格式无效，未清空或覆盖。")
    return data if isinstance(data, dict) else {}


def _save_state(path, data):
    if store := _sqlite_store(path):
        store.save(data)
        return
    path = Path(path)
    data_directory(path.parent).ensure(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    data_file(temporary).write_text_direct(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    # Readers only wait for local I/O, never a transaction holding _LOCK
    # while it contacts Google. The published JSON is always a full snapshot.
    with _STATE_IO_LOCK:
        data_io.replace(temporary, path)


def _cloud_sheet_id(config):
    url = str(config.get("daily_quantity_sheet_url") or "").strip()
    if not url:
        raise ValueError("请先设置每日数量表格链接；本地统计、复制不需要链接。")
    return extract_spreadsheet_id(url)


def _scope_key(config, root):
    # Keep previously linked records in their existing partition, including
    # cloud write history. An unlinked root has its own local-only partition.
    url = str(config.get("daily_quantity_sheet_url") or "").strip()
    identifier = extract_spreadsheet_id(url) if url else "@local"
    return f"{identifier}|{Path(root).resolve()}"


def _sync_progress_summary(previous, committed_dates=None):
    """Describe committed local cell records, never scan dates or proposed writes.

    The latest recorded date is not a promise that earlier dates are complete.
    Keep unresolved-warning metadata beside it, without changing any counts.
    """
    previous = previous if isinstance(previous, dict) else {}
    days = defaultdict(int)
    cells = previous.get("cells", {}) if committed_dates is None else {}
    for key, entry in (cells.items() if isinstance(cells, dict) else ()):
        try:
            identity = json.loads(key)
            day = _date(identity[1]) if isinstance(identity, list) and len(identity) == 5 else ""
        except (ValueError, TypeError, IndexError):
            continue
        if (day and day <= date.today().isoformat() and isinstance(entry, dict)
                and "written" in entry):
            days[day] += 1
    if committed_dates is not None:
        days.update(committed_dates)
    dates = sorted(days)
    warnings = previous.get("last_refresh_warning_count")
    if not isinstance(warnings, int) or isinstance(warnings, bool) or warnings < 0:
        warnings = None
    manual = previous.get("last_manual_refresh", {})
    manual = manual if isinstance(manual, dict) else {}
    return {"latest_date": dates[-1] if dates else "", "first_date": dates[0] if dates else "",
            "dates": [{"date": day, "cells": days[day]} for day in dates],
            "updated_at": str(previous.get("updated_at") or ""), "warning_count": warnings,
            "manual_refresh": dict(manual)}


def _record_manual_refresh(next_state, manual_refresh, verified_cells, requested_dates=None):
    """Snapshot only this explicit refresh; automatic writes never advance it."""
    if not manual_refresh:
        return
    summary = _sync_progress_summary({**next_state, "cells": verified_cells})
    summary.pop("manual_refresh", None)
    if requested_dates is not None: summary['requested_dates'] = sorted(requested_dates)
    next_state["last_manual_refresh"] = summary


def daily_quantity_sync_progress(config, root, state_path=None):
    """Read the current spreadsheet/project's sync progress without network access."""
    scope = _scope_key(config, root)
    if store := _sqlite_store(state_path or STATE_FILE):
        with store.snapshot() as db:
            return _sqlite_progress(store, db, scope)
    return _sync_progress_summary(_load_state(state_path or STATE_FILE).get(scope, {}))


def _sqlite_progress(store, db, scope):
    fields = {"updated_at", "last_refresh_warning_count", "last_manual_refresh"}
    days = store.count_committed_dates(db, scope, date.today().isoformat())
    previous = store.read_scope(db, scope, parts=fields if days is not None else fields | {"cells"})
    return _sync_progress_summary(previous, days)


def _reject_future_date(day, today=None):
    if day > (today or date.today()).isoformat():
        raise ValueError(f"交付日期 {day} 在未来，请核对年份；未扫描或修改已有记录。")


def repair_future_scan_dates(config, root, corrections, state_path=None, dry_run=False):
    """Explicit, scoped repair. Never infer years or rewrite existing ownership cells."""
    today = date.today().isoformat()
    for old, new in corrections.items():
        if (_date(old) != old or _date(new) != new or old <= today or new > today
                or old[5:] != new[5:]):
            raise ValueError("只允许将已确认的未来扫描日期改为同月日的过去日期。")
    path = Path(state_path or STATE_FILE)
    with _LOCK:
        # A repair must fail closed on malformed state, not replace it with {}.
        scope_key = _scope_key(config, root)
        state = _load_state(path, strict=True, scope=scope_key)
        original = state.get(scope_key)
        if not isinstance(original, dict):
            raise ValueError("没有找到当前项目和数量表的统计记录。")
        scope = copy.deepcopy(original)
        if any(json.loads(key)[1] in corrections for key in scope.get("cells", {})):
            raise ValueError("错误年份已有写入归属记录，需要先人工核对，未改动。")
        scans = scope.setdefault("daily_scans", {})
        merged = 0
        for old, new in corrections.items():
            if old not in scans:
                continue
            old_scan = scans[old]
            existing = scans.get(new)
            if existing and existing.get("folder_id") != old_scan.get("folder_id"):
                raise ValueError(f"{new} 的扫描文件夹不一致，未合并或覆盖。")
            if not existing or str(old_scan.get("scanned_at", "")) > str(existing.get("scanned_at", "")):
                scans[new] = old_scan
            del scans[old]
            merged += 1
        changed = 0
        for item in scope.get("external_videos", []):
            touched = False
            for field in ("batch_date", "daily_scan_date"):
                if item.get(field) in corrections:
                    item[field] = corrections[item[field]]
                    touched = True
            changed += int(touched)
        if not dry_run and (changed or merged):
            state[scope_key] = scope
            _save_state(path, state)
        return {"changed_records": changed, "merged_scan_dates": merged,
                "corrections": dict(corrections)}


def _included(item):
    """Treat saved exclusions as authoritative, including ambiguous legacy ones.

    Old versions did not record whether an ``included=False`` value came from
    the user or from the scan default.  Inferring intent from a review folder or
    missing period could silently count a video that the user excluded.
    """
    if item.get("quantity_ignored") or item.get("possible_revision"):
        return False
    return bool(item.get("included", True))


def _revision_deliveries(items):
    return {(str(item["drive_file_id"]), _date(item.get("batch_date")))
            for item in items if item.get("possible_revision") and item.get("drive_file_id")}


def _requires_review(item, overrides=None, statuses=None, names=None):
    file_id = str(item.get('drive_file_id') or '')
    explicit = overrides.get(file_id) if overrides is not None else item.get('review_required_override')
    if isinstance(explicit, bool): return explicit
    return bool(item.get('review_path') or file_id in (statuses or {})
                or normalize_video_identity(item.get('file_name')) in (names or {}))


def apply_quantity_review(item, statuses, overrides=None, manual_review=None, names=None):
    """Local counting verdict wins for this file ID; never changes review history."""
    file_id = str(item.get("drive_file_id") or "")
    explicit = ((manual_review or {}).get(file_id) if manual_review is not None
                else item.get("manual_review_status"))
    if overrides is not None:
        item.pop("review_required_override", None)
        if file_id in overrides:
            item["review_required_override"] = overrides[file_id]
    if explicit in MANUAL_REVIEW_STATES:
        item.update(manual_review_status=explicit, review_required=True, review_status=explicit)
    else:
        item.pop("manual_review_status", None)
        name = normalize_video_identity(item.get("file_name"))
        item["review_required"] = _requires_review(item, overrides, statuses, names)
        item["review_status"] = statuses.get(file_id, (names or {}).get(name, "untracked"))
    return item


def _with_review_status(items, overrides=None, manual_review=None):
    statuses = _review_index()
    for item in items:
        apply_quantity_review(item, statuses, overrides, manual_review)
    return items


def external_video_records(config, root, state_path=None, *, day=None, _scope=None):
    """Return copies of folder-imported videos for the editor."""
    scope = _scope if _scope is not None else _read_local_parts(
        config, root, state_path, {"external_videos", "duration_cache", "review_overrides", "manual_review"}, video_day=day)
    return _with_review_status([dict(item, **_duration_fields(item, scope.get("duration_cache")),
                                    batch_slot=effective_batch_slot(item.get("batch_slot")),
                                    included=_included(item))
                                for item in scope.get("external_videos", [])
                                if day is None or item.get("batch_date") == day],
                               scope.get("review_overrides"), scope.get("manual_review", {}))


def external_video_sources(config, root, state_path=None):
    """Return saved folder links so a previously imported source is easy to rescan."""
    scope = _read_local_parts(config, root, state_path, {"external_folders"})
    return [dict(item) for item in scope.get("external_folders", [])]


def _read_local_parts(config, root, state_path, fields, **filters):
    path = state_path or STATE_FILE
    key = _scope_key(config, root)
    if store := _sqlite_store(path):
        with store.snapshot() as db:
            return store.read_scope(db, key, parts=fields, **filters)
    return _load_state(path, strict=True).get(key, {})


def daily_quantity_panel_snapshot(config, root, day, sections, state_path=None):
    """Read a published local snapshot once, with no cloud transaction lock."""
    path = state_path or STATE_FILE
    key = _scope_key(config, root)
    sections = frozenset(sections)
    progress = None
    if store := _sqlite_store(path):
        fields = set()
        if "sources" in sections:
            fields.add("external_folders")
        if sections & {"videos", "reviews"}:
            fields.update(("external_videos", "review_overrides", "manual_review"))
        if "videos" in sections:
            fields.add("duration_cache")
        if "all_overview" in sections:
            fields.update(("external_videos", "manual_review", "review_overrides",
                           "daily_scans", "duration_cache", "content_cache"))
        with store.snapshot() as db:
            scope = store.read_scope(db, key, parts=fields,
                                     video_day=None if sections & {"reviews", "all_overview"} else day)
            if "progress" in sections:
                progress = _sqlite_progress(store, db, key)
    else:
        scope = _load_state(path, strict=True).get(key, {})
    result = {}
    if "progress" in sections:
        result["progress"] = progress if progress is not None else _sync_progress_summary(scope)
    if "sources" in sections:
        result["sources"] = [dict(item) for item in scope.get("external_folders", [])]
    if "videos" in sections:
        matcher = LocalTaskClassifications(config, root)
        result["videos"] = [matcher.apply(item)
                            for item in external_video_records(config, root, day=day, _scope=scope)]
    if "reviews" in sections:
        result["reviews"] = pending_review_quantity_records(config, root, include_manual=True, _scope=scope)
    if "all_overview" in sections:
        result["all_overview"] = _all_delivery_overview(config, root, day, scope)
    return result


def inspect_daily_quantity(config, root, state_path=None, records=None):
    """Read all known delivery dates locally. No Drive/Sheets requests or writes.

    Date-folder snapshots remain authoritative; upload-history candidates fill
    the gaps on dates that have never been scanned. Explicitly ignored items
    stay available for recovery, not in the pending queue.
    """
    scope = _read_local_parts(config, root, state_path, {"external_videos", "review_overrides", "manual_review", "daily_scans"})
    records = all_video_upload_records(config, read_only=True) if records is None else records
    external = _with_review_status([dict(item, included=_included(item))
                                   for item in scope.get("external_videos", [])],
                                   scope.get("review_overrides"), scope.get("manual_review", {}))
    candidates = []
    overrides = {str(item.get("drive_file_id") or ""): item for item in external
                 if item.get("upload_history")}
    _groups, warnings = collect_assignments(
        config, root, records, include_unapproved_reviews=True,
        inspection_records=candidates, classification_overrides=overrides,
        review_overrides=scope.get('review_overrides'),
        manual_review=scope.get("manual_review", {}),
    )
    by_id = {str(item.get("drive_file_id") or ""): item for item in candidates
             if item.get("drive_file_id")}
    scanned_days = set(scope.get("daily_scans", {}))
    rows = [item for item in candidates if item["batch_date"] not in scanned_days
            or item.get("quantity_ignored")]
    def identity(item):
        return str(item.get("drive_file_id") or item.get("id")), item.get("batch_date")
    rows_by_file = {identity(item): item for item in rows}
    ignored_by_file = {str(item.get("drive_file_id") or item.get("id")): item
                       for item in external if item.get("quantity_ignored")}
    local_tasks = LocalTaskClassifications(config, root)
    for item in external:
        source = by_id.get(str(item.get("drive_file_id") or ""))
        if item.get("upload_history") and source:
            # A corrected local task table takes effect on the next inspection.
            item.update(sheet=source["sheet"], category=source["category"])
        else:
            local_tasks.apply(item)
        rows_by_file[identity(item)] = item
    rows_by_file.update((identity(item), item) for item in ignored_by_file.values())
    options, _revision = CategoryStore(config).load()
    pending, ignored, days = [], [], defaultdict(lambda: {"pending": 0, "ignored": 0})
    visible = []
    for item in rows_by_file.values():
        if item.get("missing_from_daily") or item.get("outside_daily_scan"):
            if not item.get("quantity_ignored"):
                continue
        sheet, category = str(item.get("sheet") or ""), str(item.get("category") or "")
        reason = ("统计分页/类别未填" if not sheet or not category else
                  "类别不在当前分类列表中，请核对" if category not in options.get(sheet, []) else "")
        item = dict(item, classification_issue=reason)
        visible.append(item)
        day = str(item.get("batch_date") or "")
        if item.get("quantity_ignored"):
            ignored.append(item)
            days[day]["ignored"] += 1
        elif reason and not item.get("possible_revision"):
            pending.append(item)
            days[day]["pending"] += 1
    return {"records": visible, "pending": pending, "ignored": ignored,
            "dates": [{"date": day, **counts} for day, counts in sorted(days.items(), reverse=True)],
            "warnings": warnings, "checked": len(visible)}


def set_daily_quantity_ignored(config, root, record_ids, ignored=True, state_path=None):
    """Persist an explicit, reversible decision; never write the remote sheet."""
    path = Path(state_path or STATE_FILE)
    ids = set(map(str, record_ids))
    with _LOCK:
        key = _scope_key(config, root)
        state = _load_state(path, strict=True, scope=key)
        scope = copy.deepcopy(state.get(key, {}))
        videos = scope.setdefault("external_videos", [])
        known = {str(item.get("id")): item for item in videos}
        missing = ids - known.keys()
        if missing:
            inspected = inspect_daily_quantity(config, root, state_path=path)
            available = {str(item.get("id")): item for item in inspected["records"]}
            if missing - available.keys():
                raise ValueError("视频记录已变化，请重新检索后再忽略。")
            for item_id in missing:
                item = dict(available[item_id])
                videos.append(item)
                known[item_id] = item
        file_ids = {str(known[item_id].get("drive_file_id")) for item_id in ids
                    if known[item_id].get("drive_file_id")}
        affected = ids | {str(item.get("id")) for item in videos
                          if str(item.get("drive_file_id") or "") in file_ids}
        for item_id in affected:
            item = known[item_id]
            if ignored:
                if not item.get("quantity_ignored"):
                    item["included_before_ignore"] = _included(item)
                item.update(quantity_ignored=True, included=False, manual_included=True,
                            ignored_at=datetime.now().astimezone().isoformat(timespec="seconds"))
            else:
                item.update(quantity_ignored=False, included=bool(item.pop("included_before_ignore", True)),
                            manual_included=True)
                item.pop("ignored_at", None)
        state[key] = scope
        _save_state(path, state)
        return len(ids)


def pending_review_quantity_records(config, root, state_path=None, records=None, *, include_manual=False, _scope=None):
    """List review-linked uploads in this project still waiting to be counted."""
    root = Path(root).resolve()
    table_name = str(config.get("task_table_file_name") or "任务登记表格.ods").strip()
    statuses = _review_index()
    scope = _scope if _scope is not None else _read_local_parts(
        config, root, state_path, {"external_videos", "review_overrides", "manual_review"})
    external = [dict(item) for item in scope.get("external_videos", [])]
    overrides = scope.get('review_overrides', {})
    manual = scope.get("manual_review", {})
    review_names = {
        normalize_video_identity(item.get("file_name")): statuses.get(
            str(item.get("drive_file_id") or ""), "untracked"
        ) for item in external if _requires_review(item, overrides, statuses) and item.get('review_path')
    }
    ignored_ids = {str(item.get("drive_file_id") or "") for item in external
                   if item.get("quantity_ignored")}
    result = {}
    def add(item, names=None):
        file_id = str(item.get("drive_file_id") or "")
        if not file_id or file_id in ignored_ids or file_id in result:
            return
        reviewed = apply_quantity_review(dict(item), statuses, overrides, manual, names)
        status = reviewed["review_status"]
        explicit = reviewed.get("manual_review_status")
        if not reviewed["review_required"] or (status == "passed" and not (include_manual and explicit)):
            return
        result[file_id] = {
            "drive_file_id": file_id, "file_name": str(item.get("file_name") or ""),
            "drive_link": str(item.get("drive_link") or ""),
            "batch_date": str(item.get("batch_date") or ""),
            "batch_slot": effective_batch_slot(item.get("batch_slot")),
            "status": status,
        }
        if explicit:
            result[file_id]["manual_review_status"] = explicit
    for item in external:
        add(item, review_names)
    uploads = all_video_upload_records(config, read_only=True) if records is None else records
    for record in uploads:
        if record.get("source") != "upload" or _project_ods(root, record, table_name) is None:
            continue
        add(dict(record, review_path=_review_upload(record, config.get("review_folder_name"))))
    return sorted(result.values(), key=lambda item: (
        item["batch_date"], item["batch_slot"], item["file_name"]
    ), reverse=True)


def set_daily_quantity_review_required(config, root, file_ids, required, state_path=None):
    """Explicit per-Drive-file counting gate, not a forged review approval."""
    if required is not None and not isinstance(required, bool): raise ValueError('审核要求必须是需要、无需或恢复自动。')
    ids = {str(value) for value in file_ids if str(value)}
    if not ids: raise ValueError('请选择有Drive文件ID的视频。')
    path = Path(state_path or STATE_FILE)
    with _LOCK:
        key = _scope_key(config, root)
        state = _load_state(path, strict=True, scope=key)
        scope = copy.deepcopy(state.get(key, {}))
        videos = scope.setdefault('external_videos', [])
        by_file = {str(item.get('drive_file_id') or ''): item for item in videos}
        if ids - by_file.keys():
            inspected = inspect_daily_quantity(config, root, state_path=path)
            available = {str(item.get('drive_file_id') or ''): item for item in inspected['records']}
            if ids - (by_file.keys() | available.keys()): raise ValueError('所选视频已变化，请重新检索；未修改审核要求。')
            for file_id in ids - by_file.keys():
                item = dict(available[file_id]); videos.append(item); by_file[file_id] = item
        overrides = dict(scope.get('review_overrides', {}))
        for file_id in ids:
            if required is None: overrides.pop(file_id, None)
            else: overrides[file_id] = required
        scope['review_overrides'] = overrides
        scope['review_override_updated_at'] = datetime.now().astimezone().isoformat(timespec='seconds')
        state[key] = scope; _save_state(path, state)
        return {'count': len(ids), 'dates': sorted({_date(item.get('batch_date')) for item in videos
            if str(item.get('drive_file_id') or '') in ids and _date(item.get('batch_date'))})}


def scan_daily_drive_date(
    config, root, batch_date, service=None, state_path=None, records=None
):
    """Reconcile a delivery day against the videos physically in Drive."""
    from model.GoogleDriveHelper import (
        GOOGLE_FOLDER_MIME,
        extract_drive_folder_id,
        load_drive_service,
    )
    from model.MaterialDriveSync import _collect_remote_files, _folder_children

    day = _date(batch_date)
    if not day:
        raise ValueError("请选择有效的交付日期。")
    _reject_future_date(day)
    parent_id = extract_drive_folder_id(
        str(config.get("drive_parent_folder_id") or "").strip()
    )
    if not re.fullmatch(r"[A-Za-z0-9_-]{10,}", parent_id):
        raise ValueError("请先在程序设置 → 整理任务结果填写网盘父目录链接。")
    service = service or load_drive_service()
    folder_name = date.fromisoformat(day).strftime("%m%d")
    date_folders = [item for item in _folder_children(service, parent_id)
                    if item.get("name") == folder_name
                    and item.get("mimeType") == GOOGLE_FOLDER_MIME]
    if len(date_folders) != 1:
        raise ValueError(
            f"网盘父目录下找到 {len(date_folders)} 个名为 {folder_name} 的日期文件夹；"
            "为避免统计错目录，本次没有修改记录。"
        )
    date_folder_id = str(date_folders[0]["id"])
    remote = []
    for child in _folder_children(service, date_folder_id):
        name = str(child.get("name") or "")
        mime = str(child.get("mimeType") or "")
        if mime == GOOGLE_FOLDER_MIME:
            slot = name if name in _PERIOD_LABELS else ""
            for file_item in _collect_remote_files(
                service, str(child.get("id") or ""), relative=(name,)
            ):
                remote.append((file_item, slot))
        else:
            item = dict(child)
            item["relative_parts"] = (name,)
            remote.append((item, ""))
    remote = [(item, slot) for item, slot in remote
              if str(item.get("mimeType") or "").startswith("video/")
              or Path(str(item.get("name") or "")).suffix.casefold() in VIDEO_SUFFIXES]
    if not remote:
        raise ValueError(f"{folder_name} 日期目录中没有视频；未覆盖已有数量记录。")
    remote_ids = {str(item.get("id") or "") for item, _ in remote}

    # The existing ODS remains a convenient classification hint, not the
    # authority on which files physically exist in a scanned date folder.
    records = all_video_upload_records(config) if records is None else records
    scanned_names = {normalize_video_identity(item.get("name")) for item, _ in remote}
    relevant_records = [item for item in records
                        if normalize_video_identity(item.get("file_name")) in scanned_names
                        or str(item.get("drive_file_id") or "") in remote_ids]
    known_groups, hint_warnings = collect_assignments(
        config, root, relevant_records, include_unapproved_reviews=True
    )
    by_drive_id = {}
    by_name = defaultdict(set)
    prior_names, prior_ids = set(), set()
    for (sheet, delivery_day, _slot, category, _creator), videos in known_groups.items():
        for video in videos:
            classification = (sheet, category)
            drive_id = str(video.get("drive_file_id") or "")
            if drive_id:
                by_drive_id.setdefault(drive_id, set()).add(classification)
            name_key = normalize_video_identity(video.get("file_name"))
            by_name[name_key].add(classification)
            if delivery_day < day:
                if name_key:
                    prior_names.add(name_key)
                if drive_id:
                    prior_ids.add(drive_id)
    # A missing local ODS or changed category must not erase the evidence
    # that this video was already delivered, especially for Drive shortcuts.
    root_path = Path(root).resolve()
    table_name = str(config.get("task_table_file_name") or "任务登记表格.ods").strip()
    for item in relevant_records:
        first_day = _date(item.get("batch_date"))
        if (item.get("source") != "upload" or not first_day or first_day >= day
                or _project_ods(root_path, item, table_name) is None):
            continue
        if name := normalize_video_identity(item.get("file_name")):
            prior_names.add(name)
        if file_id := str(item.get("drive_file_id") or ""):
            prior_ids.add(file_id)

    state_path = Path(state_path or STATE_FILE)
    with _LOCK:
        scope_key = _scope_key(config, root)
        state = _load_state(state_path, scope=scope_key)
        scope = dict(state.get(scope_key, {}))
        videos = [dict(item) for item in scope.get("external_videos", [])]
        by_id = {}
        for item in videos:
            file_id = str(item.get("drive_file_id") or "")
            delivery_day = _date(item.get("batch_date"))
            if file_id and delivery_day:
                by_id[file_id, delivery_day] = item
                if delivery_day < day:
                    prior_ids.add(file_id)
        seen_ids = set()
        duplicates = defaultdict(list)
        for item, _slot in remote:
            checksum = str(item.get("md5Checksum") or "")
            size = str(item.get("size") or "")
            if checksum and size:
                duplicates[(checksum, size)].append(str(item.get("id") or ""))
        duplicate_ids = {file_id for group in duplicates.values() if len(set(group)) > 1
                         for file_id in group}
        local_tasks = LocalTaskClassifications(config, root)
        added = replaced = pending = review = local_classified = 0
        for item, detected_slot in remote:
            drive_id = str(item.get("id") or "").strip()
            if not drive_id or drive_id in seen_ids:
                continue
            seen_ids.add(drive_id)
            relative = "/".join(item.get("relative_parts") or (item.get("name") or drive_id,))
            is_revision = drive_id in prior_ids or normalize_video_identity(item.get("name")) in prior_names
            is_review = any(_key(part) == _key(config.get("review_folder_name") or "review")
                            for part in relative.split("/"))
            # A shortcut in a later folder can point to the same ID. Keep its
            # first delivery row instead of moving it to the later date.
            entry = by_id.get((drive_id, day))
            if entry is None:
                entry = next((old for old in videos
                              if old.get("daily_scan_date") == day
                              and _key(old.get("relative_path")) == _key(relative)
                              and old.get("drive_file_id") not in remote_ids), None)
                if entry is not None:
                    replaced += 1
            if entry is not None and entry.get("possible_revision"):
                is_revision = True
            if entry is None:
                entry = {
                    "id": uuid.uuid4().hex,
                    "folder_id": date_folder_id,
                    "first_seen_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                    "included": not is_revision,
                    "sheet": "", "category": "",
                }
                videos.append(entry)
                added += 1
            # Legacy exclusions have no reliable provenance.  A rescan must
            # not turn them into counted records behind the user's back.
            was_included = _included(entry)
            manual_slot = str(entry.get("manual_batch_slot") or "")
            slot = detected_slot or (manual_slot if manual_slot in _PERIOD_LABELS else "03")
            if detected_slot:
                entry.pop("manual_batch_slot", None)
            if not entry.get("manual_classification") and (not entry.get("sheet") or not entry.get("category")):
                possible = by_drive_id.get(drive_id) or by_name.get(
                    normalize_video_identity(item.get("name")), set()
                )
                if len(possible) == 1:
                    sheet, category = next(iter(possible))
                    if (not entry.get("sheet") or _key(entry["sheet"]) == _key(sheet)) and (
                            not entry.get("category") or _key(entry["category"]) == _key(category)):
                        entry.update(sheet=sheet, category=category)
                        entry.pop("local_classification_issue", None)
            if is_review:
                review += 1
            entry.update({
                **_duration_fields(item),
                "drive_file_id": drive_id,
                "drive_link": f"https://drive.google.com/file/d/{drive_id}/view",
                "folder_name": folder_name,
                "file_name": str(item.get("name") or ""),
                "relative_path": relative,
                "batch_date": day,
                "batch_slot": slot,
                "detected_batch_slot": detected_slot,
                "daily_scan_date": day,
                "missing_from_daily": False,
                "outside_daily_scan": False,
                "possible_duplicate": drive_id in duplicate_ids,
                "possible_revision": is_revision,
                "included": was_included and not is_revision,
                "review_path": is_review,
            })
            incomplete = not entry.get("sheet") or not entry.get("category")
            if incomplete:
                local_tasks.apply(entry)
                if entry.get("classification_source") == "local_task" and entry.get("sheet") and entry.get("category"):
                    local_classified += 1
            if not is_revision and (not entry.get("sheet") or not entry.get("category")):
                pending += int(not entry.get("quantity_ignored"))
            by_id[drive_id, day] = entry
        for entry in videos:
            if entry.get("daily_scan_date") == day and entry.get("drive_file_id") not in seen_ids:
                entry["missing_from_daily"] = True
            if entry.get("batch_date") == day and entry.get("daily_scan_date") != day:
                entry["outside_daily_scan"] = True
        scans = dict(scope.get("daily_scans", {}))
        scans[day] = {
            "folder_id": date_folder_id,
            "scanned_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "video_count": len(seen_ids),
        }
        scope["daily_scans"] = scans
        scope["external_videos"] = videos
        state[scope_key] = scope
        _save_state(state_path, state)
        return {
            "date": day, "folder_link": f"https://drive.google.com/drive/folders/{date_folder_id}",
            "found": len(seen_ids), "added": added, "replaced": replaced,
            "pending": pending, "local_classified": local_classified,
            "review": review, "possible_duplicates": len(duplicate_ids),
            "possible_revisions": sum(1 for entry in videos
                                      if entry.get("daily_scan_date") == day
                                      and not entry.get("missing_from_daily")
                                      and entry.get("possible_revision")),
            "records": _with_review_status([dict(entry, **_duration_fields(entry, scope.get("duration_cache"))) for entry in videos
                                            if entry.get("batch_date") == day], scope.get("review_overrides"),
                                            scope.get("manual_review", {})),
            "warnings": hint_warnings,
        }


def scan_external_video_folder(
    config, root, folder_link, batch_date, batch_slot, service=None, state_path=None
):
    """Snapshot successful videos in a Drive folder; never delete old deliveries."""
    from model.GoogleDriveHelper import (
        GOOGLE_FOLDER_MIME,
        extract_drive_folder_id,
        load_drive_service,
    )
    from model.MaterialDriveSync import _collect_remote_files, _execute_with_retry

    folder_id = extract_drive_folder_id(str(folder_link or "").strip())
    if not re.fullmatch(r"[A-Za-z0-9_-]{10,}", folder_id):
        raise ValueError("请粘贴有效的 Google Drive 文件夹链接。")
    day = _date(batch_date)
    slot = effective_batch_slot(batch_slot)
    if not day or slot not in _PERIOD_LABELS:
        raise ValueError("请选择有效的交付日期和时段。")
    _reject_future_date(day)
    service = service or load_drive_service()
    folder = _execute_with_retry(lambda: service.files().get(
        fileId=folder_id, fields="id,name,mimeType,trashed", supportsAllDrives=True
    ))
    if folder.get("mimeType") != GOOGLE_FOLDER_MIME or folder.get("trashed"):
        raise ValueError("链接指向的不是可用的 Google Drive 文件夹。")
    remote = [item for item in _collect_remote_files(service, folder_id)
              if str(item.get("mimeType") or "").startswith("video/")
              or Path(str(item.get("name") or "")).suffix.casefold() in VIDEO_SUFFIXES]
    remote_ids = {str(item.get("id") or "") for item in remote}
    state_path = Path(state_path or STATE_FILE)
    with _LOCK:
        scope_key = _scope_key(config, root)
        state = _load_state(state_path, scope=scope_key)
        scope = dict(state.get(scope_key, {}))
        videos = [dict(item) for item in scope.get("external_videos", [])]
        by_id = {(str(item.get("folder_id")), str(item.get("drive_file_id"))): item
                 for item in videos
                 if item.get("drive_file_id")}
        local_tasks = LocalTaskClassifications(config, root)
        added = replaced = local_classified = 0
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        for item in remote:
            drive_id = str(item.get("id") or "").strip()
            if not drive_id:
                continue
            relative = "/".join(item.get("relative_parts") or (item.get("name") or drive_id,))
            entry = by_id.get((folder_id, drive_id))
            if entry is None:
                # A same-name replacement gets the old delivery identity only
                # when its previous Drive file is no longer in the folder.
                entry = next((old for old in videos
                              if old.get("folder_id") == folder_id
                              and _key(old.get("relative_path")) == _key(relative)
                              and old.get("drive_file_id") not in remote_ids), None)
                if entry is not None:
                    replaced += 1
                else:
                    entry = {
                        "id": uuid.uuid4().hex,
                        "folder_id": folder_id,
                        "batch_date": day,
                        "batch_slot": slot,
                        "sheet": "",
                        "category": "",
                        "included": True,
                        "first_seen_at": now,
                    }
                    videos.append(entry)
                    added += 1
            entry.update({
                **_duration_fields(item),
                "drive_file_id": drive_id,
                "drive_link": f"https://drive.google.com/file/d/{drive_id}/view",
                "folder_name": str(folder.get("name") or folder_id),
                "file_name": str(item.get("name") or ""),
                "relative_path": relative,
                "missing_from_folder": False,
            })
            if not entry.get("sheet") or not entry.get("category"):
                local_tasks.apply(entry)
                if entry.get("classification_source") == "local_task" and entry.get("sheet") and entry.get("category"):
                    local_classified += 1
            by_id[(folder_id, drive_id)] = entry
        for entry in videos:
            if entry.get("folder_id") == folder_id and entry.get("drive_file_id") not in remote_ids:
                entry["missing_from_folder"] = True
        scope["external_videos"] = videos
        folders = [dict(item) for item in scope.get("external_folders", [])]
        saved_folder = next((item for item in folders if item.get("id") == folder_id), None)
        if saved_folder is None:
            saved_folder = {"id": folder_id}
            folders.append(saved_folder)
        saved_folder.update({
            "name": str(folder.get("name") or folder_id),
            "link": f"https://drive.google.com/drive/folders/{folder_id}",
            "last_scan_at": now,
        })
        scope["external_folders"] = folders
        state[scope_key] = scope
        _save_state(state_path, state)
        return {"found": len(remote), "added": added, "replaced": replaced,
                "local_classified": local_classified,
                "records": _with_review_status([dict(item, **_duration_fields(item, scope.get("duration_cache")))
                            for item in videos], scope.get("review_overrides"),
                            scope.get("manual_review", {})), "sources": folders}


def update_external_video_records(config, root, edits, state_path=None):
    """Apply explicit classification/date/include edits by stable local ID."""
    state_path = Path(state_path or STATE_FILE)
    with _LOCK:
        scope_key = _scope_key(config, root)
        state = _load_state(state_path, strict=True, scope=scope_key)
        scope = dict(state.get(scope_key, {}))
        videos = [dict(item) for item in scope.get("external_videos", [])]
        pending = {str(item.get("id")): item for item in edits}
        known = {str(item.get("id")) for item in videos}
        if set(pending) - known:
            available = {str(item.get("id")): item for item in
                         inspect_daily_quantity(config, root, state_path=state_path)["records"]
                         if item.get("upload_history")}
            missing = set(pending) - known
            if missing - available.keys():
                raise ValueError("补录记录已经变化，请重新打开后再保存。")
            videos.extend(dict(available[item_id]) for item_id in missing)
        for item in videos:
            edit = pending.get(str(item.get("id")))
            if edit is None:
                continue
            day = _date(edit.get("batch_date"))
            slot = effective_batch_slot(edit.get("batch_slot"))
            included = _included({**item, "included": edit.get("included", True)})
            if not day:
                raise ValueError(f"{item.get('file_name')}：交付日期无效，请填写 YYYY-MM-DD")
            _reject_future_date(day)
            if item.get("upload_history") and (day != item.get("batch_date")
                    or slot != effective_batch_slot(item.get("batch_slot"))):
                raise ValueError(f"{item.get('file_name')}：日期和时段由首次上传历史确定，不能在此改变。")
            if included and slot not in _PERIOD_LABELS:
                raise ValueError(
                    f"{item.get('file_name')}：已勾选计数，但时段无效；"
                    "请填写 01/02/03；留空默认 03，或取消计数。"
                )
            if item.get("daily_scan_date"):
                detected_slot = item.get(
                    "detected_batch_slot",
                    "" if item.get("manual_batch_slot") else item.get("batch_slot"),
                )
                if day != item["daily_scan_date"] or (
                    detected_slot in _PERIOD_LABELS and slot != detected_slot
                ):
                    raise ValueError(
                        f"{item.get('file_name')}：日期和时段由网盘目录确定，"
                        "请修改分类或重新扫描正确的日期目录。"
                    )
            sheet = str(edit.get("sheet") or "").strip()
            category = str(edit.get("category") or "").strip()
            if (sheet, category) != (item.get("sheet", ""), item.get("category", "")):
                item["manual_classification"] = True
                item.pop("classification_source", None)
                item.pop("local_classification_issue", None)
            item.update({
                "batch_date": day,
                "batch_slot": slot,
                "sheet": sheet,
                "category": category,
                "included": included,
                "manual_included": True,
            })
            if item.get("daily_scan_date") and detected_slot not in _PERIOD_LABELS:
                if slot in _PERIOD_LABELS:
                    item["manual_batch_slot"] = slot
                else:
                    item.pop("manual_batch_slot", None)
        scope["external_videos"] = videos
        state[scope_key] = scope
        _save_state(state_path, state)
        return len(pending)


def _external_assignments(scope, creator, local_groups, *, review_history=None, include_pending_reviews=False):
    groups = defaultdict(list)
    warnings = []
    counted_ids = {str(video.get("drive_file_id") or "") for videos in local_groups.values()
                   for video in videos}
    seen_ids = set()
    ignored_ids = {str(item.get("drive_file_id") or "")
                   for item in scope.get("external_videos", []) if item.get("quantity_ignored")}
    revisions = _revision_deliveries(scope.get("external_videos", []))
    def revision_delivery(item):
        return bool(item.get("possible_revision") or
                    (str(item.get("drive_file_id") or ""), _date(item.get("batch_date"))) in revisions)
    scanned_days = set(scope.get("daily_scans", {}))
    review_history = read_review_history() if review_history is None else review_history
    review_statuses = _review_index(review_history)
    overrides = scope.get('review_overrides')
    manual = scope.get("manual_review")
    review_names = {
        normalize_video_identity(item.get("file_name")): review_statuses.get(
            str(item.get("drive_file_id") or ""), "untracked"
        )
        for item in scope.get("external_videos", []) if item.get("review_path") and not revision_delivery(item)
        and _requires_review(item, overrides, review_statuses)
    }

    def review_passed(item):
        reviewed = apply_quantity_review(dict(item), review_statuses, overrides, manual, review_names)
        return _review_counts_allowed(reviewed, include_pending_reviews)

    def eligible(item):
        day = _date(item.get("batch_date"))
        return (bool(not revision_delivery(item) and _included(item) and review_passed(item)
                     and item.get("sheet") and item.get("category"))
                and str(item.get("drive_file_id") or "") not in ignored_ids
                and effective_batch_slot(item.get("batch_slot")) in _PERIOD_LABELS
                and not item.get("missing_from_daily")
                and not item.get("outside_daily_scan")
                and (day not in scanned_days or item.get("daily_scan_date") == day))

    eligible_review_ids = {str(item.get("drive_file_id") or "")
                           for item in scope.get("external_videos", [])
                           if item.get('review_path') and eligible(item)}
    rework_original_by_id = {}
    for key, item in review_history.get("items", {}).items():
        rework_key = canonical_review_link(item.get("rework_link"))
        if (str(key).startswith("google:") and rework_key.startswith("google:")
                and rework_key != key):
            rework_original_by_id[rework_key.removeprefix("google:")] = (
                str(key).removeprefix("google:")
            )
    active_review_names = {
        normalize_video_identity(item.get("file_name"))
        for item in scope.get("external_videos", [])
        if item.get('review_path') and eligible(item)
    }
    for item in scope.get("external_videos", []):
        if str(item.get("drive_file_id") or "") in ignored_ids:
            continue
        if revision_delivery(item) or not _included(item):
            continue
        if not review_passed(item):
            continue
        if item.get("missing_from_daily") or item.get("outside_daily_scan"):
            continue
        file_id = str(item.get("drive_file_id") or "")
        if (not item.get('review_path')
                and (normalize_video_identity(item.get("file_name")) in active_review_names
                     or rework_original_by_id.get(file_id) in eligible_review_ids)):
            continue
        if not file_id or file_id in counted_ids or file_id in seen_ids:
            continue
        label = str(item.get("file_name") or file_id)
        day = _date(item.get("batch_date"))
        if day and day > date.today().isoformat():
            warnings.append(f"流程外视频 {label}：交付日期 {day} 在未来，请核对年份；未计数")
            continue
        if day in scanned_days and (
            item.get("daily_scan_date") != day or item.get("missing_from_daily")
        ):
            continue
        sheet = str(item.get("sheet") or "").strip()
        category = str(item.get("category") or "").strip()
        if not sheet or not category:
            warnings.append(f"流程外视频 {label}：统计分页/类别待填写")
            continue
        slot = effective_batch_slot(item.get("batch_slot"))
        if not day or slot not in _PERIOD_LABELS:
            warnings.append(f"流程外视频 {label}：交付日期/时段无效")
            continue
        seen_ids.add(file_id)
        groups[(sheet, day, slot, category, creator)].append({
            **_duration_fields(item),
            "identity": str(item.get("id") or file_id),
            "file_name": label,
            "drive_file_id": file_id,
            "source": "external_folder",
        })
    return groups, warnings


def _daily_count_rows(groups):
    """Summarize classified videos independently of whether a cell needs rewriting."""
    rows = {}
    for (sheet, day, slot, category, _creator), videos in groups.items():
        row = rows.setdefault((day, sheet, category), {
            "date": day, "sheet": sheet, "category": category,
            "01": 0, "02": 0, "03": 0, "total": 0,
        })
        count = len(videos)
        row[slot] += count
        row["total"] += count
    return [rows[key] for key in sorted(rows)]


def preview_external_day(records, day):
    """Show a local inventory preview without claiming Google Sheet sync succeeded."""
    day = _date(day)
    items = [item for item in records if _date(item.get("batch_date")) == day]
    missing_slot = missing_category = excluded_revisions = 0
    for item in items:
        if item.get("possible_revision"):
            excluded_revisions += 1
            continue
        if item.get("quantity_ignored"):
            continue
        slot = effective_batch_slot(item.get("batch_slot"))
        sheet = str(item.get("sheet") or "").strip()
        category = str(item.get("category") or "").strip()
        if slot not in _PERIOD_LABELS:
            missing_slot += 1
        if not sheet or not category:
            missing_category += 1
    groups, _warnings = _external_assignments({"external_videos": records}, "", {})
    groups, excluded = deduplicate_video_groups(groups)
    groups = {key: videos for key, videos in groups.items() if key[1] == day}
    groups, _, _ = _adjust_fl_oral_counts(groups)
    daily_counts = _daily_count_rows(groups)
    counted = sum(row["total"] for row in daily_counts)
    return {"date": day, "total_files": len(items), "counted": counted,
            "not_counted": len(items) - counted,
            "excluded_revisions": excluded_revisions,
            "missing_slot": missing_slot, "missing_category": missing_category,
            "daily_counts": daily_counts,
            "duplicate_exclusions": [item for item in excluded if item["date"] == day]}


def _quantity_groups(config, root, scope, records, allowed_dates=None, *, read_only=False, review_history=None,
                     include_pending_reviews=False):
    saved = scope.get("external_videos", [])
    local_tasks = LocalTaskClassifications(config, root)
    # Old scan records can benefit on a local refresh; no need to download or
    # rescan Drive. Work on copies so a preview cannot overwrite manual labels.
    saved = [local_tasks.apply(dict(item)) if not item.get("sheet") or not item.get("category")
             else item for item in saved]
    scope = {**scope, "external_videos": saved}
    review_history = read_review_history() if review_history is None else review_history
    ignored = {str(item.get("drive_file_id") or "") for item in saved if item.get("quantity_ignored")}
    classifications = {str(item.get("drive_file_id") or ""): item for item in saved if item.get("upload_history")}
    groups, warnings = collect_assignments(
        config, root, records, allowed_dates=allowed_dates, ignored_file_ids=ignored,
        classification_overrides=classifications, review_overrides=scope.get("review_overrides"),
        manual_review=scope.get("manual_review", {}), read_only=read_only, review_history=review_history,
        include_pending_reviews=include_pending_reviews,
    )
    scanned = set(scope.get("daily_scans", {}))
    revisions = _revision_deliveries(saved)
    scanned_ids = {str(item.get("drive_file_id") or "") for item in saved
                   if item.get("daily_scan_date") in scanned and not item.get("missing_from_daily")
                   and (str(item.get("drive_file_id") or ""), _date(item.get("batch_date"))) not in revisions}
    remaining = {}
    for key, videos in groups.items():
        if key[1] not in scanned:
            kept = [video for video in videos if str(video.get("drive_file_id") or "") not in scanned_ids
                    and (str(video.get("drive_file_id") or ""), key[1]) not in revisions]
            if kept:
                remaining[key] = kept
    external, external_warnings = _external_assignments(
        scope, default_task_creator(config), remaining, review_history=review_history,
        include_pending_reviews=include_pending_reviews,
    )
    for key, videos in external.items():
        remaining.setdefault(key, []).extend(videos)
    return remaining, warnings + external_warnings


def _all_delivery_overview(config, root, day, scope, records=None):
    """Read-only view: add still-unreviewed first deliveries, never overwrite copies."""
    records = list(all_video_upload_records(config, read_only=True) if records is None else records)
    first_days, overwrites = {}, set()
    for record in records:
        if record.get("source") != "upload":
            continue
        file_id, batch_day = str(record.get("drive_file_id") or ""), _date(record.get("batch_date"))
        if not file_id or not batch_day:
            continue
        if str(record.get("drive_action") or "").startswith("updated"):
            overwrites.add((file_id, batch_day))
        else:
            first_days[file_id] = min(batch_day, first_days.get(file_id, batch_day))

    def protect_revision(item):
        file_id, batch_day = str(item.get("drive_file_id") or ""), _date(item.get("batch_date"))
        first_day = first_days.get(file_id)
        if batch_day and ((first_day and first_day < batch_day)
                          or ((file_id, batch_day) in overwrites and first_day != batch_day)):
            return {**item, "possible_revision": True}
        return item

    # A rescan may retain a shortcut without its revision flag; reconcile
    # against original upload dates before applying the looser review gate.
    scope = {**scope, "external_videos": [protect_revision(item) for item in scope.get("external_videos", [])]}
    groups, _ = _quantity_groups(config, root, scope, records, read_only=True, include_pending_reviews=True)
    groups = _prepare_video_content(groups, records, dict(scope.get("content_cache", {})))
    groups, _ = deduplicate_video_groups(groups)
    groups = {key: videos for key, videos in groups.items() if key[1] == day}
    groups, _, _ = _adjust_fl_oral_counts(
        groups, CategoryStore(config).load()[0], dict(scope.get("duration_cache", {}))
    )
    return {"date": day, "daily_counts": _daily_count_rows(groups)}


def set_daily_quantity_manual_review(config, root, file_ids, status, state_path=None):
    """Persist the verdict and rebuild its local counts together, with no Google calls."""
    if status is not None and (not isinstance(status, str) or status not in MANUAL_REVIEW_STATES):
        raise ValueError("无效的人工审核状态。")
    ids = {str(value) for value in file_ids if value}
    if not ids:
        raise ValueError("请选择有网盘文件 ID 的视频。")
    path = Path(state_path or STATE_FILE)
    key = _scope_key(config, root)
    root = Path(root).resolve()
    creator = default_task_creator(config)
    table = str(config.get("task_table_file_name") or "任务登记表格.ods").strip()
    from model.DailyQuantityCopy import update_cached_counts
    store = _sqlite_store(path)

    with _LOCK:
        if store is None:
            state = _load_state(path, strict=True, scope=key)
            scope = state.setdefault(key, {})
        else:
            with store.snapshot() as db:
                scope_version = store.version(db, key)
                scope = store.read_scope(db, key, parts={
                    "external_videos", "daily_scans", "manual_review", "review_overrides",
                    "content_cache", "duration_cache", "local_previews",
                }, creator=creator)
        records = all_video_upload_records(config, read_only=True)
        known, dates, selected_records = set(), set(), []
        for item in scope.get("external_videos", []):
            file_id = str(item.get("drive_file_id") or "")
            if file_id in ids:
                known.add(file_id)
                selected_records.append(item)
                if day := _date(item.get("batch_date")):
                    dates.add(day)
        for item in records:
            file_id = str(item.get("drive_file_id") or "")
            if file_id in ids and item.get("source") == "upload" and _project_ods(root, item, table) is not None:
                known.add(file_id)
                selected_records.append(item)
                if day := _date(item.get("batch_date")):
                    dates.add(day)
        if ids - known:
            raise ValueError("所选视频已不在当前统计范围，请重新打开每日数量后再标记。")
        manual = scope.setdefault("manual_review", {})
        for file_id in ids:
            if status is None:
                manual.pop(file_id, None)
            else:
                manual[file_id] = status
        review_history = read_review_history()
        groups, warnings = _quantity_groups(config, root, scope, records, read_only=True, review_history=review_history)
        content_cache = dict(scope.get("content_cache", {}))
        groups = _prepare_video_content(groups, records, content_cache)
        previews = scope.setdefault("local_previews", {}).setdefault(creator, {})
        # A change can displace a known duplicate on another cached date.
        # Use verified content evidence, never equal filenames, to find it.
        fingerprints = set()
        for item in selected_records:
            version = _duration_fields(item)["duration_version"]
            cache_key = json.dumps([str(item["drive_file_id"]), version])
            if fingerprint := video_content_key(item) or video_content_key(content_cache.get(cache_key, {})):
                fingerprints.add(fingerprint)
        if fingerprints:
            for group, videos in groups.items():
                if group[1] in previews and any(video_content_key(video) in fingerprints for video in videos):
                    dates.add(group[1])
        groups, _duplicates = deduplicate_video_groups(groups)
        groups = {group: videos for group, videos in groups.items() if group[1] in dates}
        groups, duration_warnings, _adjustments = _adjust_fl_oral_counts(
            groups, CategoryStore(config).load()[0], dict(scope.get("duration_cache", {}))
        )
        counts = _daily_count_rows(groups)
        warnings = list(dict.fromkeys([*warnings, *duration_warnings]))
        built = {}
        for day in sorted(dates):
            rows = [row for row in counts if row["date"] == day]
            built[day] = update_cached_counts(previews.get(day), day, rows, warnings, normalize=_key)
            built[day]["excludes_old_revisions"] = True
        if store is None:
            previews.update(built)
            _save_state(path, state)
        else:
            store.save_previews(key, creator, built, scope_version, manual_review=manual)
        statuses = _review_index(review_history)
        return {
            "write_mode": "offline_review", "preview_days": built, "daily_counts": counts,
            "counted": sum(row["total"] for row in counts), "warnings": warnings,
            "review_ids": sorted(ids), "review_status": status,
            "review_statuses": {file_id: statuses[file_id] for file_id in ids if file_id in statuses},
        }


def _refresh_daily_quantity_from_local(config, root, records, path, dates, sheet, dry_run):
    """Build the manual-copy view without acquiring Google credentials or clients."""
    from model.DailyQuantityCopy import update_cached_counts, valid_preview

    scope_key = _scope_key(config, root)
    creator = default_task_creator(config)
    store = _sqlite_store(path)
    with _LOCK:
        if store is None:
            state = _load_state(path, strict=True, scope=scope_key)
            scope = state.setdefault(scope_key, {})
            progress = _sync_progress_summary(scope)
        else:
            with store.snapshot() as db:
                version = store.version(db, scope_key)
                scope = store.read_scope(db, scope_key, parts={
                    "external_videos", "daily_scans", "manual_review", "review_overrides",
                    "content_cache", "duration_cache", "local_previews",
                }, creator=creator)
                progress = _sqlite_progress(store, db, scope_key)
        records = all_video_upload_records(config, read_only=True) if records is None else records
        groups, warnings = _quantity_groups(config, root, scope, records, read_only=True)
        groups = _prepare_video_content(groups, records, dict(scope.get("content_cache", {})))
        groups, duplicates = deduplicate_video_groups(groups)
        groups = {key: videos for key, videos in groups.items()
                  if (dates is None or key[1] in dates) and (sheet is None or key[0] == sheet)}
        categories = CategoryStore(config).load()[0]
        groups, duration_warnings, adjustments = _adjust_fl_oral_counts(
            groups, categories, dict(scope.get("duration_cache", {}))
        )
        counts = _daily_count_rows(groups)
        warnings = list(dict.fromkeys([*warnings, *duration_warnings]))
        previews = scope.setdefault("local_previews", {}).setdefault(creator, {})
        fallback = next((item for day, item in sorted(previews.items(), reverse=True)
                         if valid_preview(item, day) and item["tables"]), None)
        built = {}
        for day in sorted(dates if dates is not None else {row["date"] for row in counts}):
            rows = [row for row in counts if row["date"] == day]
            built[day] = update_cached_counts(
                previews.get(day), day, rows, warnings, normalize=_key, fallback=fallback)
            built[day]["excludes_old_revisions"] = True
            if sheet is not None:
                built[day]["tables"] = [table for table in built[day]["tables"] if table["sheet"] == sheet]
        # A one-sheet diagnostic never replaces the whole-day cache.
        if not dry_run and sheet is None:
            if store is None:
                previews.update(built)
                _save_state(path, state)
            else:
                store.save_previews(scope_key, creator, built, version)
        return {
            "write_mode": "local", "offline": True, "preview_days": built, "daily_counts": counts,
            "counted": sum(row["total"] for row in counts), "updated": [],
            "warnings": list(dict.fromkeys([*warnings, *(w for view in built.values() for w in view["warnings"])])),
            "duplicate_exclusions": [item for item in duplicates
                                     if (dates is None or item["date"] in dates)
                                     and (sheet is None or item["sheet"] == sheet)],
            "automatic_classifications": adjustments, "category_options": categories,
            "sync_progress": progress,
        }


def reconcile_daily_quantity(
    config, root, service=None, records=None, state_path=None, dry_run=False,
    drive_service=None, only_sheet=None, only_dates=None, verify_content=False,
    manual_refresh=False, write_cloud=True, read_cloud_template=False,
):
    """Manual-copy mode is local unless a separate template read is explicitly requested."""
    if type(write_cloud) is not bool: raise ValueError('云端填写选项必须为明确的开关值。')
    state_path = Path(state_path or STATE_FILE)
    selected_dates = None if only_dates is None else set(only_dates)
    if selected_dates is not None and any(_date(day) != day for day in selected_dates):
        raise ValueError("定向补填日期必须为 YYYY-MM-DD。")
    if not write_cloud and not read_cloud_template:
        return _refresh_daily_quantity_from_local(config, root, records, state_path, selected_dates,
                                                  only_sheet, dry_run)
    spreadsheet_id = _cloud_sheet_id(config)
    if not default_task_creator(config):
        raise ValueError(f"读取或填写本人云端表格区域需要「{DEFAULT_CREATOR_LOCATION}」；本地统计不需要。")
    scope = _scope_key(config, root)
    def selected(key):
        return (only_sheet is None or key[0] == only_sheet) and (
            selected_dates is None or key[1] in selected_dates)
    with _LOCK:
        state = _load_state(state_path, scope=scope)
        previous = state.get(scope, {})
        old_cells = previous.get("cells", {}) if isinstance(previous, dict) else {}
        # Older records did not distinguish a user exclusion from a scan
        # default.  If one was previously written, require an explicit choice
        # before changing that cell on a later refresh.
        uncertain_ids = {
            str(item.get("drive_file_id"))
            for item in previous.get("external_videos", [])
            if item.get("drive_file_id") and item.get("included") is False
            and not item.get("manual_included") and not item.get("quantity_ignored")
            and not item.get("possible_revision")
        }
        synced_uncertain = {
            str(video.get("drive_file_id"))
            for key, cell in old_cells.items() if selected(json.loads(key))
            for video in cell.get("videos", [])
            if str(video.get("drive_file_id")) in uncertain_ids
        }
        if synced_uncertain and write_cloud:
            raise ValueError(
                f"有 {len(synced_uncertain)} 条旧版视频的计数选择不明确，且曾写入每日数量。"
                "为避免自动改动表格，请先在每日数量的文件清单里逐条确认是否计数并保存；"
                "本次未写入。"
            )
        service = service or load_sheets_service(config, "task_submission_sheet")
        metadata = service.spreadsheets().get(
            spreadsheetId=spreadsheet_id,
            fields="sheets(properties(title,gridProperties(rowCount,columnCount)))",
        ).execute()
        sizes = {
            item["properties"]["title"]: item["properties"].get("gridProperties", {})
            for item in metadata.get("sheets", [])
        }
        if only_sheet is not None and only_sheet not in sizes:
            raise ValueError("指定的统计分页不存在；未填写。")
        names = sorted(sizes)
        ranges = [sheet_range(name, "A1:{}{}".format(
            column_to_letter(sizes[name].get("columnCount", 1)),
            sizes[name].get("rowCount", 1),
        )) for name in names]
        response = service.spreadsheets().values().batchGet(
            spreadsheetId=spreadsheet_id,
            ranges=ranges,
            valueRenderOption="FORMULA",
        ).execute() if ranges else {"valueRanges": []}
        snapshots = {
            name: item.get("values", [])
            for name, item in zip(names, response.get("valueRanges", []))
        }
        # Names in column B may be formulas.  Match against their displayed
        # values, while retaining FORMULA snapshots for safe numeric writes.
        label_ranges = [sheet_range(name, "A1:C{}".format(
            sizes[name].get("rowCount", 1))) for name in names]
        label_response = service.spreadsheets().values().batchGet(
            spreadsheetId=spreadsheet_id,
            ranges=label_ranges,
            valueRenderOption="FORMATTED_VALUE",
        ).execute() if label_ranges else {"valueRanges": []}
        label_snapshots = {
            name: item.get("values", [])
            for name, item in zip(names, label_response.get("valueRanges", []))
        }
        category_options = _category_options(
            label_snapshots, default_task_creator(config)
        )
        # Date headers commonly descend through formulas (=G1-1, ...).
        # FORMULA is essential for protecting numeric target cells, but cannot
        # identify those dates. Read only the two header rows as calculated
        # serials, independent of the spreadsheet's date display/locale.
        header_ranges = [sheet_range(name, "A1:{}{}".format(
            column_to_letter(sizes[name].get("columnCount", 1)),
            min(2, sizes[name].get("rowCount", 1)),
        )) for name in names]
        header_response = service.spreadsheets().values().batchGet(
            spreadsheetId=spreadsheet_id,
            ranges=header_ranges,
            valueRenderOption="UNFORMATTED_VALUE",
            dateTimeRenderOption="SERIAL_NUMBER",
        ).execute() if header_ranges else {"valueRanges": []}
        header_values = header_response.get("valueRanges", [])
        if len(header_values) != len(names):
            raise RuntimeError("日期/时段表头读取不完整；本次未写入，请稍后重试。")
        header_snapshots = {name: item.get("values", [])
                            for name, item in zip(names, header_values)}
        period_columns = {sheet: _period_columns(rows) for sheet, rows in header_snapshots.items()}
        date_headers = {sheet: tuple(_date(raw) for raw in rows[0]) if rows else ()
                        for sheet, rows in header_snapshots.items()}
        retirement_cache = {}
        def retired(key):
            identity = tuple(key[:3])
            if identity not in retirement_cache:
                sheet, day, slot = identity
                retirement_cache[identity] = (sheet in period_columns and
                    _retired_period(period_columns[sheet], day, slot, date_headers[sheet]))
            return retirement_cache[identity]
        allowed_dates = {
            parsed
            for rows in header_snapshots.values()
            for raw in (rows[0] if rows else [])
            if (parsed := _date(raw))
        }
        records = all_video_upload_records(config) if records is None else records
        groups, warnings = _quantity_groups(
            config, root, previous, records, allowed_dates if write_cloud else None,
        )
        # Keep old local records and known hashes as deduplication evidence,
        # but do not query unavailable old media for cells no longer on the
        # sheet. A removed date must not block today's independent work.
        retired_periods = sorted({tuple(key[:3])
            for key in list(groups) + [json.loads(key) for key in old_cells]
            if selected(key) and retired(key)})
        retired_periods = [{"sheet": sheet, "date": day, "slot": slot}
                           for sheet, day, slot in retired_periods]
        verify_keys = {key for key in groups if selected(key) and (not write_cloud or not retired(key))}
        content_cache = dict(previous.get("content_cache", {}))
        groups = _prepare_video_content(groups, records, content_cache,
                                        drive_service, verify=verify_content, verify_keys=verify_keys)
        groups, duplicate_exclusions = deduplicate_video_groups(groups)
        groups = {key: videos for key, videos in groups.items() if selected(key) and (not write_cloud or not retired(key))}
        duplicate_exclusions = [item for item in duplicate_exclusions if selected((
            item["sheet"], item["date"], item["slot"], item["category"], "")) and not retired((
            item["sheet"], item["date"], item["slot"]))]
        duration_cache = dict(previous.get("duration_cache", {}))
        groups, duration_warnings, adjustments = _adjust_fl_oral_counts(
            groups, category_options, duration_cache, drive_service, read_remote=True
        )
        warnings.extend(duration_warnings)
        daily_counts = _daily_count_rows(groups)
        counted = sum(row["total"] for row in daily_counts)
        from model.DailyQuantityCopy import make_copy_tables
        cache_days = selected_dates if selected_dates is not None else {row['date'] for row in daily_counts}
        if write_cloud: cache_days={day for day in cache_days if day in allowed_dates}
        previews = copy.deepcopy(previous.get('local_previews', {}))
        creator = default_task_creator(config)
        person = previews.setdefault(creator, {})
        built = {}
        for day in sorted(cache_days):
            day_counts = [row for row in daily_counts if row['date'] == day]
            tables, table_warnings = make_copy_tables(day, creator, day_counts, label_snapshots, header_snapshots,
                owner_rows=_creator_category_rows, periods=_period_columns, normalize=_key)
            built[day] = {'schema':1,'date':day,'tables':tables,'daily_counts':day_counts,
                'excludes_old_revisions':True,
                'counted':sum(row['total'] for row in day_counts),
                'warnings':list(dict.fromkeys([*warnings,*table_warnings])),
                'cached_at':datetime.now().astimezone().isoformat(timespec='seconds')}
            person[day] = built[day]
        if not write_cloud:
            if not dry_run:
                state[scope] = {**previous,'content_cache':content_cache,'duration_cache':duration_cache,
                                'local_previews':previews}
                _save_state(state_path,state)
            return {'updated':[],'warnings':list(dict.fromkeys([*warnings,*(w for p in built.values() for w in p['warnings'])])),
                'counted':counted,'daily_counts':daily_counts,'category_options':category_options,
                'duplicate_exclusions':duplicate_exclusions,'automatic_classifications':adjustments,
                'write_mode':'local','preview_days':built,'sync_progress':_sync_progress_summary(previous)}
        desired = {
            json.dumps(key, ensure_ascii=False): videos for key, videos in groups.items()
        }
        relevant = {key for key in set(desired) | set(old_cells)
                    if selected(json.loads(key)) and not retired(json.loads(key))}
        if not relevant:
            next_state = {**previous, 'local_previews':previews,"last_refresh_warning_count": len(warnings),
                          "updated_at": datetime.now().astimezone().isoformat(timespec="seconds")}
            if not dry_run:
                if not retired_periods:
                    _record_manual_refresh(next_state, manual_refresh, {}, selected_dates)
                state[scope] = next_state
                _save_state(state_path, state)
            return {"updated": [], "warnings": warnings, "counted": 0,
                    "retired_periods": retired_periods,
                    "duplicate_exclusions": duplicate_exclusions,
                    "automatic_classifications": adjustments,
                    "category_options": category_options, "daily_counts": daily_counts,
                    'write_mode':'cloud','preview_days':built,
                    "sync_progress": _sync_progress_summary(previous if dry_run else next_state)}

        updates = []
        pending = []
        next_cells = dict(old_cells)
        verified_cells = {}
        for key in sorted(relevant):
            sheet, day, slot, category, creator = json.loads(key)
            if sheet not in snapshots:
                warnings.append(f"统计分页不存在：{sheet}")
                continue
            try:
                row, col = _find_cell(snapshots[sheet], day, slot, creator,
                                      category, label_snapshots.get(sheet), period_columns[sheet])
                raw = _value(snapshots[sheet], row, col)
                current = _number(raw)
            except (ValueError, TypeError) as exc:
                warnings.append(f"{sheet} / {day} / {category}：{exc}")
                continue
            prior = old_cells.get(key)
            desired_count = len(desired.get(key, []))
            if prior is None and current != 0 and current == desired_count:
                next_cells[key] = {"base": 0, "written": current,
                                   "videos": desired.get(key, [])}
                verified_cells[key] = next_cells[key]
                continue
            if prior is None and current != 0:
                warnings.append(f"{sheet} / {day} / {category}：已有手填数字 {current}，未覆盖；请先核对")
                continue
            if prior is not None and current != prior.get("written"):
                warnings.append(f"{sheet} / {day} / {category}：数字已被外部修改，未覆盖")
                continue
            base = int(prior.get("base", 0)) if prior else 0
            target = base + desired_count
            next_entry = {"base": base, "written": target,
                          "videos": desired.get(key, [])}
            if target != current:
                a1 = sheet_range(sheet, f"{column_to_letter(col + 1)}{row + 1}")
                updates.append({"range": a1, "values": [[target]]})
                pending.append((key, next_entry, a1, target))
            else:
                next_cells[key] = next_entry
                verified_cells[key] = next_entry
        if updates and not dry_run:
            result = service.spreadsheets().values().batchUpdate(
                spreadsheetId=spreadsheet_id,
                body={"valueInputOption": "RAW", "data": updates},
            ).execute()
            changed = result.get("totalUpdatedCells")
            if changed is not None and changed != len(updates):
                raise RuntimeError(
                    f"Google 表格仅确认更新 {changed}/{len(updates)} 格；"
                    "请先核对线上数字，再重新刷新"
                )
        for key, entry, _, _ in pending:
            next_cells[key] = entry
            verified_cells[key] = entry
        if not dry_run:
            state[scope] = {**previous, 'local_previews':previews,
                            "content_cache": content_cache,
                            "duration_cache": duration_cache,
                            "last_refresh_warning_count": len(warnings),
                            "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                            "cells": next_cells}
            if verified_cells or not retired_periods:
                _record_manual_refresh(state[scope], manual_refresh, verified_cells, selected_dates)
            _save_state(state_path, state)
        return {"updated": [{"range": a1, "count": number}
                            for _, _, a1, number in pending],
                "warnings": warnings,
                "retired_periods": retired_periods,
                "duplicate_exclusions": duplicate_exclusions,
                "automatic_classifications": adjustments,
                "counted": counted,
                "daily_counts": daily_counts,
                "category_options": category_options,
                'write_mode':'cloud','preview_days':built,
                "sync_progress": _sync_progress_summary(previous if dry_run else state[scope])}


def cached_daily_quantity_preview(config, root, day, state_path=None):
    """Read a saved view only: no scan, history traversal, or Google calls."""
    if _date(day) != day: raise ValueError('请选择有效日期。')
    creator = default_task_creator(config)
    previous = _read_local_parts(config, root, state_path, {"local_previews", "external_videos"},
                                 video_day=day, revision_only=True, creator=creator, preview_day=day)
    value = previous.get('local_previews',{}).get(creator,{}).get(day)
    if value is not None:
        from model.DailyQuantityCopy import valid_preview
        if not valid_preview(value,day):raise ValueError('该日期缓存格式无效，请点击刷新重建；历史统计和分类未修改。')
        if not value.get("excludes_old_revisions") and any(
            item.get("possible_revision") and _date(item.get("batch_date")) == day
            for item in previous.get("external_videos", [])
        ):
            # Keep the old cache as a layout source, not as valid numbers.
            return {"write_mode": "cache", "cache_date": day, "preview_days": {},
                    "cache_miss": True, "cache_stale": True}
    return {'write_mode':'cache','cache_date':day,'preview_days':{day:copy.deepcopy(value)} if value else {},
            'cache_miss':not bool(value)}
