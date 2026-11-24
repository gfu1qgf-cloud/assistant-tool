from app_plugins.api import MAIN_MENU, GoogleAuthorization, PluginCommand

from .ownership import PURPOSE
from .revoke_shares import AUDIT_PURPOSE, PURPOSE as REVOKE_PURPOSE
from .folder_clone import PURPOSE as CLONE_PURPOSE


class GoogleDriveBrowserPlugin:
    plugin_id = 'google_drive_browser'
    display_name = '谷歌网盘助手'
    version = '1.6'
    required_api_version = 1

    def __init__(self):
        self.context = self.dialog = self.ownership_dialog = self.revoke_dialog = self.audit_dialog = None
        self.clone_dialog = None
        self.sync_dialog = None

    def register(self, context):
        self.context = context
        menu = self.display_name
        context.register_command(PluginCommand('open', '浏览与收藏…', lambda _rows: self.open_dialog(),
            frozenset({MAIN_MENU}), order=19, submenu=menu,
            tooltip='完整比例缩略图、离线收藏目录与图片／视频预览；云端只读'))
        scopes = ('https://www.googleapis.com/auth/drive',)
        context.register_google_authorization(GoogleAuthorization(
            PURPOSE, '网盘批量转移所有权', 'drive', 'v3', scopes, 105, select_in_plugin=True,
            default_roles=(('source', '默认发起账号（旧）'), ('target', '默认接收账号（新）')),
            personal_gmail_only=True))
        context.register_command(PluginCommand('transfer_ownership', '所有权转移／接收…',
            lambda _rows: self.open_ownership(), frozenset({MAIN_MENU}), order=20, submenu=menu,
            tooltip='可用两个账号发起转移，或只用新账号接收已有邀请'))
        context.register_google_authorization(GoogleAuthorization(
            CLONE_PURPOSE, '网盘文件夹克隆', 'drive', 'v3', scopes, 108,
            select_in_plugin=True, personal_gmail_only=True))
        context.register_command(PluginCommand('folder_clone', '文件夹克隆…',
            lambda _rows: self.open_folder_clone(), frozenset({MAIN_MENU}), order=21, submenu=menu,
            tooltip='保留子文件夹结构，在云端复制到同账号或另一账号，不移动原文件'))
        context.register_google_authorization(GoogleAuthorization(
            REVOKE_PURPOSE, '网盘文件夹撤销共享', 'drive', 'v3', scopes, 106,
            select_in_plugin=True, personal_gmail_only=True))
        context.register_google_authorization(GoogleAuthorization(
            AUDIT_PURPOSE, '网盘共享检查（只读）', 'drive', 'v3',
            ('https://www.googleapis.com/auth/drive.readonly',), 107, select_in_plugin=True, personal_gmail_only=True))
        context.register_command(PluginCommand('inspect_shares', '检查文件夹共享（只读）…',
            lambda _rows: self.open_share_audit(), frozenset({MAIN_MENU}), order=22, submenu=menu,
            tooltip='查看共享对象、角色、公开链接和继承权限，不修改云端'))
        context.register_command(PluginCommand('revoke_shares', '撤销指定文件夹共享…',
            lambda _rows: self.open_revoke_shares(), frozenset({MAIN_MENU}), order=23, submenu=menu,
            tooltip='只清理指定文件夹及其下的自有项目，先扫描后撤权，不删除文件'))
        from model.DriveVideoSync import AUTHORIZATION
        context.register_google_authorization(AUTHORIZATION)
        context.register_command(PluginCommand('cloud_sync', '本地同步与按需文件…',
            lambda _rows: self.open_cloud_sync(), frozenset({MAIN_MENU}), order=24, submenu=menu,
            tooltip='只读同步：按后缀预下载，其余按需；关闭主程序不停止后台。'))
        from .google_nodes import register_google_nodes
        register_google_nodes(context)

    def open_dialog(self):
        if self.dialog is None:
            from .ui import DriveBrowserDialog
            self.dialog = DriveBrowserDialog(self.context, self.context.parent_widget)
        self.dialog.show(); self.dialog.raise_(); self.dialog.activateWindow()
        return self.dialog

    def open_ownership(self):
        if self.ownership_dialog is None:
            from .ownership_ui import OwnershipDialog
            self.ownership_dialog = OwnershipDialog(self.context, self.context.parent_widget)
        self.ownership_dialog.show()
        self.ownership_dialog.raise_()
        self.ownership_dialog.activateWindow()
        return self.ownership_dialog

    def open_revoke_shares(self):
        if self.revoke_dialog is None:
            from .revoke_shares_ui import RevokeSharesDialog
            self.revoke_dialog = RevokeSharesDialog(self.context, self.context.parent_widget)
        self.revoke_dialog.show()
        self.revoke_dialog.raise_()
        self.revoke_dialog.activateWindow()
        return self.revoke_dialog

    def open_share_audit(self):
        if self.audit_dialog is None:
            from .revoke_shares_ui import RevokeSharesDialog
            self.audit_dialog = RevokeSharesDialog(self.context, self.context.parent_widget, audit_only=True)
        self.audit_dialog.show()
        self.audit_dialog.raise_()
        self.audit_dialog.activateWindow()
        return self.audit_dialog

    def open_folder_clone(self):
        if self.clone_dialog is None:
            from .folder_clone_ui import FolderCloneDialog
            self.clone_dialog = FolderCloneDialog(self.context,self.context.parent_widget)
        self.clone_dialog.show()
        self.clone_dialog.raise_()
        self.clone_dialog.activateWindow()
        return self.clone_dialog

    def open_cloud_sync(self):
        if self.sync_dialog is None:
            from .cloud_sync_ui import CloudSyncDialog
            self.sync_dialog = CloudSyncDialog(self.context, self.context.parent_widget)
        self.sync_dialog.showNormal()
        self.sync_dialog.raise_()
        self.sync_dialog.activateWindow()
        return self.sync_dialog

    def start(self): pass
    def apply_settings(self, _config): return True
    def can_close(self): return True, ''
    def stop(self):
        if self.sync_dialog is not None:
            self.sync_dialog.hide()  # Never stop the independent provider on GUI shutdown.
        if self.clone_dialog is not None:
            self.clone_dialog.stop()
            self.clone_dialog.hide()
        if self.audit_dialog is not None:
            self.audit_dialog.stop()
            self.audit_dialog.hide()
        if self.revoke_dialog is not None:
            self.revoke_dialog.stop()
            self.revoke_dialog.hide()
        if self.ownership_dialog is not None:
            self.ownership_dialog.stop()
            self.ownership_dialog.hide()
        if self.dialog is not None: self.dialog.shutdown()
