"""Persistent, one-way Google Drive material folder synchronization.

The history is keyed by Drive file id and remote revision.  A local file that
the user moved or deleted therefore stays consumed and is not downloaded again
until its remote revision changes or the user explicitly forces a download.
"""

from __future__ import annotations

from model.AppDataStorage import data_io, data_file, data_directory

import json
import os
import threading
import time
import uuid
from pathlib import Path

from app_paths import APP_ROOT, DATA_ROOT
from model.GoogleDriveDownloader import jfif_content_extension, safe_filename
from model.GoogleDriveHelper import (
    get_remote_file,
    is_retryable_metadata_error,
    load_drive_service,
    retry_sleep_seconds,
)
from model.MaterialDuplicateIndex import MaterialDuplicateIndex
from model.InventoryArchive import finish_download, suffix as archive_suffix
from model.InventoryDownloadPool import DOWNLOAD_WORKERS, DriveDownloadClients, FileProgress, completed_downloads
from model.TransferConcurrency import file_workers
from model.MaterialSourceDownloader import (
    GOOGLE_FOLDER_MIME,
    GOOGLE_NATIVE_PREFIX,
    GOOGLE_SHORTCUT_MIME,
    NATIVE_EXPORTS,
    parse_material_drive_link,
)


DEFAULT_MATERIAL_SYNC_STATE_FILE = DATA_ROOT / "MaterialDriveSyncState.json"
DEFAULT_MATERIAL_SYNC_DIRECTORY = APP_ROOT / "MaterialLibrary" / "网盘同步素材"
MATERIAL_SYNC_CONFIG_KEYS = {
    "enabled": "material_drive_sync_enabled",
    "folder_url": "material_drive_sync_folder_url",
    "local_dir": "material_drive_sync_local_dir",
    "material_id": "material_drive_sync_material_id",
    "interval_minutes": "material_drive_sync_interval_minutes",
    "auto_extract": "inventory_auto_extract_archives",
}


def normalize_material_sync_settings(config):
    config = config or {}
    try:
        interval = int(config.get(MATERIAL_SYNC_CONFIG_KEYS["interval_minutes"], 5))
    except (TypeError, ValueError):
        interval = 5
    return {
        "enabled": bool(config.get(MATERIAL_SYNC_CONFIG_KEYS["enabled"], False)),
        "folder_url": str(
            config.get(MATERIAL_SYNC_CONFIG_KEYS["folder_url"], "") or ""
        ).strip(),
        "local_dir": str(
            config.get(
                MATERIAL_SYNC_CONFIG_KEYS["local_dir"],
                DEFAULT_MATERIAL_SYNC_DIRECTORY,
            )
            or DEFAULT_MATERIAL_SYNC_DIRECTORY
        ).strip(),
        "material_id": str(
            config.get(MATERIAL_SYNC_CONFIG_KEYS["material_id"], "") or ""
        ).strip(),
        "interval_minutes": max(1, min(1440, interval)),
        "auto_extract": config.get(MATERIAL_SYNC_CONFIG_KEYS["auto_extract"], True) is not False,
    }


def update_material_sync_config(config, settings):
    normalized = normalize_material_sync_settings({
        MATERIAL_SYNC_CONFIG_KEYS[key]: value for key, value in settings.items()
    })
    for key, config_key in MATERIAL_SYNC_CONFIG_KEYS.items():
        config[config_key] = normalized[key]
    return config


class MaterialSyncStateStore:
    def __init__(self, path=None):
        self.path = Path(path or DEFAULT_MATERIAL_SYNC_STATE_FILE)
        self._lock = threading.RLock()

    def load(self):
        with self._lock:
            if not self.path.is_file():
                return {"version": 1, "folder_id": "", "files": {}}
            try:
                value = json.loads(data_file(self.path).read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError) as error:
                raise ValueError(
                    "网盘素材同步历史损坏，已停止自动同步以避免重复下载："
                    f"{self.path}"
                ) from error
            if not isinstance(value, dict):
                raise ValueError(
                    "网盘素材同步历史格式无效，已停止自动同步以避免重复下载："
                    f"{self.path}"
                )
            files = value.get("files", {}) if isinstance(value, dict) else {}
            return {
                "version": 1,
                "folder_id": str(value.get("folder_id", "")),
                "local_root": str(value.get("local_root", "")),
                "last_checked_at": float(value.get("last_checked_at", 0) or 0),
                "files": dict(files) if isinstance(files, dict) else {},
            }

    def save(self, state):
        with self._lock:
            data_directory(self.path.parent).ensure(parents=True, exist_ok=True)
            temporary = self.path.with_name(
                f"{self.path.name}.{uuid.uuid4().hex}.tmp"
            )
            try:
                data_file(temporary).write_text_direct(
                    json.dumps(state, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                data_io.replace(str(temporary), str(self.path))
            finally:
                try:
                    data_file(temporary).unlink()
                except OSError:
                    pass


def _execute_with_retry(factory, max_retries=4):
    for attempt in range(max_retries + 1):
        try:
            return factory().execute()
        except Exception as error:
            if attempt >= max_retries or not is_retryable_metadata_error(error):
                raise
            time.sleep(retry_sleep_seconds(attempt + 1))


def _folder_children(service, folder_id):
    children = []
    page_token = None
    while True:
        response = _execute_with_retry(
            lambda: service.files().list(
                q=f"'{folder_id}' in parents and trashed = false",
                fields=(
                    "nextPageToken,files(id,name,mimeType,size,modifiedTime,"
                    "md5Checksum,shortcutDetails(targetId,targetMimeType),"
                    "capabilities(canDownload))"
                ),
                pageSize=1000,
                pageToken=page_token,
                spaces="drive",
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            )
        )
        children.extend(response.get("files", []))
        page_token = response.get("nextPageToken")
        if not page_token:
            return children


def _safe_part(value, fallback="素材"):
    return safe_filename(str(value or fallback), fallback)[0][:180]


def _collect_remote_files(service, folder_id, relative=(), active=None):
    active = set() if active is None else active
    if folder_id in active:
        return []
    active.add(folder_id)
    result = []
    try:
        for raw in _folder_children(service, folder_id):
            item = dict(raw)
            mime_type = str(item.get("mimeType") or "")
            if mime_type == GOOGLE_SHORTCUT_MIME:
                target_id = str(item.get("shortcutDetails", {}).get("targetId") or "")
                if not target_id:
                    continue
                target = get_remote_file(service, target_id)
                target = dict(target)
                target["name"] = item.get("name") or target.get("name")
                item = target
                mime_type = str(item.get("mimeType") or "")
            name = _safe_part(item.get("name") or item.get("id"))
            if mime_type == GOOGLE_FOLDER_MIME:
                result.extend(
                    _collect_remote_files(
                        service,
                        str(item.get("id") or ""),
                        relative + (name,),
                        active,
                    )
                )
                continue
            item["relative_parts"] = relative + (name,)
            result.append(item)
    finally:
        active.discard(folder_id)
    return result


def _download_parts(item):
    mime_type = str(item.get("mimeType") or "")
    parts = list(item.get("relative_parts") or ())
    if mime_type.startswith(GOOGLE_NATIVE_PREFIX):
        export = NATIVE_EXPORTS.get(mime_type)
        if export is None:
            return None
        _export_mime, extension = export
        if parts and not parts[-1].casefold().endswith(extension):
            parts[-1] += extension
    return parts


def _download_request(service, item):
    mime_type = str(item.get("mimeType") or "")
    parts = _download_parts(item)
    if parts is None:
        return None, list(item.get("relative_parts") or ())
    if mime_type.startswith(GOOGLE_NATIVE_PREFIX):
        export_mime, _extension = NATIVE_EXPORTS[mime_type]
        request = service.files().export_media(
            fileId=item["id"],
            mimeType=export_mime,
        )
    else:
        if item.get("capabilities", {}).get("canDownload") is False:
            return None, parts
        request = service.files().get_media(
            fileId=item["id"],
            supportsAllDrives=True,
        )
    return request, parts


def _signature(item):
    return "|".join((
        str(item.get("md5Checksum") or ""),
        str(item.get("modifiedTime") or ""),
        str(item.get("size") or ""),
        str(item.get("mimeType") or ""),
        "/".join(item.get("relative_parts") or ()),
    ))


def _destination_keys(item):
    parts = _download_parts(item) or item.get("relative_parts") or ()
    if not parts:
        return ()
    raw = Path(parts[-1])
    names = [raw.name]
    if raw.suffix.casefold() == ".jfif":
        names.extend(raw.with_suffix(ext).name for ext in (".jpg", ".jpeg", ".png"))
    return tuple("/".join((*parts[:-1], name)).casefold() for name in names)


def _download_item(service, item, local_root, progress_callback=None, cancelled=None):
    from googleapiclient.http import MediaIoBaseDownload

    request, parts = _download_request(service, item)
    if request is None or not parts:
        return None
    parent = Path(local_root).joinpath(*parts[:-1])
    data_directory(parent).ensure(parents=True, exist_ok=True)
    requested_target = parent / parts[-1]
    part = requested_target.with_name(requested_target.name + ".part")
    if progress_callback:
        progress_callback(f"正在同步：{'/'.join(parts)}")
    try:
        with data_io.open(part,"wb") as stream:
            downloader = MediaIoBaseDownload(stream, request, chunksize=2 * 1024 * 1024)
            done = False
            while not done:
                if cancelled and cancelled():
                    raise InterruptedError("网盘同步已取消，已完成的文件保留。")
                _status, done = downloader.next_chunk(num_retries=4)
            if cancelled and cancelled():
                raise InterruptedError("网盘同步已取消，已完成的文件保留。")
        target = requested_target
        if requested_target.suffix.casefold() == ".jfif":
            target = requested_target.with_suffix(jfif_content_extension(part))
        data_io.replace(str(part), str(target))
        if target != requested_target and requested_target.exists():
            try:
                data_file(requested_target).unlink()
            except OSError:
                pass
        return target
    finally:
        try:
            data_file(part).unlink()
        except OSError:
            pass


def sync_material_drive_folder(
    settings,
    state_store=None,
    force_ids=None,
    adopt_existing=False,
    service_factory=load_drive_service,
    progress_callback=None,
    material_root=None,
    cancelled=None,
    file_progress=None,
    workers=DOWNLOAD_WORKERS,
):
    settings = normalize_material_sync_settings({
        MATERIAL_SYNC_CONFIG_KEYS[key]: value for key, value in settings.items()
    })
    link = parse_material_drive_link(settings["folder_url"])
    if not link.is_folder:
        raise ValueError("持续同步来源必须是 Google Drive 文件夹链接。")
    local_root = Path(settings["local_dir"])
    data_directory(local_root).ensure(parents=True, exist_ok=True)
    # Most polls find no changed remote files. Build the size index only when
    # an automatic download is actually needed.
    duplicate_index = None
    resolved_local_root = str(local_root.resolve())
    state_store = state_store or MaterialSyncStateStore()
    state = state_store.load()
    # A different source folder gets an independent history.  Keeping stale
    # entries would make coincidentally identical ids/statuses misleading.
    if (
        state.get("folder_id") != link.file_id
        or os.path.normcase(str(state.get("local_root") or ""))
        != os.path.normcase(resolved_local_root)
    ):
        state = {
            "version": 1,
            "folder_id": link.file_id,
            "local_root": resolved_local_root,
            "files": {},
        }
    service = service_factory()
    remote_files = _collect_remote_files(service, link.file_id)
    # Drive permits two different ids with the same name in one folder.  Give
    # every member of such a collision a stable id suffix instead of silently
    # overwriting whichever one happened to be listed first.
    path_groups = {}
    for item in remote_files:
        for key in _destination_keys(item):
            path_groups.setdefault(key, []).append(item)
    collisions = {id(item) for group in path_groups.values() if len(group) > 1 for item in group}
    reserved = {key for key, group in path_groups.items() if all(id(item) not in collisions for item in group)}
    for item in sorted(remote_files, key=lambda item: str(item.get("id") or "")):
        if id(item) not in collisions:
            continue
        parts = list(item["relative_parts"])
        path = Path(parts[-1])
        token = _safe_part(str(item.get("id") or "")[:8], "文件")
        counter = 1
        while True:
            suffix = token if counter == 1 else f"{token}-{counter}"
            item["relative_parts"] = (*parts[:-1], f"{path.stem} [{suffix}]{path.suffix}")
            keys = _destination_keys(item)
            if not reserved.intersection(keys):
                reserved.update(keys)
                break
            counter += 1
    force_ids = {str(value) for value in (force_ids or ())}
    current_ids = {str(item.get("id") or "") for item in remote_files}
    downloaded = []
    skipped = 0
    duplicates = 0
    errors = []
    now = time.time()
    jobs = []

    for item in remote_files:
        if cancelled and cancelled():
            break
        file_id = str(item.get("id") or "")
        if not file_id:
            continue
        current_ids.add(file_id)
        signature = _signature(item)
        previous = dict(state["files"].get(file_id) or {})
        if adopt_existing and not previous and file_id not in force_ids:
            parts = _download_parts(item)
            existing = local_root.joinpath(*parts) if parts else None
            if existing is not None and existing.suffix.casefold() == ".jfif":
                candidates = (
                    existing,
                    existing.with_suffix(".jpg"),
                    existing.with_suffix(".jpeg"),
                    existing.with_suffix(".png"),
                )
                existing = next((path for path in candidates if path.is_file()), existing)
            if existing is not None and existing.is_file():
                previous = {
                    "id": file_id,
                    "local_path": str(existing.resolve()),
                    "local_status": "present",
                    "remote_signature": signature,
                    "adopted_at": now,
                }
        should_download = (
            file_id in force_ids
            or not previous
            or previous.get("remote_signature") != signature
        )
        previous.update({
            "id": file_id,
            "name": str(item.get("name") or ""),
            "last_seen_signature": signature,
            "modified_time": str(item.get("modifiedTime") or ""),
            "size": str(item.get("size") or ""),
            "remote_present": True,
            "last_seen_at": now,
        })
        if not should_download:
            local_path = Path(str(previous.get("local_path") or ""))
            if local_path.is_file() or (previous.get("archive_directory") is True and local_path.is_dir()):
                previous["local_status"] = (
                    "duplicate" if previous.get("local_status") == "duplicate" else "present"
                )
            else:
                previous["local_status"] = "consumed"
            state["files"][file_id] = previous
            skipped += 1
            continue
        parts = _download_parts(item)
        extract = bool(settings["auto_extract"] and parts and archive_suffix(parts[-1]))
        if file_id not in force_ids and not extract and duplicate_index is None:
            duplicate_index = MaterialDuplicateIndex(
                [local_root, material_root] if material_root is not None else [local_root])
        jobs.append((item, previous, signature, parts, extract))

    def mark_duplicate(previous, signature, duplicate):
        nonlocal skipped, duplicates
        previous.update(local_path=str(duplicate.resolve()), local_status="duplicate",
                        remote_signature=signature, deduplicated_at=now)
        previous.pop("last_error", None)
        previous.pop("archive_directory", None)
        state["files"][previous["id"]] = previous
        skipped += 1
        duplicates += 1
        if progress_callback:
            progress_callback(f"跳过重复素材：{previous['name']}（已存在：{duplicate.name}）")

    if jobs:
        meter = FileProgress(len(jobs), "网盘同步文件已处理", progress_callback, file_progress)
        workers = min(file_workers("inventory", workers), len(jobs))
        with (data_io.TemporaryDirectory(prefix=".material-sync-", suffix=".tmp", dir=local_root) as temporary,
              DriveDownloadClients(service_factory, seed=service) as clients):
            workers = clients.limit(workers)

            def pending():
                for index, (item, previous, signature, parts, extract) in enumerate(jobs):
                    if cancelled and cancelled():
                        return
                    if previous["id"] not in force_ids and not extract:
                        duplicate = duplicate_index.find_remote_md5(item.get("size"), item.get("md5Checksum"))
                        if duplicate is not None:
                            mark_duplicate(previous, signature, duplicate)
                            meter.advance()
                            continue
                    yield (Path(temporary) / str(index), item, previous, signature, parts, extract)

            def transfer(job):
                stage, item, *_ = job
                data_directory(stage).ensure()
                options = {"progress_callback": progress_callback}
                if cancelled is not None:
                    options["cancelled"] = cancelled

                def request(client):
                    if cancelled and cancelled():
                        raise InterruptedError("网盘同步已取消，未开始下载此文件。")
                    return _download_item(client, item, stage, **options)

                if workers == 1:
                    return request(service)
                return clients.call(request)

            for job, staged, error in completed_downloads(pending(), transfer, workers=workers, cancelled=cancelled):
                stage, item, previous, signature, parts, extract = job
                file_id = previous["id"]
                try:
                    if error is not None:
                        raise error
                    if staged is None:
                        previous.update(local_status="unsupported", remote_signature=signature)
                        skipped += 1
                    else:
                        target = local_root.joinpath(*Path(staged).relative_to(stage).parts)
                        duplicate = (duplicate_index.find_same_content(staged)
                                     if file_id not in force_ids and not extract else None)
                        # The previous revision at this file's own destination
                        # is not a second copy (serial downloads excluded it).
                        if duplicate is not None and duplicate.resolve() != target.resolve():
                            data_file(staged).unlink()
                            mark_duplicate(previous, signature, duplicate)
                            meter.advance()
                            continue
                        data_directory(target.parent).ensure(parents=True, exist_ok=True)
                        data_io.replace(staged, target)
                        requested = local_root.joinpath(*parts)
                        if target != requested and requested.suffix.casefold() == ".jfif":
                            data_file(requested).unlink(missing_ok=True)
                        if extract:
                            target, extracted = finish_download(target, True, log=progress_callback, cancelled=cancelled)
                        else:
                            extracted = False
                        if extracted:
                            previous["archive_directory"] = True
                        else:
                            previous.pop("archive_directory", None)
                        if duplicate_index is not None and target.is_file():
                            duplicate_index.register(target)
                        previous.update(local_path=str(target.resolve()), local_status="present",
                                        downloaded_at=now, remote_signature=signature)
                        previous.pop("last_error", None)
                        downloaded.append(str(target))
                except InterruptedError:
                    if cancelled and cancelled():
                        continue
                    raise
                except Exception as error:
                    previous["local_status"] = "error"
                    previous["last_error"] = f"{type(error).__name__}: {error}"
                    errors.append(f"{previous['name']}：{error}")
                state["files"][file_id] = previous
                meter.advance()

    for file_id, record in state["files"].items():
        if file_id not in current_ids:
            record["remote_present"] = False
            record["local_status"] = "remote_removed"
    state["last_checked_at"] = now
    state_store.save(state)
    return {
        "downloaded": downloaded,
        "downloaded_count": len(downloaded),
        "skipped_count": skipped,
        "duplicate_count": duplicates,
        "errors": errors,
        "state": state,
        "local_dir": str(local_root.resolve()),
        "cancelled": bool(cancelled and cancelled()),
    }
