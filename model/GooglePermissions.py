"""User-facing Google OAuth permissions, independent of plugin account selection."""

PREFIX = 'https://www.googleapis.com/auth/'
IDENTITY_SCOPES = frozenset(('openid', 'email', 'profile', PREFIX+'userinfo.profile', PREFIX+'userinfo.email'))

# Within each service, show the broadest granted permission in the account table.
SERVICES = (
    ('Google 网盘', ('drive', 'drive.readonly', 'drive.file')),
    ('Google 文档', ('documents', 'documents.readonly')),
    ('Google 表格', ('spreadsheets', 'spreadsheets.readonly')),
)
OPTIONS = {
    'drive': ('完整读写', '查看和管理整个网盘的文件，包括修改、删除和共享。'),
    'drive.readonly': ('只读', '查看和下载整个网盘的文件，不修改。'),
    'drive.file': ('仅应用文件', '仅读写此应用创建或经 Google 授予此应用访问的文件。'),
    'documents': ('读写', '查看和管理 Google 文档。'),
    'documents.readonly': ('只读', '查看 Google 文档，不修改。'),
    'spreadsheets': ('读写', '查看和管理 Google 表格。'),
    'spreadsheets.readonly': ('只读', '查看 Google 表格，不修改。'),
}
CORE_SCOPES = frozenset(PREFIX + key for key in OPTIONS)


def scope_name(scope):
    short = scope.removeprefix(PREFIX)
    for service, keys in SERVICES:
        if short in keys:
            return service + ' · ' + OPTIONS[short][0]
    return short


def service_permissions(granted, keys):
    found = [key for key in keys if PREFIX + key in granted]
    if not found:
        return '未授权', '此类别没有已记录的授权。'
    if 'drive' not in found and {'drive.readonly', 'drive.file'}.issubset(found):
        summary = '只读＋应用文件读写'
    else:
        summary = OPTIONS[found[0]][0]
    return summary, '\n'.join(OPTIONS[key][1] for key in found)
