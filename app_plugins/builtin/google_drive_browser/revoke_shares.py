"""Preview and revoke ACLs only inside the user's explicitly selected Drive folder."""
from collections import deque
import re

from google.auth.exceptions import TransportError
from googleapiclient.errors import HttpError
from httplib2 import HttpLib2Error

from model.BackgroundTasks import BackgroundTaskCanceled, BackgroundTaskResultError
from model.OfflineMode import require_online

from .ownership import FOLDER, ID, RESOURCE, _execute, _http_failure, _identity, _open_account, _pages, folder_id

PURPOSE = 'revoke_shares'
AUDIT_PURPOSE = 'inspect_shares'
MAX_ITEMS = 250_000
MAX_GRANTS = 100_000
MAX_PAGES = 50_000
PERMISSION_ID = re.compile(r'[A-Za-z0-9_-]{1,256}')
PERMISSION_FIELDS = 'id,type,role,view,pendingOwner,permissionDetails(inherited)'
AUDIT_PERMISSION_FIELDS = PERMISSION_FIELDS + ',emailAddress,displayName,domain,allowFileDiscovery'
ITEM_FIELDS = 'id,name,mimeType,parents,driveId,ownedByMe,owners(permissionId),trashed,capabilities(canListChildren)'
SCAN_FIELDS = ITEM_FIELDS + ',permissions(' + PERMISSION_FIELDS + ')'
NETWORK = (OSError, TransportError, HttpLib2Error)


def _owned(row, actor):
    return (row.get('ownedByMe') is True and not row.get('driveId')
            and any(owner.get('permissionId') == actor['permission'] for owner in (row.get('owners') or ())))


def _permissions(drive, file_id, budget=None, *, audit=False):
    fields = AUDIT_PERMISSION_FIELDS if audit else PERMISSION_FIELDS
    return list(_pages(lambda token: drive.permissions().list(
        fileId=file_id, pageToken=token, pageSize=100, supportsAllDrives=True,
        includePermissionsForView='published', fields='nextPageToken,permissions('+fields+')'),
        'permissions', budget=budget))


def _classify_acl(permissions, actor):
    changes, inherited, manual = {}, 0, 0
    excluded = set()
    for p in permissions:
        key = p.get('id', '')
        role, kind, view = p.get('role'), p.get('type'), p.get('view')
        if role == 'owner' or key == actor['permission']:
            excluded.add(key)
            continue
        if (view and view != 'metadata') or role == 'publishedReader':
            excluded.add(key)
            manual += 1
            continue
        details = p.get('permissionDetails') or ()
        if view == 'metadata' or (details and all(item.get('inherited') is True for item in details)):
            inherited += 1
            continue
        if (not isinstance(key, str) or not PERMISSION_ID.fullmatch(key)
                or role not in {'reader', 'commenter', 'writer'} or kind not in {'user', 'group', 'domain', 'anyone'}):
            manual += 1
            continue
        if key in changes:
            excluded.add(key)
            manual += 1
        changes[key] = [kind, role, p.get('pendingOwner') is True]
    for key in excluded:
        if key in changes:
            changes.pop(key)
            manual += 1
    return changes, inherited, manual


def _describe_access(acl, actor):
    roles = {'reader':'查看者', 'commenter':'评论者', 'writer':'编辑者', 'publishedReader':'网页发布读者'}
    kinds = {'user':'人员', 'group':'群组', 'domain':'组织', 'anyone':'公开'}
    for grant in acl:
        role, kind, view = grant.get('role'), grant.get('type'), grant.get('view')
        if role == 'owner' or grant.get('id') == actor['permission']:
            continue
        name = (grant.get('emailAddress') or grant.get('domain') or grant.get('displayName')
                or 'Google 未提供对象名称')
        if kind == 'anyone':
            discoverable = grant.get('allowFileDiscovery')
            name = ('所有人（可搜索）' if discoverable is True else '知道链接的任何人' if discoverable is False
                    else '任何人（可搜索状态未标明）')
        details = grant.get('permissionDetails') or ()
        origins = {item.get('inherited') for item in details}
        if view == 'published' or role == 'publishedReader':
            origin = '发布到网页'
        elif view == 'metadata':
            origin = '继承（仅元数据）'
        else:
            origin = {frozenset((True,)): '继承', frozenset((False,)): '单独共享',
                      frozenset((True, False)): '单独共享＋继承'}.get(frozenset(origins), '来源未标明')
        access = roles.get(role, role or '权限未标明')
        if grant.get('pendingOwner') is True:
            access += '（待接收所有权）'
        yield f"{kinds.get(kind, kind or '未知对象')}：{name}｜{access}｜{origin}"


def _item(drive, key, *, with_acl=False, audit=False):
    fields = ITEM_FIELDS
    if with_acl:
        fields = ITEM_FIELDS + ',permissions(' + AUDIT_PERMISSION_FIELDS + ')' if audit else SCAN_FIELDS
    args = {'fileId': key, 'fields': fields, 'supportsAllDrives': True}
    if with_acl:
        args['includePermissionsForView'] = 'published'
    return _execute(drive.files().get(**args))


def _root_matches(row, root_id, actor):
    return (row.get('id') == root_id and row.get('mimeType') == FOLDER
            and not row.get('trashed') and _owned(row, actor))


def _require_subfolder(drive, root_id):
    drive_root = _execute(drive.files().get(fileId='root', fields='id', supportsAllDrives=True)).get('id', '')
    if not isinstance(drive_root, str) or not ID.fullmatch(drive_root) or root_id == drive_root:
        raise ValueError('只支持一个具体文件夹，不能选择或无法排除整个「我的云端硬盘」。')


def scan(drive, actor, root_id, run, *, verifying=False, audit=False):
    root_id = folder_id(root_id)
    seen, rows, checked, grants = set(), [], 0, 0
    budget = [MAX_PAGES]
    run.check_canceled()
    _require_subfolder(drive, root_id)
    root = _item(drive, root_id, with_acl=True, audit=audit)
    if not _root_matches(root, root_id, actor):
        raise ValueError('请输入由所选账号拥有的普通文件夹；不会修改整个网盘或他人的文件夹。')
    if not root.get('capabilities', {}).get('canListChildren'):
        raise ValueError('无法读取所选文件夹的下级项目，未生成可执行清单。')
    todo = deque([(root, None)])
    scan_fields = ITEM_FIELDS + ',permissions(' + AUDIT_PERMISSION_FIELDS + ')' if audit else SCAN_FIELDS
    stage = '撤权后复扫' if verifying else '只读扫描'
    run.report(stage + ' · 检查指定文件夹及其下级项目…', 95 if verifying else None)
    while todo:
        run.check_canceled()
        item, parent = todo.popleft()
        key = item.get('id', '')
        if (not isinstance(key, str) or not ID.fullmatch(key) or key in seen or item.get('trashed')
                or (parent is not None and item.get('parents') != [parent])):
            raise ValueError('目录返回了重复、无效或不在指定范围的项目，请重新扫描。')
        seen.add(key)
        checked += 1
        is_folder = item.get('mimeType') == FOLDER
        owned = _owned(item, actor)
        changes, inherited, manual, detail, acl = {}, 0, 0, '', ()
        if owned:
            acl = item.get('permissions') or ()
            if not _has_owner_acl(acl, actor):
                try:
                    acl = _permissions(drive, key, budget, audit=audit)
                except HttpError as error:
                    code, stop, reason = _http_failure(error)
                    if stop or code not in {403, 404}:
                        raise
                    detail = '无法读取该项目的共享权限；' + reason
            if not detail and not _has_owner_acl(acl, actor):
                detail = 'Google 未返回完整的权限记录，需单独核对。'
            changes, inherited, manual = ({}, 0, 1) if detail else _classify_acl(acl, actor)
        elif not item.get('driveId') and item.get('ownedByMe') is not False:
            raise ValueError('无法核对部分项目的所有者，未生成可执行清单。')
        if is_folder:
            if item.get('driveId') or not item.get('capabilities', {}).get('canListChildren'):
                detail = '无法检查该子文件夹的后代；未改动这个文件夹。'
                changes, manual = {}, manual + 1
            else:
                try:
                    children = _pages(lambda token: drive.files().list(
                        q=f"'{key}' in parents and trashed = false", corpora='user', spaces='drive',
                        includeItemsFromAllDrives=False, supportsAllDrives=True,
                        includePermissionsForView='published', pageToken=token, pageSize=100,
                        fields='nextPageToken,incompleteSearch,files('+scan_fields+')'), 'files', budget=budget)
                    for child in children:
                        run.check_canceled()
                        if len(seen) + len(todo) >= MAX_ITEMS:
                            raise ValueError('目录项目超过本次安全上限，未完成扫描。')
                        todo.append((child, key))
                except HttpError as error:
                    code, stop, reason = _http_failure(error)
                    if key == root_id or stop or code not in {403, 404}:
                        raise
                    detail = '部分下级项目不可读取；' + reason
                    changes, manual = {}, manual + 1
        if changes or inherited or manual:
            rows.append({'id': key, 'name': item.get('name', ''), 'folder': is_folder, 'changes': changes,
                         'inherited': inherited, 'manual': manual, 'detail': detail})
            if audit and owned and _has_owner_acl(acl, actor):
                rows[-1]['access'] = list(_describe_access(acl, actor))
            grants += len(changes) + inherited + manual
            if grants > MAX_GRANTS:
                raise ValueError('共享权限条目超过本次安全上限，未执行任何撤权。')
        if checked % 100 == 0:
            run.report(f'{stage} · 已检查 {checked} 项，{len(rows)} 项有共享或待核对', 95 if verifying else None)
    return {'actor': actor, 'root': root_id, 'root_name': root.get('name', ''),
            'checked': checked, 'rows': rows, 'phase': 'audit' if audit else 'preview'}


def counts(plan):
    rows = plan['rows']
    return (sum(len(row['changes']) for row in rows), sum(row['inherited'] for row in rows),
            sum(row['manual'] for row in rows))


def _has_owner_acl(acl, actor):
    return any(p.get('role') == 'owner' and p.get('id') == actor['permission'] for p in acl)


def _within_folder(drive, item, root_id, actor, run):
    # Re-read ancestors for each item: a whole branch could have been moved
    # after the preview, leaving the leaf's immediate parent unchanged.
    visited = set()
    while item.get('id') != root_id:
        key = item.get('id')
        parents = item.get('parents') or ()
        if (key in visited or len(visited) >= 128 or item.get('trashed') or item.get('driveId')
                or len(parents) != 1 or not ID.fullmatch(parents[0])):
            return False
        visited.add(key)
        run.check_canceled()
        item = _item(drive, parents[0])
        if item.get('id') != parents[0] or item.get('mimeType') != FOLDER:
            return False
    return _root_matches(item, root_id, actor)


def _revoke(drive, actor, plan, run):
    root_id = folder_id(plan['root'])
    run.check_canceled()
    _require_subfolder(drive, root_id)
    if not _root_matches(_item(drive, root_id), root_id, actor):
        raise ValueError('所选文件夹或它的所有者已改变，未执行撤权。')
    removed, issues, stopped = 0, {}, ''
    # Folder revocation removes inherited grants; processing folders first avoids
    # redundant deletes of inherited entries when legacy ACL metadata is sparse.
    targets = sorted((row for row in plan['rows'] if row['changes']), key=lambda row: not row['folder'])
    for index, row in enumerate(targets, 1):
        key = row['id']
        writing = False
        try:
            run.check_canceled()
            run.report(f'批量撤销共享 · {index}/{len(targets)} 项',
                       (index-1)*90//max(1,len(targets)))
            current = _item(drive, key)
            if current.get('id') != key or not _owned(current, actor):
                issues[key] = '所有者已改变，未修改。'
                continue
            if not _within_folder(drive, current, root_id, actor, run):
                issues[key] = '已不在指定文件夹内，未修改。'
                continue
            acl = _permissions(drive, key)
            if not _has_owner_acl(acl, actor):
                issues[key] = '未获得完整权限记录，未修改。'
                continue
            live, _, _ = _classify_acl(acl, actor)
            for permission, expected in row['changes'].items():
                if live.get(permission) != expected:
                    continue  # Never touch a grant changed or created after preview.
                run.check_canceled()
                writing = True
                try:
                    _execute(drive.permissions().delete(fileId=key, permissionId=permission, supportsAllDrives=True))
                except HttpError as error:
                    code, stop, detail = _http_failure(error)
                    if stop or code == 408 or code >= 500:
                        raise
                    if code != 404:
                        issues[key] = '部分权限未撤销；' + detail
                else:
                    removed += 1
                writing = False
        except BackgroundTaskCanceled:
            stopped = '已停止；此前已撤销的权限不会自动恢复。'
            break
        except HttpError as error:
            code, stop, detail = _http_failure(error)
            issues[key] = ('撤权结果未核实；' if writing else '未能核对项目；') + detail
            if stop or code == 408 or code >= 500:
                stopped = 'Google 限流或网络响应未确认；已停止后续写入，请重新扫描。'
                break
        except NETWORK:
            issues[key] = '撤权结果未核实。' if writing else '未能核对项目。'
            stopped = '网络中断；未重发撤权请求，请重新扫描。'
            break
        except ValueError:
            issues[key] = '权限数据无法核对。'
            stopped = '未确认权限状态；已停止后续操作，请重新扫描。'
            break
    if not stopped:
        try:
            run.check_canceled()
            run.report('撤权请求已提交，重新扫描此文件夹核对剩余权限…', 95)
            result = scan(drive, actor, root_id, run, verifying=True)
        except BackgroundTaskCanceled:
            stopped = '已停止复扫；此前已撤销的权限不会自动恢复。'
        except (HttpError, ValueError, *NETWORK):
            stopped = '撤权后未完成复扫，不能确认已经清空；请重新扫描。'
    if stopped:
        result = plan
    notes = [{'id': row['id'], 'name': row['name'], 'detail': issues[row['id']]}
             for row in targets if row['id'] in issues]
    return {**result, 'phase': 'result', 'removed': removed, 'notes': notes, 'stopped': stopped}


def run_revoke_shares(payload, run):
    return _run_shares(payload, run, audit=False)


def run_share_audit(payload, run):
    return _run_shares(payload, run, audit=True)


def _run_shares(payload, run, *, audit):
    require_online('Google Drive 检查共享' if audit else 'Google Drive 批量撤销共享')
    root_id = folder_id(payload.get('root', ''))
    reference = payload['reference']
    allowed = {PURPOSE, AUDIT_PURPOSE} if audit else {PURPOSE}
    if reference['authorization_id'] not in {'google_drive_browser.'+purpose for purpose in allowed}:
        raise ValueError('请重新选择本功能使用的 Google 账号。')
    operation = payload['operation']
    if operation not in ({'audit'} if audit else {'scan', 'revoke'}):
        raise ValueError('这个入口不支持该操作。')
    try:
        with _open_account(reference, '检查账号' if audit else '撤权账号') as drive:
            actor, _ = _identity(drive)
            if actor['email'] != payload['expected_email']:
                raise ValueError('实际登录账号与所选账号不同，未执行。')
            if operation in {'scan', 'audit'}:
                return scan(drive, actor, root_id, run, audit=audit)
            plan = payload['plan']
            if (operation != 'revoke' or plan.get('phase') != 'preview' or plan.get('actor') != actor
                    or plan.get('root') != root_id):
                raise ValueError('撤权账号、文件夹或预览已变化，请重新扫描。')
            result = _revoke(drive, actor, plan, run)
            if result['stopped']:
                raise BackgroundTaskResultError(result['stopped'], result)
            return result
    except HttpError as error:
        _, _, detail = _http_failure(error)
        raise ValueError(f'Google Drive 请求失败（{detail}）；请检查授权、API 或配额。') from None
    except NETWORK:
        raise ValueError('无法连接 Google Drive，请检查网络后重新扫描。') from None
