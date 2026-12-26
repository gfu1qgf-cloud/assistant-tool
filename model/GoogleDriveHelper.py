
from model.AppDataStorage import data_io, data_directory
import hashlib
import json
import mimetypes
import os
import random
import re
import socket
import ssl
import time
import contextvars
from contextlib import contextmanager
from datetime import date
from functools import partial
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

from app_paths import DATA_ROOT as APP_ROOT
from model.OfflineMode import require_online
from model.TaskResultFileGuard import is_copy_temporary

CLIENT_SECRET_FILE = APP_ROOT / "GoogleDriveCredentials.json"
TOKEN_FILE = APP_ROOT / "GoogleDriveToken.json"
SCOPES = ["https://www.googleapis.com/auth/drive"]
GOOGLE_FOLDER_MIME = "application/vnd.google-apps.folder"
GOOGLE_SHORTCUT_MIME = "application/vnd.google-apps.shortcut"
UPLOAD_CHUNK_SIZE = 8 * 1024 * 1024
UPLOAD_MAX_RETRIES = 8
METADATA_MAX_RETRIES = 5

_upload_observer = contextvars.ContextVar("drive_upload_observer", default=None)


@contextmanager
def observe_uploads(context, total):
    token = _upload_observer.set({"context": context, "total": max(1, total), "done": 0,
                                  "records": []})
    try:
        yield
    finally:
        _upload_observer.reset(token)


def observed_upload_records():
    observer = _upload_observer.get()
    return list(observer["records"]) if observer else []


def _report_upload(label, fraction=0.0, finished=False):
    observer = _upload_observer.get()
    if observer is None:
        return
    observer["context"].check_canceled()
    if "emit" in observer:
        observer["emit"](label, fraction)
        return
    done, total = observer["done"], observer["total"]
    observer["context"].report(
        f"上传 {min(done + 1, total)}/{total}：{label}",
        min(90, int(90 * (done + fraction) / total)))
    if finished:
        observer["done"] += 1


def folder_name(task_date: date) -> str:
    return f"{task_date.month:02d}{task_date.day:02d}"


def drive_folder_link(folder_id: str) -> str:
    return f"https://drive.google.com/drive/folders/{folder_id}"


def collect_person_folder_links(records: Iterable[Dict], review_folder_name: str) -> Dict[str, str]:
    result = {}
    review_folder_name = str(review_folder_name or "review").strip().casefold()

    for record in records:
        prefix_text = str(record.get("remote_prefix") or "").strip()
        if prefix_text in {"", "."}:
            continue
        prefix_parts = [
            part for part in re.split(r"[\\/]+", prefix_text) if part
        ]
        if not prefix_parts or prefix_parts[0].casefold() == review_folder_name:
            continue

        folder_id = str(
            record.get("remote_prefix_root_folder_id")
            or record.get("remote_prefix_folder_id")
            or ""
        ).strip()
        if not folder_id:
            continue

        person_name = prefix_parts[0]
        result.setdefault(person_name, drive_folder_link(folder_id))

    return result


def print_person_folder_links(records: Iterable[Dict], review_folder_name: str) -> Dict[str, str]:
    links = collect_person_folder_links(records, review_folder_name)
    if not links:
        return links

    print("\n各人员 Google Drive 文件夹链接（可直接分发）：")
    print("=" * 70)
    for person_name, link in links.items():
        print(f"{person_name}：{link}")
    print("=" * 70)
    return links


def extract_drive_folder_id(value: str) -> str:
    text = value.strip()
    if not text:
        return ""

    folder_match = re.search(r"/folders/([a-zA-Z0-9_-]+)", text)
    if folder_match:
        return folder_match.group(1)

    id_match = re.search(r"[?&]id=([a-zA-Z0-9_-]+)", text)
    if id_match:
        return id_match.group(1)

    return text


def read_drive_parent_folder_id(configured_value: str = "") -> str:
    configured = extract_drive_folder_id(configured_value)
    if configured:
        return configured

    user_input = input("请输入 Google Drive 目标文件夹 ID 或文件夹链接：").strip()
    folder_id = extract_drive_folder_id(user_input)
    if not folder_id:
        raise ValueError("Google Drive 目标文件夹不能为空")

    return folder_id


class DriveAuthorizationRequired(ValueError):
    """A caller must let the user select or authorize the correct account."""


def load_drive_service(profile='task_delivery'):
    """Use only the managed credential selected for this Drive purpose."""
    require_online("Google Drive 请求")
    from model.GoogleAccounts import load_managed_service
    managed = load_managed_service('drive', profile=profile)
    if managed is None:
        raise DriveAuthorizationRequired(
            '当前数据配置尚未为「任务交付 · 网盘上传／统计」选择可用的 Google Drive 账号。'
            '请点击「网盘账号…」选择并保存能访问该目录的账号。与统计表链接无关。')
    return managed


def escape_query_text(text: str) -> str:
    return text.replace("\\", "\\\\").replace("'", "\\'")


def _is_rate_limit_403(exc: Exception) -> bool:
    try:
        content = getattr(exc, "content", b"")
        if isinstance(content, (bytes, bytearray)):
            content_str = content.decode("utf-8", errors="ignore")
        else:
            content_str = str(content or "")

        resp = getattr(exc, "resp", None)
        reason_str = str(getattr(resp, "reason", ""))
        err_str = str(exc)

        combined = f"{err_str} {content_str} {reason_str}".lower()
        normalized = combined.replace(" ", "").replace("_", "").replace("-", "")
        if "ratelimitexceeded" in normalized or "userratelimitexceeded" in normalized:
            return True
        if "ratelimit" in normalized or "userratelimit" in normalized:
            return True

        if "{" in content_str:
            import json
            try:
                data = json.loads(content_str)
                if isinstance(data, dict):
                    err_obj = data.get("error", {})
                    if isinstance(err_obj, dict):
                        for err in err_obj.get("errors", []):
                            if isinstance(err, dict):
                                r = str(err.get("reason", "")).lower()
                                if r in {"ratelimitexceeded", "userratelimitexceeded"}:
                                    return True
                                m = str(err.get("message", "")).lower()
                                if "rate limit" in m or "quota" in m:
                                    return True
                        msg = str(err_obj.get("message", "")).lower()
                        if "rate limit" in msg or "quota" in msg:
                            return True
            except Exception:
                pass
    except Exception:
        pass
    return False


def is_retryable_upload_error(exc: Exception) -> bool:
    try:
        from googleapiclient.errors import HttpError
    except Exception:
        HttpError = None

    status = None
    resp = getattr(exc, "resp", None)
    if resp is not None:
        try:
            status = int(getattr(resp, "status", None))
        except (ValueError, TypeError):
            pass

    if status is None and HttpError is not None and isinstance(exc, HttpError):
        try:
            status = int(getattr(exc.resp, "status", None))
        except (ValueError, TypeError):
            pass

    if status is not None:
        if status in {429, 500, 502, 503, 504}:
            return True
        if status == 403 and _is_rate_limit_403(exc):
            return True
        return False

    retryable_types = (
        ssl.SSLError,
        socket.timeout,
        TimeoutError,
        ConnectionError,
        OSError,
    )
    return isinstance(exc, retryable_types)


is_retryable_metadata_error = is_retryable_upload_error


def retry_sleep_seconds(retry_count: int) -> float:
    base = min(60, 2 ** retry_count)
    return base + random.uniform(0.0, 1.5)


def _raise_parent_permission_error(error):
    """An ACL failure is not a rate limit and must not trigger account rotation."""
    try:
        if int(getattr(getattr(error, 'resp', None), 'status', 0)) != 403: return
        data = json.loads(error.content)
        reasons = {item.get('reason') for item in data.get('error', {}).get('errors', [])}
    except (ValueError, TypeError, AttributeError):
        return
    if 'insufficientParentPermissions' in reasons:
        raise PermissionError('当前网盘上传授权没有目标文件夹的写入权限。请检查“程序设置 → Google 账号 → '
                              '任务交付 · 网盘上传／统计”；保持原授权或选择有权限的账号。'
                              '目标文件夹必须允许该账号添加文件／子文件夹。表格账号不会用于网盘上传；'
                              '未自动换号、修改共享权限或重试上传。') from None


def list_remote_children(
    service,
    parent_id: str,
    name: str,
    max_retries: int = METADATA_MAX_RETRIES,
) -> List[Dict]:
    safe_name = escape_query_text(name)
    query = f"'{parent_id}' in parents and name = '{safe_name}' and trashed = false"
    for attempt in range(max_retries + 1):
        try:
            results = service.files().list(
                q=query,
                spaces="drive",
                fields="files(id,name,mimeType,md5Checksum,size,modifiedTime,webViewLink,webContentLink,shortcutDetails(targetId))",
                pageSize=20,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            ).execute()
            return results.get("files", [])
        except Exception as exc:
            if not is_retryable_upload_error(exc) or attempt >= max_retries:
                raise
            wait_seconds = retry_sleep_seconds(attempt + 1)
            time.sleep(wait_seconds)


def get_remote_file(
    service,
    file_id: str,
    max_retries: int = METADATA_MAX_RETRIES,
) -> Dict:
    for attempt in range(max_retries + 1):
        try:
            return service.files().get(
                fileId=file_id,
                fields="id,name,mimeType,md5Checksum,size,modifiedTime,webViewLink,webContentLink,trashed",
                supportsAllDrives=True,
            ).execute()
        except Exception as exc:
            if not is_retryable_upload_error(exc) or attempt >= max_retries:
                raise
            wait_seconds = retry_sleep_seconds(attempt + 1)
            time.sleep(wait_seconds)


def get_or_create_remote_folder(
    service,
    parent_id: str,
    folder_name_text: str,
    max_retries: int = METADATA_MAX_RETRIES,
) -> str:
    matches = list_remote_children(service, parent_id, folder_name_text, max_retries=max_retries)
    for item in matches:
        if item.get("mimeType") == GOOGLE_FOLDER_MIME:
            return item["id"]

    metadata = {
        "name": folder_name_text,
        "mimeType": GOOGLE_FOLDER_MIME,
        "parents": [parent_id],
    }

    for attempt in range(max_retries + 1):
        if attempt > 0:
            matches = list_remote_children(service, parent_id, folder_name_text, max_retries=max_retries)
            for item in matches:
                if item.get("mimeType") == GOOGLE_FOLDER_MIME:
                    return item["id"]

        try:
            folder = service.files().create(
                body=metadata,
                fields="id",
                supportsAllDrives=True,
            ).execute()
            print(f"已创建云端文件夹: {folder_name_text}")
            return folder["id"]
        except Exception as exc:
            _raise_parent_permission_error(exc)
            if not is_retryable_upload_error(exc) or attempt >= max_retries:
                raise
            wait_seconds = retry_sleep_seconds(attempt + 1)
            time.sleep(wait_seconds)


def ensure_remote_file_shortcut(
    service,
    target_file_id: str,
    parent_id: str,
    file_name: str,
    max_retries: int = METADATA_MAX_RETRIES,
) -> str:
    """Expose an earlier-batch file in this batch without duplicating its bytes."""
    target_file_id = str(target_file_id or "").strip()
    if not target_file_id:
        raise ValueError("无法为没有文件 ID 的视频创建快捷方式")
    metadata = {
        "name": file_name,
        "mimeType": GOOGLE_SHORTCUT_MIME,
        "parents": [parent_id],
        "shortcutDetails": {"targetId": target_file_id},
    }
    for attempt in range(max_retries + 1):
        matches = list_remote_children(service, parent_id, file_name)
        for item in matches:
            if item.get("id") == target_file_id:
                return item["id"]
            if (item.get("mimeType") == GOOGLE_SHORTCUT_MIME
                    and (item.get("shortcutDetails") or {}).get("targetId") == target_file_id):
                return item["id"]
        if any(item.get("mimeType") == GOOGLE_SHORTCUT_MIME for item in matches):
            raise ValueError(f"当日目录已有同名快捷方式，但指向其他文件：{file_name}")
        try:
            created = service.files().create(
                body=metadata,
                fields="id,name,mimeType,shortcutDetails(targetId)",
                supportsAllDrives=True,
            ).execute()
            print(f"已在本批次目录创建视频快捷方式：{file_name}")
            return created["id"]
        except Exception as exc:
            _raise_parent_permission_error(exc)
            if not is_retryable_metadata_error(exc) or attempt >= max_retries:
                raise
            time.sleep(retry_sleep_seconds(attempt + 1))
    raise RuntimeError("创建视频快捷方式失败")


def get_or_create_remote_folder_path(service, parent_id: str, relative_dir: Path) -> str:
    folder_id, _root_folder_id = get_or_create_remote_folder_path_with_root(
        service,
        parent_id,
        relative_dir,
    )
    return folder_id


def get_or_create_remote_folder_path_with_root(
    service,
    parent_id: str,
    relative_dir: Path,
) -> Tuple[str, str]:
    folder_id = parent_id
    root_folder_id = ""
    for part in relative_dir.parts:
        if part in {"", "."}:
            continue
        folder_id = get_or_create_remote_folder(service, folder_id, part)
        if not root_folder_id:
            root_folder_id = folder_id
    return folder_id, root_folder_id


def file_md5(file_path: Path) -> str:
    # Drive supplies MD5 for content comparison, not authentication/signatures.
    digest = hashlib.md5(usedforsecurity=False)
    with data_io.open(file_path,"rb") as handle:
        for chunk in iter(lambda: handle.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def is_google_native_file(file_info: Dict) -> bool:
    mime_type = file_info.get("mimeType", "")
    return mime_type.startswith("application/vnd.google-apps.")




def format_file_size(size_bytes: int) -> str:
    size = float(size_bytes)
    for unit in ["B", "KB", "MB", "GB"]:
        if size < 1024 or unit == "GB":
            return f"{size:.1f}{unit}"
        size /= 1024
    return f"{size_bytes}B"




def execute_resumable_upload(request, local_file: Path, action_text: str) -> Dict:
    file_size = local_file.stat().st_size if local_file.exists() else 0
    print(f"{action_text}: {local_file.name}（{format_file_size(file_size)}）")

    response = None
    last_reported = -1
    retry_count = 0

    while response is None:
        _report_upload(local_file.name)
        try:
            status, response = request.next_chunk()
            retry_count = 0
        except Exception as exc:
            if not is_retryable_upload_error(exc) or retry_count >= UPLOAD_MAX_RETRIES:
                print(f"  上传失败，已超过重试次数：{type(exc).__name__}: {exc}")
                raise

            retry_count += 1
            wait_seconds = retry_sleep_seconds(retry_count)
            print(f"  上传连接中断，{wait_seconds:.1f}s 后重试 {retry_count}/{UPLOAD_MAX_RETRIES}：{type(exc).__name__}")
            time.sleep(wait_seconds)
            continue

        if status:
            percent = int(status.progress() * 100)
            if response is None:
                _report_upload(local_file.name, status.progress())
            if percent >= last_reported + 5 or percent >= 99:
                print(f"  进度：{percent}%")
                last_reported = percent

    print("  进度：100%")
    return response

def upload_new_file(service, local_file: Path, parent_id: str) -> Dict:
    from googleapiclient.http import MediaFileUpload

    mime_type, _ = mimetypes.guess_type(str(local_file))
    media = MediaFileUpload(
        str(local_file),
        mimetype=mime_type,
        chunksize=UPLOAD_CHUNK_SIZE,
        resumable=True,
    )
    metadata = {"name": local_file.name, "parents": [parent_id]}
    request = service.files().create(
        body=metadata,
        media_body=media,
        fields="id,name,mimeType,md5Checksum,size,modifiedTime,webViewLink,webContentLink",
        supportsAllDrives=True,
    )
    created = execute_resumable_upload(request, local_file, "开始上传")
    print(f"已上传: {local_file} -> {created.get('id')}")
    return created


def update_existing_file(service, local_file: Path, remote_file_id: str) -> Dict:
    from googleapiclient.http import MediaFileUpload

    mime_type, _ = mimetypes.guess_type(str(local_file))
    media = MediaFileUpload(
        str(local_file),
        mimetype=mime_type,
        chunksize=UPLOAD_CHUNK_SIZE,
        resumable=True,
    )
    request = service.files().update(
        fileId=remote_file_id,
        media_body=media,
        fields="id,name,mimeType,md5Checksum,size,modifiedTime,webViewLink,webContentLink",
        supportsAllDrives=True,
    )
    updated = execute_resumable_upload(request, local_file, "开始覆盖")
    print(f"已覆盖云端文件: {local_file} -> {updated.get('id')}")
    return updated


def sync_file(
    service,
    local_file: Path,
    parent_id: str,
    preferred_file_id: str = "",
) -> Optional[Dict]:
    matches = list_remote_children(service, parent_id, local_file.name)
    # A shortcut in today's folder is only a pointer, never an upload target.
    remote_files = [
        item for item in matches
        if item.get("mimeType") not in {GOOGLE_FOLDER_MIME, GOOGLE_SHORTCUT_MIME}
    ]

    reused_previous_batch = False
    preferred_file_id = str(preferred_file_id or "").strip()
    if not remote_files and preferred_file_id:
        try:
            previous_file = get_remote_file(service, preferred_file_id)
        except Exception as exc:
            status = getattr(getattr(exc, "resp", None), "status", None)
            if status not in {403, 404}:
                raise
            print(
                "历史网盘文件已不可访问，改为在本批次新建："
                f"{local_file.name} -> {preferred_file_id}"
            )
        else:
            if (
                not previous_file.get("trashed")
                and previous_file.get("mimeType") != GOOGLE_FOLDER_MIME
                and not is_google_native_file(previous_file)
            ):
                remote_files = [previous_file]
                reused_previous_batch = True
                print(
                    "发现跨批次同名成品，沿用原链接覆盖："
                    f"{local_file.name} -> {preferred_file_id}"
                )

    if not remote_files:
        created = upload_new_file(service, local_file, parent_id)
        created["action"] = "uploaded"
        created["local_file"] = str(local_file)
        return created

    normal_files = [item for item in remote_files if not is_google_native_file(item)]
    if not normal_files:
        print(f"跳过：云端同名对象是 Google 原生文档，不能按普通文件覆盖: {local_file.name}")
        return None

    remote_file = normal_files[0]
    if len(normal_files) > 1:
        print(f"注意：云端有多个同名普通文件，只检查并更新第一个: {local_file.name}")

    local_md5 = file_md5(local_file)
    remote_md5 = remote_file.get("md5Checksum")

    if remote_md5 and remote_md5 == local_md5:
        print(f"跳过一致文件: {local_file}")
        remote_file["action"] = (
            "skipped_same_previous_batch"
            if reused_previous_batch
            else "skipped_same"
        )
        remote_file["local_file"] = str(local_file)
        if reused_previous_batch:
            try:
                remote_file["shortcut_id"] = ensure_remote_file_shortcut(
                    service, remote_file["id"], parent_id, local_file.name,
                )
            except Exception as exc:
                remote_file["shortcut_error"] = f"{type(exc).__name__}: {exc}"
                print(f"快捷方式创建失败，但原视频仍可用：{local_file.name} -> {remote_file['shortcut_error']}")
        return remote_file

    updated = update_existing_file(service, local_file, remote_file["id"])
    updated["action"] = (
        "updated_previous_batch" if reused_previous_batch else "updated"
    )
    updated["local_file"] = str(local_file)
    if reused_previous_batch:
        try:
            updated["shortcut_id"] = ensure_remote_file_shortcut(
                service, updated["id"], parent_id, local_file.name,
            )
        except Exception as exc:
            updated["shortcut_error"] = f"{type(exc).__name__}: {exc}"
            print(f"快捷方式创建失败，但原视频已覆盖：{local_file.name} -> {updated['shortcut_error']}")
    return updated

def sync_directory_contents(service, local_dir: Path, remote_parent_id: str, excluded_files=None) -> None:
    for item in sorted(local_dir.iterdir(), key=lambda path: (path.is_file(), path.name.lower())):
        if item.is_dir():
            remote_folder_id = get_or_create_remote_folder(service, remote_parent_id, item.name)
            sync_directory_contents(service, item, remote_folder_id, excluded_files=excluded_files)
        elif item.is_file():
            if (is_copy_temporary(item)
                    or os.path.normcase(str(item.resolve())) in (excluded_files or ())):
                continue
            try:
                sync_file(service, item, remote_parent_id)
            except Exception as exc:
                print(f"上传失败，跳过当前文件：{item.name} -> {type(exc).__name__}: {exc}")


def upload_local_dirs_to_drive_date_folder(
    service,
    local_dirs: Iterable[Path],
    parent_folder_id: str,
    drive_date: Optional[date] = None,
) -> None:
    upload_date = drive_date or date.today()
    remote_folder_name = folder_name(upload_date)
    remote_folder_id = get_or_create_remote_folder(service, parent_folder_id, remote_folder_name)

    print(f"\nGoogle Drive 上传日期文件夹：{remote_folder_name}（{upload_date:%Y-%m-%d}）")
    for local_dir in local_dirs:
        local_dir = Path(local_dir)
        if not local_dir.exists():
            print(f"本地目录不存在，跳过：{local_dir}")
            continue

        print(f"\n开始上传本地目录：{local_dir}")
        sync_directory_contents(service, local_dir, remote_folder_id)
        print(f"上传完成：{local_dir}")


def upload_changed_files_to_drive_date_folder(
    service,
    changed_file_batches: Iterable[Tuple[Path, Iterable[Path]]],
    parent_folder_id: str,
    drive_date: Optional[date] = None,
) -> None:
    upload_date = drive_date or date.today()
    remote_folder_name = folder_name(upload_date)
    remote_folder_id = get_or_create_remote_folder(service, parent_folder_id, remote_folder_name)

    total = 0
    print(f"\nGoogle Drive 上传日期文件夹：{remote_folder_name}（{upload_date:%Y-%m-%d}）")
    for root_dir, changed_files in changed_file_batches:
        root_dir = Path(root_dir)
        for changed_file in changed_files:
            changed_file = Path(changed_file)
            _report_upload(changed_file.name)
            if not changed_file.exists():
                print(f"本地文件不存在，跳过：{changed_file}")
                continue

            try:
                relative_path = changed_file.relative_to(root_dir)
            except ValueError:
                relative_path = Path(changed_file.name)

            target_parent_id = get_or_create_remote_folder_path(service, remote_folder_id, relative_path.parent)
            try:
                sync_file(service, changed_file, target_parent_id)
            except Exception as exc:
                print(f"上传失败，跳过当前文件：{changed_file.name} -> {type(exc).__name__}: {exc}")
            total += 1

    if total == 0:
        print("没有本次新增/更新的文件需要上传。")
    else:
        print(f"本次检查上传文件数：{total}")

def upload_routed_changed_files_to_drive_batch(
    service,
    routed_file_batches: Iterable[Tuple[Path, Iterable[Path], Path]],
    parent_folder_id: str,
    batch_date: date,
    batch_slot: str,
    preferred_file_ids: Optional[Dict[str, str]] = None,
    *,
    workers=1,
    worker_service_factory=None,
) -> List[Dict]:
    from model.DriveUploadQueue import DriveUploadQueue

    date_folder_id = get_or_create_remote_folder(service, parent_folder_id, folder_name(batch_date))
    slot_folder_id = get_or_create_remote_folder(service, date_folder_id, batch_slot)
    observer = _upload_observer.get()
    synced_files = {}
    prefix_folders = {}
    target_folders = {}
    total = 0
    print(f"\nGoogle Drive 上传批次：{folder_name(batch_date)}/{batch_slot}（{batch_date:%Y-%m-%d}）")
    queue = DriveUploadQueue(service, workers, observer, worker_service_factory)

    def send_file(client, progress, changed_file, parent, preferred):
        if progress is None or observer is None:
            return sync_file(client, changed_file, parent, preferred_file_id=preferred)
        from model.TaskDeliveryBackground import _LogSignal
        from model.TaskResultOrganizer import _SignalWriter
        from model.ThreadOutput import capture_thread_output

        context = observer["context"]
        token = _upload_observer.set({"context": context, "emit": progress})
        try:
            context.check_canceled()
            with capture_thread_output(_SignalWriter(_LogSignal(context))):
                return sync_file(client, changed_file, parent, preferred_file_id=preferred)
        finally:
            _upload_observer.reset(token)

    def accept_file(order, synced, error, changed_file, target_key, prefix_key, fields):
        nonlocal total
        total += 1
        if error is not None:
            if getattr(getattr(error, "resp", None), "status", None) in (404, 410):
                target_folders.pop(target_key, None)
                prefix_folders.pop(prefix_key, None)
            print(f"上传失败，跳过当前文件：{changed_file.name} -> {type(error).__name__}: {error}")
        elif synced:
            synced_files[order] = {**synced, **fields}
        if queue.workers == 1:
            note = "（失败，待重试）" if error is not None else "（已处理）"
            _report_upload(changed_file.name + note, 1.0, finished=True)

    try:
        with queue:
            if queue.workers > 1:
                print(f"任务交付：最多同时上传 {queue.workers} 个文件。")
            for root_dir, changed_files, remote_prefix in routed_file_batches:
                root_dir, remote_prefix = Path(root_dir), Path(remote_prefix)
                prefix_key = str(remote_prefix)
                for changed_file in changed_files:
                    queue.drain()
                    queue.check()
                    changed_file = Path(changed_file)
                    if not changed_file.exists():
                        print(f"本地文件不存在，跳过：{changed_file}")
                        continue
                    if queue.workers == 1:
                        _report_upload(changed_file.name)
                    try:
                        local_relative_path = changed_file.relative_to(root_dir)
                    except ValueError:
                        local_relative_path = Path(changed_file.name)

                    remote_prefix_folder_id = slot_folder_id
                    remote_prefix_root_folder_id = ""
                    relative_path = local_relative_path
                    if prefix_key not in {"", "."}:
                        if prefix_key not in prefix_folders:
                            prefix_folders[prefix_key] = get_or_create_remote_folder_path_with_root(
                                service, slot_folder_id, remote_prefix)
                        remote_prefix_folder_id, remote_prefix_root_folder_id = prefix_folders[prefix_key]
                        relative_path = remote_prefix / relative_path

                    relative_parent = local_relative_path.parent
                    target_key = (remote_prefix_folder_id, relative_parent.parts)
                    if target_key not in target_folders:
                        target_folders[target_key] = get_or_create_remote_folder_path(
                            service, remote_prefix_folder_id, relative_parent)
                    parent = target_folders[target_key]
                    preferred = (preferred_file_ids or {}).get(changed_file.name, "")
                    fields = {"root_dir": str(root_dir), "relative_path": str(relative_path),
                              "remote_prefix": prefix_key, "remote_prefix_folder_id": remote_prefix_folder_id,
                              "remote_prefix_root_folder_id": remote_prefix_root_folder_id}
                    queue.submit((parent, changed_file.name.casefold()), changed_file.name,
                                 partial(send_file, changed_file=changed_file, parent=parent, preferred=preferred),
                                 partial(accept_file, changed_file=changed_file, target_key=target_key,
                                         prefix_key=prefix_key, fields=fields),
                                 exclusive=bool(preferred))
        queue.check()
    finally:
        records = [synced_files[key] for key in sorted(synced_files)]
        if observer is not None:
            observer["records"].extend(records)

    if total == 0:
        print("没有本次新增/更新的文件需要上传。")
    else:
        print(f"本次检查上传文件数：{total}")
    return records


def upload_local_dirs_to_drive_batch(
    service,
    local_dirs: Iterable[Path],
    parent_folder_id: str,
    batch_date: date,
    batch_slot: str,
    excluded_files=None,
) -> None:
    date_folder_id = get_or_create_remote_folder(service, parent_folder_id, folder_name(batch_date))
    slot_folder_id = get_or_create_remote_folder(service, date_folder_id, batch_slot)

    print(f"\nGoogle Drive 整目录上传批次：{folder_name(batch_date)}/{batch_slot}（{batch_date:%Y-%m-%d}）")
    for local_dir in local_dirs:
        local_dir = Path(local_dir)
        if not local_dir.exists():
            print(f"本地目录不存在，跳过：{local_dir}")
            continue

        print(f"\n开始上传本地目录：{local_dir}")
        sync_directory_contents(service, local_dir, slot_folder_id, excluded_files=excluded_files)
        print(f"上传完成：{local_dir}")

