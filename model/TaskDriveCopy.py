"""Metadata-only, non-overwriting Drive copies for task delivery."""

from collections import deque
from dataclasses import dataclass
from hashlib import sha256
import re
from urllib.parse import parse_qs, urlsplit

from model.GoogleDriveHelper import GOOGLE_FOLDER_MIME, GOOGLE_SHORTCUT_MIME, escape_query_text


_ID = re.compile(r"[A-Za-z0-9_-]{1,256}")
_FIELDS = ("id,name,mimeType,parents,trashed,driveId,resourceKey,version,"
           "capabilities(canCopy,canListChildren,canAddChildren)")
_TAG = "lzxQuickDriveCopy"
_MAX_ITEMS, _MAX_PAGES, _MAX_DEPTH = 5000, 250, 90


@dataclass(frozen=True)
class DriveSource:
    file_id: str
    resource_key: str = ""


@dataclass(frozen=True)
class CopyItem:
    source: DriveSource
    relative: tuple[str, ...]
    folder: bool
    version: str = ""

    @property
    def label(self):
        return " / ".join(" ".join(part.splitlines()) for part in self.relative)


class CopyUnconfirmed(RuntimeError):
    """The server may have written a copy. Never blindly retry this write."""


def parse_drive_source(value):
    message = "只支持 Google Drive 的文件或文件夹共享链接。"
    try:
        url = urlsplit(str(value).strip())
        query = parse_qs(url.query, max_num_fields=40)
    except ValueError:
        raise ValueError(message) from None
    if url.scheme != "https":
        raise ValueError(message)
    host = url.netloc.lower()
    match = None
    if host == "drive.google.com":
        match = re.fullmatch(
            r"/(?:(?:drive/(?:u/\d+/)?)?folders|file/(?:u/\d+/)?d)/([A-Za-z0-9_-]+)(?:/[^/]*)?/?",
            url.path,
        )
    elif host == "docs.google.com":
        match = re.fullmatch(
            r"/(?:document|spreadsheets|presentation|drawings)/(?:u/\d+/)?d/([A-Za-z0-9_-]+)(?:/[^/]*)?/?",
            url.path,
        )
    if match:
        file_id = match.group(1)
    elif ((host == "drive.google.com" and url.path in {"/open", "/uc"})
          or (host == "drive.usercontent.google.com" and url.path == "/download")):
        file_id = query.get("id", [""])[0]
    else:
        raise ValueError(message)
    keys = [key for field, values in query.items() if field.casefold() == "resourcekey" for key in values]
    key = keys[0] if len(keys) == 1 else ""
    if not _ID.fullmatch(file_id) or len(keys) > 1 or (key and not _ID.fullmatch(key)):
        raise ValueError("网盘链接中的文件 ID 或资源密钥无效。请复制原始分享链接。")
    return DriveSource(file_id, key)


def split_upload_sources(sources):
    local, cloud = [], {}
    for value in sources or ():
        if "://" not in str(value):
            local.append(value)
            continue
        source = parse_drive_source(value)
        if source.file_id not in cloud or source.resource_key:
            cloud[source.file_id] = source
    return local, list(cloud.values())


def drive_errors():
    # Keep API imports out of the local-file picker and application startup.
    from google.auth.exceptions import TransportError
    from googleapiclient.errors import HttpError
    from httplib2 import HttpLib2Error
    return HttpError, TransportError, HttpLib2Error, OSError


def _http_status(error):
    return getattr(getattr(error, "resp", None), "status", 0)


def drive_error_message(error):
    code = _http_status(error)
    if code:
        if code == 404:
            return "当前上传账号看不到此网盘项目。请核对链接，或把源共享给该账号。"
        if code == 403:
            return "Google 拒绝访问或复制。请检查源复制权限、目标写入权限和网盘配额。"
        if code == 401:
            return "任务交付的 Google 授权已失效，请重新登录。"
        if code == 429:
            return "Google Drive 限流，请稍后再试。"
        return f"Google Drive 请求失败（HTTP {code}）。"
    return "连接 Google Drive 超时或中断。"


def _execute(request, source=None):
    if source and source.resource_key:
        if not _ID.fullmatch(source.resource_key):
            raise ValueError("Google 返回的资源密钥无效。")
        request.headers["X-Goog-Drive-Resource-Keys"] = f"{source.file_id}/{source.resource_key}"
    return request.execute()


def _get(service, source):
    return _execute(service.files().get(fileId=source.file_id, fields=_FIELDS, supportsAllDrives=True), source)


def _children(service, folder, row, check, budget):
    pages, children, token = set(), [], None
    drive = row.get("driveId")
    space = {"corpora": "drive", "driveId": drive} if drive else {"corpora": "user"}
    while True:
        check()
        budget[0] += 1
        if budget[0] > _MAX_PAGES:
            raise ValueError("源目录太大，无法在简易上传里完整扫描；请按子文件夹分批复制。")
        response = _execute(service.files().list(
            q=f"'{folder.file_id}' in parents and trashed = false",
            fields=f"nextPageToken,incompleteSearch,files({_FIELDS})", spaces="drive", pageSize=100,
            pageToken=token, supportsAllDrives=True, includeItemsFromAllDrives=True, **space), folder)
        if response.get("incompleteSearch"):
            raise ValueError("Google 未返回完整目录，请稍后重试或按子文件夹分批复制。")
        children.extend(response.get("files", []))
        if len(children) > _MAX_ITEMS:
            raise ValueError("源目录超过简易上传的数量上限，请按子文件夹分批复制。")
        token = response.get("nextPageToken")
        if not token:
            return children
        if token in pages:
            raise ValueError("Google 返回了重复的分页标记，未继续扫描。")
        pages.add(token)


def plan_drive_copies(service, sources, check):
    """Read file and folder metadata first. Never fetch the file contents."""
    result, failures = [], []
    pages, visited = [0], 0
    for index, requested in enumerate(sources, 1):
        check()
        try:
            root = _get(service, requested)
        except drive_errors() as error:
            failures.append(f"网盘来源 {index}：{drive_error_message(error)}")
            continue
        if root.get("id") != requested.file_id or root.get("trashed"):
            failures.append(f"网盘来源 {index}：文件不存在或已移入回收站。")
            continue
        queue = deque([(root, (), None)])
        seen = set()
        while queue:
            check()
            row, relative, parent = queue.popleft()
            visited += 1
            if visited > _MAX_ITEMS or len(relative) >= _MAX_DEPTH:
                raise ValueError("网盘文件过多或目录过深，请按子文件夹分批复制。")
            file_id, name = row.get("id"), row.get("name")
            if (not isinstance(file_id, str) or not _ID.fullmatch(file_id) or file_id in seen
                    or not isinstance(name, str) or not name or not row.get("mimeType")
                    or row.get("trashed") or (parent and parent not in row.get("parents", []))):
                raise ValueError("来源目录内容已变化或不完整，未继续复制，请重新提交。")
            seen.add(file_id)
            key = row.get("resourceKey") or (requested.resource_key if not parent else "")
            if not isinstance(key, str) or (key and not _ID.fullmatch(key)):
                raise ValueError("Google 返回的资源密钥无效。")
            mime = row["mimeType"]
            item = CopyItem(DriveSource(file_id, key), (*relative, name),
                            mime == GOOGLE_FOLDER_MIME, str(row.get("version") or ""))
            permissions = row.get("capabilities") or {}
            if mime == GOOGLE_SHORTCUT_MIME:
                failures.append(f"{item.label}：快捷方式未复制；请粘贴原件链接。")
            elif item.folder:
                if permissions.get("canListChildren") is False:
                    failures.append(f"{item.label}：当前上传账号不能列出源目录。")
                    continue
                try:
                    children = _children(service, item.source, row, check, pages)
                except drive_errors() as error:
                    failures.append(f"{item.label}：{drive_error_message(error)}")
                    continue
                if visited + len(queue) + len(children) > _MAX_ITEMS:
                    raise ValueError("网盘文件过多，请按子文件夹分批复制。")
                result.append(item)
                queue.extend((child, item.relative, file_id) for child in children)
            elif permissions.get("canCopy") is False:
                failures.append(f"{item.label}：Google 不允许当前上传账号复制。")
            else:
                result.append(item)
    return result, failures


def check_destination(service, parent_id, source_folders, check):
    if not _ID.fullmatch(parent_id):
        raise ValueError("简易上传的目标网盘文件夹 ID 无效。")
    seen = set()
    while parent_id:
        check()
        if parent_id in seen or len(seen) >= 100:
            raise ValueError("无法确认网盘目标目录的层级。")
        seen.add(parent_id)
        try:
            folder = _get(service, DriveSource(parent_id))
        except drive_errors() as error:
            raise ValueError("无法访问简易上传的目标目录：" + drive_error_message(error)) from None
        forbid_source_folder(folder.get("id"), source_folders)
        if folder.get("mimeType") != GOOGLE_FOLDER_MIME or folder.get("trashed"):
            raise ValueError("简易上传的目标不是可用的网盘文件夹。")
        if len(seen) == 1 and (folder.get("capabilities") or {}).get("canAddChildren") is False:
            raise ValueError("当前任务交付账号没有目标目录的写入权限。")
        parents = folder.get("parents") or []
        # With files only, no ancestor query is needed to check containment.
        if not parents or not source_folders:
            return
        if len(parents) != 1 or not _ID.fullmatch(parents[0]):
            raise ValueError("无法确认网盘目标目录的层级。")
        parent_id = parents[0]


def forbid_source_folder(folder_id, source_folders):
    if folder_id in source_folders:
        raise ValueError("不能把副本复制进源文件夹本身或其子目录。请更换归档位置。")


def copy_drive_item(service, item, parent_id, source_folders):
    """Create an independent copy in the verified parent. Return id and outcome."""
    forbid_source_folder(parent_id, source_folders)
    if not _ID.fullmatch(parent_id):
        raise ValueError("网盘目标目录 ID 无效。")
    name = item.relative[-1]
    q = f"'{parent_id}' in parents and name = '{escape_query_text(name)}' and trashed = false"
    matches = _execute(service.files().list(
        q=q, fields="nextPageToken,incompleteSearch,files(id,mimeType,appProperties)",
        pageSize=20, spaces="drive", supportsAllDrives=True, includeItemsFromAllDrives=True))
    rows = matches.get("files", [])
    if matches.get("incompleteSearch"):
        raise ValueError("无法确认目标是否有同名文件，未复制。")
    if item.folder and len(rows) == 1 and not matches.get("nextPageToken") and rows[0].get("mimeType") == GOOGLE_FOLDER_MIME:
        folder_id = rows[0]["id"]
        forbid_source_folder(folder_id, source_folders)
        return folder_id, "folder"

    marker = sha256(f"{item.source.file_id}:{item.version}".encode()).hexdigest()
    if not item.folder and any(row.get("id") == item.source.file_id
                               or (row.get("appProperties") or {}).get(_TAG) == marker for row in rows):
        return "", "skipped"
    if rows or matches.get("nextPageToken"):
        raise ValueError("目标已有同名项目，未覆盖。请换一个归档文件夹名。")

    body = {"name": name, "parents": [parent_id]}
    options = {"body": body, "fields": "id,name,parents", "supportsAllDrives": True}
    if item.folder:
        body["mimeType"] = GOOGLE_FOLDER_MIME
        request = service.files().create(**options)
    else:
        body["appProperties"] = {_TAG: marker}
        request = service.files().copy(fileId=item.source.file_id, **options)
    try:
        created = _execute(request, item.source if not item.folder else None)
    except drive_errors() as error:
        code = _http_status(error)
        if not code or code == 408 or code >= 500:
            raise CopyUnconfirmed("Google 未确认写入结果；请核对目标目录后再提交。未自动重试。") from None
        raise
    new_id = created.get("id")
    if (not isinstance(new_id, str) or not _ID.fullmatch(new_id) or new_id == item.source.file_id
            or created.get("parents") != [parent_id] or created.get("name") != name):
        raise CopyUnconfirmed("Google 未确认副本名称或目标位置；请核对后再提交。")
    return new_id, "folder" if item.folder else "copied"
