"""Drive change journal and local Cloud Files projection. Cloud access is GET only."""
from collections import deque
from contextlib import contextmanager, ExitStack
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import stat
from urllib.parse import urlsplit

from model.GoogleAuthorizationRegistry import GoogleAuthorization

OWNER, PURPOSE = 'google_drive_browser', 'independent_sync'
AUTHORIZATION = GoogleAuthorization(PURPOSE, '网盘本地同步（只读）', 'drive', 'v3',
    ('https://www.googleapis.com/auth/drive.readonly',), 110, select_in_plugin=True)
FOLDER = 'application/vnd.google-apps.folder'
WORKSPACE = 'application/vnd.google-apps.'
ID = re.compile(r'[A-Za-z0-9_-]{10,200}')
FIELDS = 'id,name,mimeType,parents,size,version,modifiedTime,headRevisionId,md5Checksum,trashed,driveId,capabilities(canDownload)'
DEFAULT_SUFFIXES = '.mp4, .mov, .mkv, .webm'
MAX_ITEMS = 75000
CHUNK = 8 * 1024 * 1024
MARGIN = 256 * 1024 * 1024
INVALID = str.maketrans('<>:"/\\|?*', '＜＞：＂／＼｜？＊')


def parse_folder(value):
    value = value.strip()
    if ID.fullmatch(value):
        return value
    info = urlsplit(value)
    match = re.fullmatch(r'/(?:drive/(?:u/\d+/)?)?folders/([A-Za-z0-9_-]{10,200})/?', info.path)
    if info.scheme == 'https' and info.netloc.casefold() == 'drive.google.com' and match:
        return match[1]
    raise ValueError('请填写 Drive 文件夹链接或 ID。')


def suffixes(value):
    result = []
    for part in re.split(r'[,，;；\s]+', value.casefold().strip()):
        if not part:
            continue
        part = part.removeprefix('*').lstrip('.')
        if not re.fullmatch(r'[a-z0-9][a-z0-9._+-]{0,30}', part):
            raise ValueError('按后缀填写，例如 .mp4, .mov, .mkv；留空代表全部按需。')
        if '.'+part not in result:
            result.append('.'+part)
    if len(result) > 96:
        raise ValueError('后缀数量过多。')
    return tuple(result)


def matches(name, filters):
    return name.casefold().endswith(tuple(filters))


def windows_name(name):
    text = ''.join('＿' if ord(c) < 32 else c for c in name).translate(INVALID)
    text = text.rstrip(' .') or '未命名'
    if re.fullmatch(r'(?i)(?:con|prn|aux|nul|conin\$|conout\$|com[1-9¹²³]|lpt[1-9¹²³])',
                    text.split('.')[0].rstrip(' ')):
        text = '＿' + text
    return text if len(text.encode('utf-16-le')) <= 350 else (
        text[:78] + '·' + hashlib.sha256(text.encode()).hexdigest()[:10] + Path(text).suffix[:28])


def lstat(path):
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def plain_directory(path, *, cloud_root=False):
    info = lstat(path)
    if info is None or not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise ValueError('同步路径不是可核对的本地目录。')
    tag = getattr(info, 'st_reparse_tag', 0)
    # Connected CfAPI sync roots can expose REPARSE_POINT with tag zero
    # via Python lstat. Only the explicitly saved, inode-checked root may
    # use this exception; its provider identity is also checked by CfAPI.
    cloud_tag = tag == 0 or tag & 0xffff0fff == 0x9000001a
    if getattr(info, 'st_file_attributes', 0) & 0x400 and not (cloud_root and cloud_tag):
        raise ValueError(f'同步路径含链接或其他重解析点（Windows 0x{tag:08X}），未访问。')
    return info


def root_stamp(path, *, empty=False):
    if (not path.is_absolute() or not path.drive or path == Path(path.anchor) or str(path).startswith('\\\\')
            or '..' in path.parts or any(':' in part for part in path.parts[1:])):
        raise ValueError('请选择本地盘上的独立文件夹。')
    for item in reversed(path.parents):
        plain_directory(item)
    info = plain_directory(path, cloud_root=not empty)
    if empty and next(path.iterdir(), None) is not None:
        raise ValueError('首次设置请选择一个空目录，避免接管现有文件。')
    if not info.st_ino:
        raise ValueError('无法获得同步目录的稳定身份。')
    return [info.st_dev, info.st_ino]


def file_info(row, parent=None):
    key, mime, name = row.get('id'), row.get('mimeType'), row.get('name')
    if (not isinstance(key, str) or not ID.fullmatch(key) or not isinstance(mime, str)
            or not isinstance(name, str) or not name or len(name) > 2000):
        raise ValueError('Drive 返回的文件信息不完整。')
    if parent is None:
        parent = next(iter(row.get('parents') or ()), '')
    if parent and (not isinstance(parent, str) or not ID.fullmatch(parent)):
        raise ValueError('Drive 返回的父文件夹无效。')
    size = row.get('size')
    if size is not None and not 0 <= int(size) < 2**63:
        raise ValueError('Drive 返回的文件大小无效。')
    link = mime != FOLDER and (mime.startswith(WORKSPACE) or size is None
                              or (row.get('capabilities') or {}).get('canDownload') is False)
    version = [str(row.get(key) or '') for key in ('headRevisionId', 'md5Checksum', 'size')]
    # Content revision preferred; metadata-only edits do not force re-download.
    if not any(version[:2]):
        version.append(str(row.get('version') or row.get('modifiedTime') or ''))
    return dict(id=key, parent=parent, name=name, folder=mime==FOLDER, link=link,
                size=0 if size is None else int(size), mime=mime, modified=row.get('modifiedTime') or '',
                version=hashlib.sha256(json.dumps(version).encode()).hexdigest(),
                trashed=bool(row.get('trashed')), drive=row.get('driveId') or '')


def identity(row):
    return (row['id'] + ':' + row['version']).encode('ascii')


def file_time(value):
    try:
        return int((datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()+11644473600)*1e7)
    except (ValueError, OverflowError, OSError):
        return 0


class DriveRemote:
    def __init__(self, service):
        self.service = service

    @staticmethod
    def execute(request):
        return request.execute(num_retries=0)

    def get(self, key):
        return file_info(self.execute(self.service.files().get(fileId=key, fields=FIELDS, supportsAllDrives=True)))

    def pages(self, make, items):
        token, used = None, set()
        for _ in range(5000):
            response = self.execute(make(token))
            if response.get('incompleteSearch'):
                raise ValueError('Google 返回不完整的目录，未推进同步记录。')
            token = response.get('nextPageToken')
            yield response.get(items, []), response.get('newStartPageToken')
            if not token:
                return
            if token in used:
                raise ValueError('Drive 返回重复分页。')
            used.add(token)
        raise ValueError('Drive 分页太多，暂停；请选择更小目录。')

    def start(self, shared):
        api = self.service.changes()
        return self.execute(api.getStartPageToken(supportsAllDrives=True,
            **({'driveId': shared} if shared else {})))['startPageToken']

    def tree(self, start, shared, check):
        pending, out, scanned = deque([start]), {}, {start}
        while pending:
            check()
            parent = pending.popleft()
            scope = {'driveId': shared, 'corpora': 'drive'} if shared else {}
            def page(token):
                return self.service.files().list(q="'"+parent+"' in parents and trashed = false",
                    fields='nextPageToken,incompleteSearch,files('+FIELDS+')', pageSize=1000,
                    includeItemsFromAllDrives=True, supportsAllDrives=True, pageToken=token, **scope)
            for items, _ in self.pages(page, 'files'):
                check()
                for item in items:
                    row = file_info(item, parent)
                    if row['trashed'] or row['id'] in scanned:
                        continue
                    scanned.add(row['id'])
                    out[row['id']] = row
                    if len(out) > MAX_ITEMS:
                        raise ValueError('同步范围超过 75,000 项，请分目录。')
                    if row['folder']:
                        pending.append(row['id'])
        return out

    def changes(self, cursor, shared, check):
        api = self.service.changes()
        def page(next_token):
            check()
            return api.list(pageToken=next_token or cursor, pageSize=1000, includeRemoved=True,
                includeItemsFromAllDrives=True, supportsAllDrives=True, spaces='drive',
                fields='nextPageToken,newStartPageToken,changes(fileId,removed,file('+FIELDS+'))',
                **({'driveId': shared} if shared else {}))
        updates, current = {}, None
        for items, current in self.pages(page, 'changes'):
            for item in items:
                key = item.get('fileId')
                if isinstance(key,str) and ID.fullmatch(key):
                    # Only explicit removal is treated as removal. A missing file
                    # body by itself isn't proof that a file disappeared.
                    value = None if item.get('removed') else item.get('file')
                    if item.get('removed') or isinstance(value, dict):
                        updates[key] = file_info(value) if value is not None else None
            if len(updates) > MAX_ITEMS * 2:
                raise ValueError('积压变更过多，需要重新核对目录。')
        if not current:
            raise ValueError('未取得 Google 的下一轮变更位置。')
        return updates, current

    @contextmanager
    def ranges(self, row, check):
        from google.auth.transport.requests import AuthorizedSession
        credentials = self.service._http.credentials
        key = row['id']
        previous = self.get(key)
        if previous['trashed'] or previous['link'] or identity(previous) != identity(row):
            raise OSError('远端版本已变化或不可读取，等待下一次增量同步。')
        with AuthorizedSession(credentials, refresh_timeout=10) as session:
            url = 'https://www.googleapis.com/drive/v3/files/'+key
            etag, first = None, True
            def read(offset, length):
                nonlocal etag, first
                check()
                if offset < 0 or not 0 < length <= CHUNK or offset+length > row['size']:
                    raise ValueError('云文件读取范围非法。')
                end = offset+length-1
                headers = {'Range': f'bytes={offset}-{end}', 'Accept-Encoding': 'identity'}
                if etag:
                    headers['If-Match'] = etag
                with session.get(url, params={'alt':'media','supportsAllDrives':'true'}, headers=headers,
                                 allow_redirects=False, timeout=(7, 10), stream=True) as response:
                    full = (response.status_code == 200 and not offset and length == row['size']
                            and response.headers.get('Content-Length') == str(length))
                    partial = (response.status_code == 206 and response.headers.get('Content-Range','').casefold()
                               == f"bytes {offset}-{end}/{row['size']}")
                    if not (full or partial):
                        raise OSError(f'Drive 分段读取未获确认（HTTP {response.status_code}）。')
                    returned = response.headers.get('ETag')
                    if etag and returned and returned != etag:
                        raise OSError('下载期间远端版本变化，未继续写入。')
                    if returned and not returned.startswith('W/'):
                        etag = returned
                    data = response.raw.read(length+1)
                    if len(data) != length:
                        raise OSError('Drive 分段读取不完整。')
                # Some Drive responses omit a strong ETag. Confirm the
                # content revision before passing bytes to Windows.
                if (first or not returned or returned.startswith('W/')) and identity(self.get(key)) != identity(row):
                    raise OSError('下载期间远端版本变化，未继续写入。')
                first = False
                check()
                return data
            yield read


def apply_changes(rows, updates, root, remote, shared, check):
    if root in updates and (updates[root] is None or updates[root]['trashed'] or not updates[root]['folder']):
        raise ValueError('指定云目录已移除或失去权限；本地内容保留。')
    incoming = {**rows}
    known = set(rows)
    for key, row in updates.items():
        if key == root:
            continue
        if row is not None and not row['trashed']:
            incoming[key] = row
        else:
            incoming.pop(key, None)
    children = {}
    for row in incoming.values():
        children.setdefault(row['parent'], []).append(row)
    pending, result = deque([root]), {}
    while pending:
        parent = pending.popleft()
        for row in children.get(parent, ()):
            check()
            key = row['id']
            if key in result:
                continue
            result[key] = row
            if row['folder']:
                if key not in known:
                    # A folder can enter the monitored tree without a change
                    # event on each existing descendant.
                    subtree = remote.tree(key, shared, check)
                    for child_id, item in subtree.items():
                        # The folder listing may be newer than the change page
                        # we just read. Avoid a stale per-file event replacing it.
                        result[child_id] = item
                else:
                    pending.append(key)
            if len(result) > MAX_ITEMS:
                raise ValueError('同步范围超过上限，未推进变更位置。')
    return result


def unique_path(parent, label, key, occupied, allow=''):
    raw = windows_name(label)
    file = Path(raw)
    for serial in range(1000):
        stem = file.stem if file.suffix else raw
        name = raw if serial == 0 else f'{stem} · {key[-8:]}' + (f'-{serial}' if serial > 1 else '') + file.suffix
        path = parent / name
        lower = str(path).casefold()
        if lower not in occupied and (not lstat(path) or lower == allow):
            occupied.add(lower)
            return path
    raise ValueError('同名项目过多，未覆盖已有文件。')


@contextmanager
def protect_directory(root, parent, native, stamp):
    if not parent.is_relative_to(root) or any(part == '..' or ':' in part for part in parent.relative_to(root).parts):
        raise ValueError('本地同步路径超出已选目录。')
    with ExitStack() as holding:
        chain = [root]
        for part in parent.relative_to(root).parts:
            chain.append(chain[-1] / part)
        for current in chain:
            plain_directory(current, cloud_root=current == root)
            holding.enter_context(native.directory_lease(current))
            info = plain_directory(current, cloud_root=current == root)
            if current == root and [info.st_dev, info.st_ino] != stamp:
                raise ValueError('同步目录身份已变化，未写入。')
        yield


def project(rows, published, root_id, root, native, check, stamp):
    children = {}
    for row in rows.values():
        children.setdefault(row['parent'], []).append(row)
    parents, todo = {root_id: root}, deque([root_id])
    owned, occupied, problems = {}, set(), []
    while todo:
        view = todo.popleft()
        parent = parents[view]
        siblings = sorted(children.get(view, ()), key=lambda r:(r['name'].casefold(),r['id']))
        if not siblings:
            continue
        with protect_directory(root, parent, native, stamp):
            _project_children(siblings, view, parent, root, native, published, owned, occupied, problems,
                              parents, todo, check)
    return owned, problems


def _project_children(siblings, view, parent, root, native, published, owned, occupied, problems, parents, todo, check):
    for row in siblings:
        check()
        key = row['id']
        old = published.get(key) or {}
        label = row['name'] + ('.url' if row['link'] else '')
        relative = Path(old.get('path') or '.')
        if relative.drive or relative.root or any(part == '..' or ':' in part for part in relative.parts):
            raise ValueError('同步清单内的本地路径无效。')
        if (old.get('parent') == view and old.get('label') == label and relative.parts
                and (root / relative).parent == parent):
            path = root / relative
            occupied.add(str(path).casefold())
        else:
            path = unique_path(parent, label, key, occupied)
        record = {'path': str(path.relative_to(root)), 'parent': view, 'label': label,
                  'version': row['version']}
        try:
            if row['folder']:
                path.mkdir(exist_ok=True)
                plain_directory(path)
                parents[key] = path
                todo.append(key)
            elif row['link']:
                if lstat(path) is None:
                    with path.open('x', encoding='ascii', newline='\r\n') as stream:
                        stream.write('[InternetShortcut]\nURL=https://drive.google.com/open?id='+key+'\n')
            elif lstat(path) is None:
                native.create(path, identity(row), row['size'], file_time(row['modified']))
            elif old.get('version') != row['version']:
                actual, _disk, _insync, _pin = native.file_info(path)
                if actual != identity(row):
                    prior = (key+':'+old.get('version','')).encode('ascii')
                    native.update(path, prior, identity(row), row['size'], file_time(row['modified']))
        except (OSError, ValueError) as error:
            if len(problems) < 40:
                problems.append(f"{label[:65]}：{str(error)[:160]}")
            # Preserve last-known identity for retry after a file closes.
            if old:
                owned[key] = old
        else:
            owned[key] = record
