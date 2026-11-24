"""Cloud-to-cloud Drive folder copies, with scoped previews and resumable tags."""
from collections import Counter, deque
from hashlib import sha256
from uuid import uuid4
import re

from google.auth.exceptions import TransportError
from googleapiclient.errors import HttpError
from httplib2 import HttpLib2Error

from model.BackgroundTasks import BackgroundTaskCanceled, BackgroundTaskResultError
from model.OfflineMode import require_online

from .ownership import (FOLDER, SHORTCUT, ID, MAX_ITEMS, MAX_PAGES, RESOURCE, _execute,
                        _http_failure, _identity, _nonnegative, _open_account, _owner, _pages, folder_id)

PURPOSE = 'folder_clone'
FIELDS = ('id,name,mimeType,parents,driveId,trashed,owners(permissionId),size,version,appProperties,'
          'capabilities(canCopy,canListChildren,canAddChildren)')
RUN_TAG, SOURCE_TAG = 'lzxCloneRun', 'lzxCloneSource'
RUN_ID = re.compile(r'[a-f0-9]{32}')
NETWORK = (OSError, TransportError, HttpLib2Error)
STATUS = {'folder': '待创建文件夹', 'copy': '待复制', 'existing': '已复制（不覆盖）',
          'shortcut': '快捷方式（跳过）', 'restricted': 'Google 不允许复制',
          'unreadable': '无法浏览下级目录', 'copied': '本次已完成', 'changed': '源项目已变化',
          'blocked': '复制被拒绝', 'deferred': '目标父目录未创建', 'unknown': '结果待核对'}


def _hash(value):
    return sha256(value.encode()).hexdigest()


def _get(drive, file_id):
    return _execute(drive.files().get(fileId=file_id, fields=FIELDS, supportsAllDrives=True))


def _query(value):
    return value.replace('\\', '\\\\').replace("'", "\\'")


def _children(drive, parent, budget, *, name=None):
    query = f"'{parent}' in parents and trashed = false"
    if name is not None:
        query += f" and name = '{_query(name)}'"
    return _pages(lambda token: drive.files().list(
        q=query, fields='nextPageToken,incompleteSearch,files('+FIELDS+')', spaces='drive', corpora='user',
        pageSize=100, pageToken=token, supportsAllDrives=True, includeItemsFromAllDrives=False),
        'files', budget=budget)


def _folder(item, key):
    return (item.get('id') == key and not item.get('trashed') and not item.get('driveId')
            and item.get('mimeType') == FOLDER)


def _destination(drive, source, parent_id, actor, run):
    dest = _get(drive, parent_id)
    key = dest.get('id', '')
    if (not isinstance(key,str) or not ID.fullmatch(key) or (parent_id != 'root' and key != parent_id)
            or not _folder(dest, key) or not _owner(dest, actor)
            or not dest.get('capabilities', {}).get('canAddChildren')):
        raise ValueError('目标必须是接收账号拥有、可写入的个人网盘文件夹。')
    item, seen = dest, set()
    while True:
        run.check_canceled()
        current = item.get('id')
        if current == source:
            raise ValueError('目标不能是源文件夹本身或其下级目录，以免把副本复制进源目录。')
        parents = item.get('parents') or []
        if not parents:
            return dest
        if current in seen or len(seen) >= 128 or len(parents) != 1 or not ID.fullmatch(parents[0]):
            raise ValueError('无法确认目标路径，请换一个目标目录。')
        seen.add(current)
        item = _get(drive, parents[0])
        if not _folder(item, parents[0]):
            raise ValueError('无法确认目标路径，请换一个目标目录。')


def _check_child(item, parent):
    key = item.get('id', '')
    if not ID.fullmatch(key) or item.get('parents') != [parent] or item.get('trashed') or item.get('driveId'):
        raise ValueError('目录结构变化或 Google 返回了不属于该目录的项目，请重新扫描。')
    return key


def _walk(drive, root, run, budget, *, readable):
    queue, seen = deque([(root, None)]), set()
    while queue:
        run.check_canceled()
        item, parent = queue.popleft()
        key = item['id']
        if key in seen:
            raise ValueError('看到重复的目录项目，未继续复制。')
        seen.add(key)
        yield item, parent
        if item['mimeType'] == FOLDER and readable(item):
            for child in _children(drive, key, budget):
                run.check_canceled()
                if len(seen) + len(queue) >= MAX_ITEMS:
                    raise ValueError('项目超过 25,000 个，请按子文件夹分批克隆。')
                _check_child(child, key)
                queue.append((child, key))


def _copies(drive, parent, name, source, actor, run, budget):
    matches = list(_children(drive, parent, budget, name=name))
    if not matches:
        return {}, ''
    if len(matches) != 1:
        raise ValueError('目标下有多个同名项目，请换一个副本名称。')
    root = matches[0]
    key = _check_child(root, parent)
    props = root.get('appProperties') or {}
    tag = props.get(RUN_TAG, '')
    if (root.get('name') != name or not _folder(root, key) or not _owner(root, actor)
            or props.get(SOURCE_TAG) != _hash(source) or not RUN_ID.fullmatch(tag)):
        raise ValueError('目标已有同名项目，但不是本助手创建的这份副本。不会合并或覆盖，请改名。')
    found = {}
    for item, _ in _walk(drive, root, run, budget,
                         readable=lambda row: (row.get('appProperties') or {}).get(RUN_TAG) == tag):
        props = item.get('appProperties') or {}
        if props.get(RUN_TAG) != tag:
            continue  # Files manually added to the destination are left untouched.
        token = props.get(SOURCE_TAG)
        if not token or token in found or not _owner(item, actor):
            raise ValueError('这份副本的续做标记冲突，请先检查目标目录。')
        found[token] = item
    return found, tag


def preview(drive, actor, quota, source_id, target_id, name, run):
    run.check_canceled()
    try:
        source = _get(drive, source_id)
    except HttpError as error:
        code, stop, _ = _http_failure(error)
        if code in {403, 404} and not stop:
            raise ValueError('目标账号打不开源文件夹。跨账号时请先把源文件夹共享给目标账号，然后重扫。') from None
        raise
    if not _folder(source, source_id) or not source.get('capabilities', {}).get('canListChildren'):
        raise ValueError('源链接必须是目标账号可以浏览的普通文件夹。')
    dest = _destination(drive, source_id, target_id, actor, run)
    name = name.strip() or f"{source['name']}（副本）"
    if not name or len(name) > 255 or any(ord(ch) < 32 for ch in name):
        raise ValueError('副本名称无效或过长，请填写一个简短的名称。')
    budget = [MAX_PAGES]
    copies, tag = _copies(drive, dest['id'], name, source_id, actor, run, budget)
    rows, mapped, estimated, unknown = [], {}, 0, 0
    run.report('只读扫描源目录和目标副本…')
    for item, parent in _walk(drive, source, run, budget,
                              readable=lambda row: row.get('capabilities', {}).get('canListChildren') is True):
        key, kind = item['id'], item['mimeType']
        caps = item.get('capabilities', {})
        existing = copies.get(_hash(key))
        if existing:
            expected_parent = dest['id'] if parent is None else mapped.get(parent)
            if not expected_parent or existing.get('parents') != [expected_parent] or existing['mimeType'] != kind:
                raise ValueError('已有副本的位置或类型与源结构不符，未合并。请选择新名称或检查旧副本。')
            mapped[key] = existing['id']
            status = 'existing'
        elif kind == FOLDER:
            status = 'folder' if caps.get('canListChildren') else 'unreadable'
        elif kind == SHORTCUT:
            status = 'shortcut'
        elif caps.get('canCopy') is True:
            status = 'copy'
            size = _nonnegative(item.get('size'))
            estimated += size or 0
            unknown += size is None
        else:
            status = 'restricted'
        rows.append({'id':key, 'parent':parent, 'parents':item.get('parents') or [],
                     'name':item.get('name', ''), 'version':item.get('version'), 'mime':kind, 'status':status,
                     'copy_id': existing['id'] if existing else ''})
        if len(rows) % 100 == 0:
            run.report(f'只读扫描 · {len(rows)} 项')
    limit, used = _nonnegative(quota.get('limit')), _nonnegative(quota.get('usage'))
    free = None if limit is None or used is None else max(0, limit-used)
    return {'phase':'preview', 'actor':actor, 'source':source_id, 'parent':dest['id'], 'name':name, 'rows':rows,
            'run_id':tag, 'root_copy':mapped.get(source_id, ''), 'bytes':estimated, 'unknown_sizes':unknown, 'free':free}


def _write_copy(drive, row, parent, name, tag, actor):
    props = {RUN_TAG:tag, SOURCE_TAG:_hash(row['id'])}
    body = {'name':name, 'parents':[parent], 'appProperties':props}
    options = dict(body=body, fields=FIELDS, ignoreDefaultVisibility=True, supportsAllDrives=True)
    request = (drive.files().create(**{**options,'body':{**body,'mimeType':FOLDER}})
               if row['mime'] == FOLDER else drive.files().copy(fileId=row['id'], **options))
    item = _execute(request)
    result = item.get('id', '')
    if (not ID.fullmatch(result) or result == row['id'] or item.get('parents') != [parent]
            or item.get('driveId') or not _owner(item, actor) or item.get('mimeType') != row['mime']
            or any((item.get('appProperties') or {}).get(key) != value for key, value in props.items())):
        return ''
    return result


def _same_source(drive, row, index, run):
    current = row
    while current is not None:
        run.check_canceled()
        item = _get(drive, current['id'])
        if (item.get('id') != current['id'] or (item.get('parents') or []) != current['parents']
                or item.get('mimeType') != current['mime'] or item.get('trashed') or item.get('driveId')):
            return False
        if current is row and (item.get('name') != row['name'] or item.get('version') != row['version'] or (
                row['mime'] != FOLDER and item.get('capabilities', {}).get('canCopy') is not True)):
            return False
        current = index[current['parent']] if current['parent'] else None
    return True


def _check_copy_path(drive, plan, index, mapped, source_parent, tag, run):
    cursor = source_parent
    while cursor:
        run.check_canceled()
        key = mapped[cursor]
        target = _get(drive,key)
        next_source = index[cursor]['parent']
        expected = mapped[next_source] if next_source else plan['parent']
        props = target.get('appProperties') or {}
        if (not _folder(target,key) or not _owner(target,plan['actor']) or target.get('parents') != [expected]
                or props.get(RUN_TAG) != tag or props.get(SOURCE_TAG) != _hash(cursor)
                or not target.get('capabilities',{}).get('canAddChildren')):
            raise ValueError('目标目录已移走或失去权限，未继续复制，请重新预览。')
        cursor = next_source
    _destination(drive,plan['source'],plan['parent'],plan['actor'],run)


def clone(drive, plan, run):
    result = {**plan, 'phase':'result', 'rows':[dict(row) for row in plan['rows']], 'stopped':''}
    rows = result['rows']
    index = {row['id']:row for row in rows}
    mapped = {row['id']:row['copy_id'] for row in rows if row['copy_id']}
    tag = plan['run_id'] or uuid4().hex
    targets = [row for row in rows if row['status'] in {'folder','copy'}]
    for step, row in enumerate(targets, 1):
        parent = mapped.get(row['parent']) if row['parent'] else plan['parent']
        if not parent:
            row['status'] = 'deferred'
            continue
        writing = False
        try:
            run.check_canceled()
            run.report(f'云端复制 · {step}/{len(targets)} 项', (step-1)*100//max(1,len(targets)))
            if not _same_source(drive, row, index, run):
                row['status'] = 'changed'
                continue
            _check_copy_path(drive,plan,index,mapped,row['parent'],tag,run)
            run.check_canceled()
            writing = True
            copied = _write_copy(drive, row, parent, plan['name'] if not row['parent'] else row['name'], tag, plan['actor'])
            if not copied:
                row['status'] = 'unknown'
                result['stopped'] = 'Google 未确认新副本，请先检查目标目录，再扫描续做。'
                break
            row['status'], row['copy_id'] = 'copied', copied
            mapped[row['id']] = copied
            if not row['parent']:
                result['root_copy'] = copied
        except BackgroundTaskCanceled:
            result['stopped'] = '已停止，已复制的项目保留。可重新扫描并续做。'
            break
        except HttpError as error:
            code, stop, detail = _http_failure(error)
            uncertain = writing and (code == 408 or code >= 500)
            row['status'] = 'unknown' if uncertain else 'blocked'
            row['detail'] = detail
            if stop or uncertain or not row['parent']:
                result['stopped'] = 'Google 未能继续复制；请核对目标、配额和结果后重新扫描。'
                break
        except NETWORK:
            row['status'] = 'unknown' if writing else 'blocked'
            result['stopped'] = '网络中断，未自动重试；请先检查目标，再扫描续做。'
            break
        except ValueError as error:
            row['status'] = 'unknown' if writing else 'changed'
            result['stopped'] = str(error)
            break
    return result


def summary(plan):
    states = Counter(row['status'] for row in plan['rows'])
    return ' · '.join(f'{label} {states[key]}' for key,label in STATUS.items() if states[key]) or '没有项目'


def run_folder_clone(payload, run):
    require_online('Google Drive 文件夹克隆')
    ref = payload['reference']
    if ref.get('authorization_id') != 'google_drive_browser.'+PURPOSE:
        raise ValueError('请选择文件夹克隆使用的 Google 账号。')
    source, target = folder_id(payload['source']), folder_id(payload['target']) if payload.get('target') else 'root'
    try:
        with _open_account(ref,'目标账号') as drive:
            actor, quota = _identity(drive, quota=True)
            if actor['email'] != payload['email']:
                raise ValueError('实际登录账号和所选目标账号不同，未复制。')
            operation = payload['operation']
            if operation not in {'scan','clone'}:
                raise ValueError('未知克隆操作。')
            fresh = preview(drive,actor,quota,source,target,payload.get('name',''),run)
            if operation == 'scan':
                return fresh
            plan = payload['plan']
            if (any(fresh[key] != plan.get(key) for key in ('phase','actor','source','parent','name','run_id'))
                    or {row['id']:row for row in fresh['rows']} != {row['id']:row for row in plan.get('rows',[])}):
                raise ValueError('源目录、目标或已有副本状态已改变，请重新预览再续做。')
            if fresh['free'] is not None and fresh['bytes'] > fresh['free']:
                raise ValueError('预计新增空间超过目标账号可用额度，未执行复制。')
            result = clone(drive,fresh,run)
            if result['stopped']:
                raise BackgroundTaskResultError(result['stopped'],result)
            return result
    except HttpError as error:
        _, _, detail = _http_failure(error)
        raise ValueError(f'Google Drive 请求失败（{detail}）。请检查访问权限、目标空间或网络。') from None
    except NETWORK:
        raise ValueError('无法连接 Google Drive，请稍后重新预览。') from None
