"""In-place Drive transfer and recipient-only acceptance in a reviewed folder tree."""
from collections import Counter, deque
import re
from urllib.parse import urlsplit

from google.auth.exceptions import TransportError
from googleapiclient.errors import HttpError
from httplib2 import HttpLib2Error

from app_plugins.api import load_google_service
from model.GoogleAccounts import GoogleAccountRefreshError
from model.OfflineMode import require_online
from model.BackgroundTasks import BackgroundTaskCanceled, BackgroundTaskResultError

FOLDER = 'application/vnd.google-apps.folder'
SHORTCUT = 'application/vnd.google-apps.shortcut'
PURPOSE = 'ownership'
RESOURCE = 'google-drive:ownership-transfer'
MAX_ITEMS, MAX_PAGES = 25000, 50000
ID = re.compile(r'[A-Za-z0-9_-]{10,200}')
FIELDS = 'id,name,mimeType,parents,trashed,driveId,quotaBytesUsed,owners(permissionId),capabilities(canAcceptOwnership,canShare,canListChildren)'
PERMISSION = 'id,type,role,pendingOwner,expirationTime,deleted'
ITEM_STATUS = {
    'ready': '可发起', 'pending': '等新账号接收', 'transferred': '已核实为新账号所有',
    'foreign': '他人文件（已跳过）', 'foreign_folder': '他人文件夹（已检查下层）',
    'foreign_unreadable': '他人文件夹（下层不可读）', 'shortcut': '快捷方式（不跟随）',
    'shared': '共享云端硬盘（跳过）', 'restricted': '旧账号无分享权限',
    'changed': '目录或权限已变化，重新扫描', 'blocked': 'Google 拒绝操作',
    'unknown': '写入结果未确认，先重新扫描', 'moved': '已转移，位置需核对',
    'deferred': '子项尚未完成，暂留文件夹所有权',
    'not_invited': '未收到所有权邀请',
    'receive_unreadable': '部分下层不可读取，需复扫',
}


def folder_id(value):
    value = value.strip()
    if ID.fullmatch(value):
        return value
    parts = urlsplit(value)
    if parts.scheme == 'https' and parts.netloc.lower() == 'drive.google.com':
        match = re.fullmatch(r'/(?:drive/(?:u/\d+/)?)?folders/([A-Za-z0-9_-]{10,200})/?', parts.path)
        if match:
            return match[1]
    raise ValueError('请粘贴 Google Drive 文件夹链接，或填写文件夹 ID。')


def _execute(request):
    # No SDK retry of write requests on transient HTTP errors.
    return request.execute(num_retries=0)


def _pages(make_request, key, *, budget=None):
    token, seen = None, set()
    while True:
        if budget is not None:
            budget[0] -= 1
            if budget[0] < 0:
                raise ValueError('目录分页过多，未完成扫描；请分子文件夹处理。')
        page = _execute(make_request(token))
        if page.get('incompleteSearch'):
            raise ValueError('Google 返回了不完整的目录结果；未生成转移计划。')
        yield from page.get(key, [])
        token = page.get('nextPageToken')
        if not token:
            return
        if token in seen:
            raise ValueError('Google 重复返回同一分页，未生成不完整的转移计划。')
        seen.add(token)


def _identity(drive, quota=False):
    fields = 'user(emailAddress,permissionId)' + (',storageQuota(limit,usage)' if quota else '')
    response = _execute(drive.about().get(fields=fields))
    user = response.get('user') or {}
    email = user.get('emailAddress', '').strip().casefold()
    key = user.get('permissionId')
    if not email or not key:
        raise ValueError('Google 没有返回可核验的账号身份，未执行转移。')
    if not re.fullmatch(r'[^\s@]+@(?:gmail|googlemail)\.com', email):
        raise ValueError('本工具支持两个个人 Gmail 账号；其他 Google 账号或 Workspace 管理员迁移不在此流程内。')
    return {'email': email, 'permission': key}, response.get('storageQuota') or {}


def _get(drive, file_id):
    return _execute(drive.files().get(fileId=file_id, fields=FIELDS, supportsAllDrives=True))


def _permission(drive, file_id, target_id):
    try:
        return _execute(drive.permissions().get(fileId=file_id, permissionId=target_id,
                                                 fields=PERMISSION, supportsAllDrives=True))
    except HttpError as error:
        if error.resp.status == 404:
            return None
        raise


def _owner(item, user):
    return any(row.get('permissionId') == user['permission'] for row in (item.get('owners') or []))


def _nonnegative(value):
    try:
        return max(0, int(value))
    except (ValueError, TypeError):
        return None


def _classify(drive, item, source, target):
    if item.get('driveId'):
        return 'shared'
    if item['mimeType'] == SHORTCUT:
        return 'shortcut'
    if _owner(item, target):
        return 'transferred'
    if source is None:
        return 'pending' if item.get('capabilities', {}).get('canAcceptOwnership') is True else 'not_invited'
    if not _owner(item, source):
        return 'foreign'
    permission = _permission(drive, item['id'], target['permission'])
    if permission and permission.get('pendingOwner') is True and permission.get('role') == 'writer':
        return 'pending'
    return 'ready' if item.get('capabilities', {}).get('canShare') else 'restricted'


def scan(drive, root_id, source, target, quota, run):
    receiver_only = source is None
    try:
        root = _get(drive, root_id)
    except HttpError as error:
        status, stop, _detail = _http_failure(error)
        if receiver_only and status in {403, 404} and not stop:
            raise ValueError('新账号还打不开这个文件夹。可先在 Google Drive 搜索 pendingowner:me 查看该账号收到的邀请；程序不会改查其他目录。') from None
        raise
    if root.get('id') != root_id or root.get('mimeType') != FOLDER or root.get('trashed') or root.get('driveId'):
        raise ValueError('请选择未删除的“我的云端硬盘”普通文件夹；不支持共享云端硬盘或快捷方式。')
    if not receiver_only and not (_owner(root, source) or _owner(root, target)):
        raise ValueError('最外层文件夹必须属于旧账号或新账号；未扫描第三方根目录。')
    queue, seen, budget = deque([(root, None)]), set(), [MAX_PAGES]
    rows, estimated_bytes = [], 0
    while queue:
        run.check_canceled()
        item, parent = queue.popleft()
        key = item['id']
        if key in seen or not ID.fullmatch(key) or item.get('trashed'):
            raise ValueError('目录返回了重复、无效或已删除的项目；请重新扫描。')
        seen.add(key)
        parents = sorted(item.get('parents') or [])
        if parent and parents != [parent]:
            raise ValueError('扫描期间目录层级发生变化；未生成转移计划。')
        if len(seen) > MAX_ITEMS:
            raise ValueError('一次最多预览 25000 项；请按子文件夹拆分处理。')
        status = _classify(drive, item, source, target)
        can_list = item.get('capabilities', {}).get('canListChildren')
        detail = ''
        if status == 'foreign':
            if item['mimeType'] == FOLDER:
                status = 'foreign_folder' if can_list else 'foreign_unreadable'
                detail = ('不转移这个文件夹本身；可访问的下层项目仍逐项核对所有者。' if can_list else
                          '旧账号不能列出下层文件。已保留这个文件夹及其上层目录，不影响其他已核对分支。')
            else:
                detail = '发起账号无权转移该原文件。保留原文件和链接，不复制、不删除。'
        partial = receiver_only and item['mimeType'] == FOLDER and status != 'shared' and not can_list
        if partial:
            if status != 'pending':
                status = 'receive_unreadable'
            detail = '新账号目前不能列出下级项目；接收可处理的邀请后，请重新扫描核对。'
        if status in {'ready', 'pending'}:
            estimated_bytes += _nonnegative(item.get('quotaBytesUsed')) or 0
        row = {'id': key, 'name': item.get('name', ''), 'kind': item['mimeType'],
               'parents': parents, 'parent': parent, 'status': status}
        if receiver_only and status == 'pending':
            row['owners'] = _owner_ids(item)
        rows.append(row)
        if detail:
            rows[-1]['detail'] = detail
        if len(rows) == 1 or len(rows) % 20 == 0:
            run.report(f'只读扫描 · 已检查 {len(rows)} 项')
        if item['mimeType'] == FOLDER and status not in {'shared', 'foreign_unreadable'} and not partial:
            if not can_list:
                raise ValueError('有文件夹不能列出内容，未生成不完整的转移计划；请核对旧账号访问权或拆分范围。')
            children = _pages(lambda token: drive.files().list(
                q=f"'{key}' in parents and trashed = false", fields='nextPageToken,incompleteSearch,files('+FIELDS+')',
                spaces='drive', corpora='user', pageSize=100, pageToken=token, supportsAllDrives=True,
                includeItemsFromAllDrives=True), 'files', budget=budget)
            try:
                for child in children:
                    run.check_canceled()
                    if len(seen)+len(queue) >= MAX_ITEMS:
                        raise ValueError('一次最多预览 25000 项；请按子文件夹拆分处理。')
                    queue.append((child, key))
            except HttpError as error:
                code, stop, _detail = _http_failure(error)
                if not receiver_only or stop or code not in {403, 404}:
                    raise
                if status != 'pending':
                    row['status'] = 'receive_unreadable'
                row['detail'] = '新账号无法完整列出下级项目；接收可处理的邀请后，请重新扫描核对。'
    # A pending folder can itself be accepted even if not all of its children
    # are visible. An uninvited child is not implicitly transferred with it.
    limit, used = _nonnegative(quota.get('limit')), _nonnegative(quota.get('usage'))
    return {'root': root_id, 'source': source, 'target': target, 'rows': rows,
            'estimated_bytes': estimated_bytes,
            'free_bytes': None if limit is None or used is None else max(0, limit-used)}


def _unchanged(item, row):
    return (item.get('id') == row['id'] and not item.get('trashed') and not item.get('driveId')
            and item.get('mimeType') == row['kind'] and sorted(item.get('parents') or []) == row['parents'])


def _owner_ids(item):
    return sorted(owner['permissionId'] for owner in (item.get('owners') or []) if owner.get('permissionId'))


def _invite(drive, row, target, run):
    key, target_id = row['id'], target['permission']
    permission = _permission(drive, key, target_id)
    if permission:
        if (permission.get('id') != target_id or permission.get('type') != 'user'
                or permission.get('deleted') or permission.get('expirationTime')
                or permission.get('role') not in {'reader', 'commenter', 'writer'}):
            return 'blocked'
        if permission.get('role') == 'writer' and permission.get('pendingOwner') is True:
            return 'pending'
        run.check_canceled()
        saved = _execute(drive.permissions().update(fileId=key, permissionId=target_id, supportsAllDrives=True,
                                           body={'role': 'writer', 'pendingOwner': True}, fields=PERMISSION))
    else:
        run.check_canceled()
        saved = _execute(drive.permissions().create(fileId=key, supportsAllDrives=True, sendNotificationEmail=True,
                                           body={'type': 'user', 'role': 'writer', 'pendingOwner': True,
                                                 'emailAddress': target['email']}, fields=PERMISSION))
    return ('pending' if saved.get('id') == target_id and saved.get('role') == 'writer'
            and saved.get('pendingOwner') is True else 'unknown')


def _verify(recipient, row, target):
    item = _get(recipient, row['id'])
    if not _owner(item, target):
        return 'unknown'
    return 'transferred' if _unchanged(item, row) else 'moved'


def _http_failure(error):
    status = error.resp.status
    reasons = set()
    if status == 403:
        import json
        try:
            reasons = {item.get('reason') for item in json.loads(error.content).get('error', {}).get('errors', [])}
        except (ValueError, TypeError, AttributeError):
            pass
    stop = status in {401, 429} or bool(reasons & {
        'storageQuotaExceeded', 'rateLimitExceeded', 'userRateLimitExceeded', 'sharingRateLimitExceeded',
        'dailyLimitExceeded', 'accessNotConfigured', 'insufficientPermissions'})
    detail = (f'HTTP {status} · 存储空间不足' if 'storageQuotaExceeded' in reasons else
              f'HTTP {status} · Google 按账号限制请求频率' if status == 429 or reasons & {
                  'rateLimitExceeded', 'userRateLimitExceeded', 'sharingRateLimitExceeded', 'dailyLimitExceeded'} else
              f'HTTP {status}')
    return status, stop, detail


def apply(drive, recipient, plan, source, target, operation, run):
    expected = 'ready' if operation == 'invite' else 'pending'
    index = {row['id']: row for row in plan['rows']}
    rows = [row for row in reversed(plan['rows']) if row['status'] == expected]
    children = {}
    for row in plan['rows']:
        children.setdefault(row['parent'], []).append(row)
    checked_folders = set()
    unverified_ancestors = set()
    for row in plan['rows']:
        if row['status'] != 'foreign_unreadable':
            continue
        parent = row['parent']
        while parent in index and parent not in unverified_ancestors:
            unverified_ancestors.add(parent)
            parent = index[parent]['parent']
    stopped = ''
    active = drive if operation == 'invite' else recipient

    def has_unfinished_descendants(key):
        stack = children.get(key, [])[:]
        while stack:
            child = stack.pop()
            if child['status'] not in {'transferred','foreign','foreign_folder','shortcut','shared',
                                       'not_invited','receive_unreadable'}:
                return True
            stack.extend(children.get(child['id'], ()))
        return False

    def check_ancestors(row):
        # Acceptance rechecks the path using the recipient, never the sender;
        # a whole branch might have moved since an earlier item was accepted.
        branch = set()
        child, parent = row, row['parent']
        while parent and (operation == 'accept' or parent not in checked_folders):
            if parent in branch or parent not in index or index[parent]['kind'] != FOLDER:
                return False
            ancestor = index[parent]
            if child['parents'] != [parent] or not _unchanged(_get(active, parent), ancestor):
                return False
            branch.add(parent)
            child, parent = ancestor, ancestor['parent']
        if operation == 'accept' and child['id'] != plan['root']:
            return False
        checked_folders.update(branch)
        return True

    for i, row in enumerate(rows, 1):
        if run.is_canceled():
            stopped = '已停止；已完成的云端操作不会撤销。'
            break
        stage = 'read'
        try:
            run.report(f'{"发起转移" if operation == "invite" else "接受并核对"} · {i}/{len(rows)}',
                       (i-1)*100//max(1,len(rows)))
            if row['id'] in unverified_ancestors:
                row['status'] = 'deferred'
                row['detail'] = '下层有他人的文件夹不可读取，暂不更改这个上层文件夹的所有权。'
                continue
            if operation == 'accept' and row['kind'] == FOLDER and has_unfinished_descendants(row['id']):
                # Keep access to the scope used for recovery after a partial run.
                row['status'] = 'deferred'
                continue
            if row['kind'] == SHORTCUT or not check_ancestors(row):
                row['status'] = 'changed'
                continue
            current = _get(active, row['id'])
            if _owner(current, target):
                row['status'] = _verify(recipient, row, target)
                continue
            if (not _unchanged(current, row) or (source is not None and not _owner(current, source))
                    or ('owners' in row and row['owners'] != _owner_ids(current))):
                row['status'] = 'changed'
                continue
            if operation == 'invite':
                if not current.get('capabilities', {}).get('canShare'):
                    row['status'] = 'restricted'
                    continue
                stage = 'invite'
                row['status'] = _invite(drive, row, target, run)
            else:
                if current.get('capabilities', {}).get('canAcceptOwnership') is not True:
                    row['status'] = 'changed'
                    row['detail'] = 'Google 已不再显示此账号有待接收邀请。'
                    continue
                run.check_canceled()
                stage = 'write'
                _execute(recipient.permissions().update(fileId=row['id'], permissionId=target['permission'],
                                                       supportsAllDrives=True, transferOwnership=True,
                                                       body={'role': 'owner'}, fields=PERMISSION))
                stage = 'verify'
                row['status'] = _verify(recipient, row, target)
        except BackgroundTaskCanceled:
            stopped = '已停止；已完成的云端操作不会撤销。'
            break
        except HttpError as error:
            status, stop, detail = _http_failure(error)
            uncertain = stage == 'verify' or (stage in {'invite', 'write'} and (status == 408 or status >= 500))
            row['status'] = ('unknown' if uncertain
                             else 'changed' if status == 404 else 'blocked')
            row['detail'] = detail
            if stop or row['status'] == 'unknown':
                stopped = 'Google 拒绝继续或结果不确定；请检查权限、配额或网络，再只读扫描。'
                break
        except (OSError, TransportError, HttpLib2Error):
            row['status'] = 'unknown' if stage in {'invite', 'write', 'verify'} else 'changed'
            stopped = '网络中断；未自动重发。请先重新扫描核对 Google 当前状态。'
            break
        if row['status'] == 'unknown':
            stopped = 'Google 未确认写入结果；未自动重发。请先重新扫描。'
            break
    return {**plan, 'stopped': stopped}


def summarize(plan):
    counts = Counter(row['status'] for row in plan['rows'])
    return ' · '.join(f'{label} {counts[key]}' for key, label in ITEM_STATUS.items() if counts[key]) or '无项目'


def _open_account(ref, role):
    try:
        return load_google_service(ref)
    except (GoogleAccountRefreshError, ValueError) as error:
        raise ValueError(f'{role}：{error}') from None


def run_transfer(payload, run):
    require_online('Google Drive 所有权转移')
    operation = payload['operation']
    if operation in {'receive_scan', 'accept'}:
        return _run_recipient(payload, run)
    source_ref, target_ref = payload['source_ref'], payload['target_ref']
    if source_ref['account_id'] == target_ref['account_id']:
        raise ValueError('发起和接收账号不能相同，请在此窗口选择两个不同账号。')
    try:
        with _open_account(source_ref, '发起账号') as drive, _open_account(target_ref, '接收账号') as recipient:
            source, _ = _identity(drive)
            target, quota = _identity(recipient, quota=True)
            if source['permission'] == target['permission'] or source['email'] == target['email']:
                raise ValueError('两份授权实际指向同一个 Google 账号，未执行。')
            if operation == 'scan':
                return scan(drive, folder_id(payload['root']), source, target, quota, run)
            plan = payload['plan']
            if operation != 'invite' or (source, target) != (plan['source'], plan['target']):
                raise ValueError('转移操作或实际 Google 身份不再与预览一致，请重新扫描。')
            if plan.get('stopped'):
                raise ValueError('上次操作未完整核对，请先重新扫描。')
            result = apply(drive, recipient, plan, source, target, operation, run)
            if result['stopped']:
                raise BackgroundTaskResultError(result['stopped'], result)
            return result
    except HttpError as error:
        _, _, detail = _http_failure(error)
        raise ValueError(f'Google Drive 请求失败（{detail}）。请检查 API、授权、访问权限或配额。') from None
    except (OSError, TransportError, HttpLib2Error):
        raise ValueError('无法连接 Google Drive；请检查网络后重新扫描。') from None


def _run_recipient(payload, run):
    root = folder_id(payload['root'])
    try:
        with _open_account(payload['target_ref'], '接收账号') as recipient:
            target, quota = _identity(recipient, quota=True)
            if target['email'] != payload['expected_email']:
                raise ValueError('Google 返回的登录账号和所选接收账号不同，未执行。')
            if payload['operation'] == 'receive_scan':
                return scan(recipient, root, None, target, quota, run)
            plan = payload['plan']
            if plan.get('stopped') or plan.get('root') != root or plan.get('target') != target:
                raise ValueError('接收账号或目录与预览不符，请用新账号重新查邀请。')
            result = apply(recipient, recipient, plan, plan['source'], target, 'accept', run)
            if result['stopped']:
                raise BackgroundTaskResultError(result['stopped'], result)
            return result
    except HttpError as error:
        _, _, detail = _http_failure(error)
        raise ValueError(f'接收账号的 Google Drive 请求失败（{detail}）。请检查新账号的访问权限或配额。') from None
    except (OSError, TransportError, HttpLib2Error):
        raise ValueError('无法连接 Google Drive；请检查网络后重新查邀请。') from None
