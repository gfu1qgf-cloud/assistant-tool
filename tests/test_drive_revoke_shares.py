import copy
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from googleapiclient.discovery import build
from qt_compat import QtCore, QtWidgets

from app_plugins.builtin.google_drive_browser import revoke_shares as tool
from app_plugins.builtin.google_drive_browser.revoke_shares_ui import RevokeSharesDialog
from model.BackgroundTasks import BackgroundTaskCanceled
from test_drive_ownership import ROOT, CHILD, FILE, OTHER, SHORT, http

ACTOR = {'email':'new@gmail.com','permission':'newkey'}
DRIVE_ROOT, OUTSIDE, TRASH, BRANCH, LEAF = ('accountDriveRoot1','outsideFolder01','trashedFile01',
                                         'nestedBranch01','nestedOwnedFile1')


def permission(key, role='reader', kind='user', **extra):
    return {'id':key,'type':kind,'role':role,**extra}


def inherited(key):
    return permission(key, permissionDetails=[{'inherited':True}])


class FakeDrive:
    def __init__(self):
        self.data = {}
        self.deletes = []
        self.file_pages = []
        self.permission_pages = []
        self.failures = {}
        self.no_inline = set()
        self.incomplete = False
        self.add(DRIVE_ROOT, mimeType=tool.FOLDER, parents=[])
        self.add(ROOT, permission('parentReader'), mimeType=tool.FOLDER, parent=DRIVE_ROOT)
        self.add(CHILD, permission('oldEditor','writer'), inherited('parentReader'), parent=ROOT)
        self.add(FILE, permission('anyoneWithLink',kind='anyone'), permission('groupReader',kind='group'))
        self.add(OTHER, permission('unrelated'), ownedByMe=False)
        self.add(SHORT, permission('teamReader'), driveId='shared-drive')
        self.add(OUTSIDE, permission('outside'), mimeType=tool.FOLDER, parent=DRIVE_ROOT)
        self.add(TRASH, permission('trashReader'), trashed=True)

    def add(self, key, *acl, parent=ROOT, **fields):
        self.data[key] = dict(id=key,name=key,mimeType='video/mp4',ownedByMe=True,
                              owners=[{'permissionId':ACTOR['permission']}],
                              parents=[parent], capabilities={'canListChildren':True},
                              permissions=[permission(ACTOR['permission'],'owner'),*acl])
        self.data[key].update(fields)

    def __enter__(self): return self
    def __exit__(self, *_args): pass

    @staticmethod
    def request(value):
        def execute(num_retries):
            assert num_retries == 0
            return copy.deepcopy(value)
        return SimpleNamespace(execute=execute)

    def about(self):
        return SimpleNamespace(get=lambda **_:self.request({'user':{'emailAddress':ACTOR['email'],
                                                             'permissionId':ACTOR['permission']}}))

    def files(self):
        def listing(**args):
            parent = args['q'].split("'")[1]
            assert args['q'] == f"'{parent}' in parents and trashed = false"
            assert args['includeItemsFromAllDrives'] is False
            assert args['includePermissionsForView'] == 'published'
            page = args['pageToken']
            self.file_pages.append((parent,page))
            rows = [copy.deepcopy(row) for row in self.data.values()
                    if row['parents'] == [parent] and not row.get('trashed')]
            for row in rows:
                if row['id'] in self.no_inline:
                    row.pop('permissions')
            return self.request(dict(files=rows[2:] if page else rows[:2],
                                     nextPageToken=None if page or len(rows) <= 2 else 'next',
                                     incompleteSearch=self.incomplete))
        return SimpleNamespace(list=listing,get=lambda fileId,**_:self.request(
            self.data[DRIVE_ROOT if fileId=='root' else fileId]))

    def permissions(self):
        def listing(fileId, pageToken, **args):
            assert args['includePermissionsForView'] == 'published'
            self.permission_pages.append((fileId,pageToken))
            acl = self.data[fileId]['permissions']
            return self.request({'permissions':acl[1:] if pageToken else acl[:1],
                                 'nextPageToken':None if pageToken or len(acl) <= 1 else 'next'})
        def delete(fileId, permissionId, **_args):
            def execute(num_retries):
                assert num_retries == 0
                self.deletes.append((fileId,permissionId))
                if fileId in self.failures: raise self.failures[fileId]
                self.data[fileId]['permissions'] = [p for p in self.data[fileId]['permissions']
                                                     if p['id'] != permissionId]
                for row in self.data.values():
                    if row.get('parents') == [fileId]:
                        row['permissions'] = [p for p in row['permissions'] if p != inherited(permissionId)]
                return {}
            return SimpleNamespace(execute=execute)
        return SimpleNamespace(list=listing,delete=delete)


class RevokeSharesTests(unittest.TestCase):
    def setUp(self):
        self.drive, self.run = FakeDrive(), Mock()

    def scan(self):
        return tool.scan(self.drive,ACTOR,ROOT,self.run)

    def test_folder_only_handles_links_groups_and_subfiles_never_owner_elsewhere_or_trash(self):
        self.drive.no_inline.add(FILE)
        preview = self.scan()
        self.assertEqual(self.drive.file_pages,[(ROOT,None),(ROOT,'next')])
        self.assertIn((FILE,'next'),self.drive.permission_pages)
        self.assertEqual(self.drive.deletes,[])
        self.assertEqual(preview['checked'],5)
        self.assertEqual(tool.counts(preview),(4,1,0))
        result = tool._revoke(self.drive,ACTOR,preview,self.run)
        self.assertEqual(set(self.drive.deletes),{(ROOT,'parentReader'),(CHILD,'oldEditor'),
                                                 (FILE,'anyoneWithLink'),(FILE,'groupReader')})
        self.assertEqual(result['removed'],4)
        self.assertEqual(result['rows'],[])
        self.assertNotIn(OUTSIDE,{file for file,_ in self.drive.deletes})
        self.assertEqual(self.drive.data[OUTSIDE]['permissions'][-1]['id'],'outside')
        self.assertEqual(self.drive.data[TRASH]['permissions'][-1]['id'],'trashReader')
        self.assertEqual(self.drive.data[OTHER]['permissions'][-1]['id'],'unrelated')

    def test_inherited_outside_owned_tree_and_publication_are_reported(self):
        self.drive.add('anotherOwned123', inherited('outsideReader'),
                       permission('publishedViewer','publishedReader','anyone',view='published'))
        result = tool._revoke(self.drive,ACTOR,self.scan(),self.run)
        self.assertFalse(any(key == 'anotherOwned123' for key,_ in self.drive.deletes))
        self.assertEqual(tool.counts(result),(0,1,1))

    def test_changed_owner_and_permission_are_not_written(self):
        preview = self.scan()
        self.drive.data[CHILD]['ownedByMe'] = False
        self.drive.data[FILE]['permissions'][1]['role'] = 'writer'
        self.drive.data[FILE]['permissions'].append(permission('newReader'))
        result = tool._revoke(self.drive,ACTOR,preview,self.run)
        self.assertEqual(set(self.drive.deletes),{(ROOT,'parentReader'),(FILE,'groupReader')})
        self.assertEqual(tool.counts(result),(2,0,0))
        self.assertIn('所有者已改变',result['notes'][0]['detail'])

    def test_uncertain_write_stops_and_never_retries(self):
        self.drive.failures[ROOT] = TimeoutError()
        result = tool._revoke(self.drive,ACTOR,self.scan(),self.run)
        self.assertEqual(self.drive.deletes,[(ROOT,'parentReader')])
        self.assertIn('网络中断',result['stopped'])
        self.assertEqual(result['removed'],0)

    def test_local_403_does_not_stop_other_files_and_stays_in_rescan(self):
        self.drive.failures[ROOT] = http(403,'insufficientFilePermissions')
        result = tool._revoke(self.drive,ACTOR,self.scan(),self.run)
        self.assertEqual(result['removed'],3)
        self.assertEqual(tool.counts(result),(1,1,0))
        self.assertIn('403',result['notes'][0]['detail'])

    def test_cancel_and_incomplete_listing_never_write(self):
        preview = self.scan()
        self.run.check_canceled.side_effect = BackgroundTaskCanceled()
        with self.assertRaises(BackgroundTaskCanceled):
            tool._revoke(self.drive,ACTOR,preview,self.run)
        self.run.check_canceled.side_effect = None
        self.drive.incomplete = True
        with self.assertRaisesRegex(ValueError,'不完整'):
            self.scan()
        self.assertEqual(self.drive.deletes,[])

    def test_worker_rejects_wrong_selected_email_and_preview_identity(self):
        payload = {'reference':{'authorization_id':'google_drive_browser.revoke_shares'},
                   'operation':'revoke','expected_email':'wrong@gmail.com','plan':self.scan(),'root':ROOT}
        with patch.object(tool,'require_online'), patch.object(tool,'_open_account',return_value=self.drive):
            with self.assertRaisesRegex(ValueError,'实际登录账号'):
                tool.run_revoke_shares(payload,self.run)
            payload['expected_email'] = ACTOR['email']
            payload['plan']['actor'] = {**ACTOR,'permission':'anotherkey'}
            with self.assertRaisesRegex(ValueError,'预览已变化'):
                tool.run_revoke_shares(payload,self.run)
        self.assertEqual(self.drive.deletes,[])

    def test_branch_moved_out_after_preview_is_not_touched(self):
        self.drive.add(BRANCH, permission('branchReader'), mimeType=tool.FOLDER)
        self.drive.add(LEAF, permission('leafReader'), parent=BRANCH)
        preview = self.scan()
        self.assertIn(LEAF,{row['id'] for row in preview['rows']})
        self.drive.data[BRANCH]['parents'] = [OUTSIDE]
        result = tool._revoke(self.drive,ACTOR,preview,self.run)
        self.assertFalse(any(key in {BRANCH,LEAF,OUTSIDE} for key,_ in self.drive.deletes))
        self.assertEqual({row['id'] for row in result['notes']},{BRANCH,LEAF})

    def test_missing_folder_my_drive_and_changed_folder_cannot_revoke(self):
        plan = self.scan()
        self.drive.data[ROOT]['ownedByMe'] = False
        with self.assertRaisesRegex(ValueError,'所选账号拥有'):
            self.scan()
        with self.assertRaisesRegex(ValueError,'所有者已改变'):
            tool._revoke(self.drive,ACTOR,plan,self.run)
        with self.assertRaisesRegex(ValueError,'整个'):
            tool.scan(self.drive,ACTOR,DRIVE_ROOT,self.run)
        args = {'reference':{'authorization_id':'google_drive_browser.revoke_shares'},'operation':'revoke',
                'expected_email':ACTOR['email'],'plan':plan}
        with patch.object(tool,'require_online'), patch.object(tool,'_open_account',return_value=self.drive) as open_account:
            with self.assertRaisesRegex(ValueError,'文件夹链接'):
                tool.run_revoke_shares(args,self.run)
            open_account.assert_not_called()
            with self.assertRaisesRegex(ValueError,'预览已变化'):
                tool.run_revoke_shares({**args,'root':OUTSIDE},self.run)
        self.assertEqual(self.drive.deletes,[])

    def test_owned_file_inside_foreign_folder_is_in_scope_but_foreign_acl_is_not(self):
        self.drive.add(BRANCH, permission('foreignFolderReader'), mimeType=tool.FOLDER, ownedByMe=False)
        self.drive.add(LEAF, permission('ownedFileReader'), parent=BRANCH)
        self.drive.add('shortcutToOuter1', permission('shortcutReader'),
                       mimeType='application/vnd.google-apps.shortcut', shortcutDetails={'targetId':OUTSIDE})
        plan = self.scan()
        result = tool._revoke(self.drive,ACTOR,plan,self.run)
        self.assertIn((LEAF,'ownedFileReader'),self.drive.deletes)
        self.assertFalse(any(file in {BRANCH,OUTSIDE} for file,_ in self.drive.deletes))
        self.assertNotIn(OUTSIDE,{key for key,_ in self.drive.file_pages})
        self.assertFalse(result['stopped'])

    def test_discovery_sdk_builds_permission_delete_not_file_delete(self):
        transport = Mock(spec=['request'])
        client = build('drive','v3',http=transport,static_discovery=True)
        options = dict(fileId=FILE,supportsAllDrives=True)
        read = client.permissions().list(**options,includePermissionsForView='published',
                                        fields='nextPageToken,permissions('+tool.PERMISSION_FIELDS+')')
        folder = client.files().get(fileId=ROOT,fields=tool.SCAN_FIELDS,supportsAllDrives=True,
                                    includePermissionsForView='published')
        write = client.permissions().delete(**options,permissionId='anyoneWithLink')
        self.assertIn('includePermissionsForView=published',read.uri)
        self.assertIn('includePermissionsForView=published',folder.uri)
        self.assertEqual(write.method,'DELETE')
        self.assertIn('/files/'+FILE+'/permissions/anyoneWithLink',write.uri)
        transport.request.assert_not_called()

    def test_audit_lists_people_groups_and_links_without_changing_any_permission(self):
        acl = self.drive.data[FILE]['permissions']
        acl[1].update(allowFileDiscovery=False, permissionDetails=[{'inherited':False}])
        acl[2].update(emailAddress='group@example.test',permissionDetails=[{'inherited':True}])
        acl.append(permission('rolePending','writer',emailAddress='recipient@example.test',pendingOwner=True))
        payload = {'reference':{'authorization_id':'google_drive_browser.inspect_shares'},
                   'operation':'audit','expected_email':ACTOR['email'],'root':ROOT}
        with patch.object(tool,'require_online'), patch.object(tool,'_open_account',return_value=self.drive) as account:
            result = tool.run_share_audit(payload,self.run)
            with self.assertRaisesRegex(ValueError,'不支持'):
                tool.run_share_audit({**payload,'operation':'revoke','plan':result},self.run)
            with self.assertRaisesRegex(ValueError,'重新选择'):
                tool.run_revoke_shares({**payload,'operation':'revoke','plan':result},self.run)
        account.assert_called_once()
        self.assertEqual(result['phase'],'audit')
        self.assertNotIn(OUTSIDE,{row['id'] for row in result['rows']})
        row = next(row for row in result['rows'] if row['id']==FILE)
        self.assertEqual(row['access'],['公开：知道链接的任何人｜查看者｜单独共享',
                                        '群组：group@example.test｜查看者｜继承',
                                        '人员：recipient@example.test｜编辑者（待接收所有权）｜来源未标明'])
        self.assertEqual(self.drive.deletes,[])


class RevokeSharesUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def test_audit_window_uses_readonly_account_and_can_copy_selected_details(self):
        context = Mock()
        context.google_account_choices.side_effect = lambda purpose, **_: [
            {'id':'read','email':ACTOR['email'],'ready':purpose==tool.AUDIT_PURPOSE},
            {'id':'full','email':'another@gmail.com','ready':purpose==tool.PURPOSE}]
        context.prepare_google_account.return_value = {'authorization_id':'google_drive_browser.inspect_shares'}
        window = RevokeSharesDialog(context,audit_only=True)
        try:
            window.refresh_accounts()
            window.account.setCurrentIndex(window.account.findData('read'))
            window.folder.setText(ROOT)
            self.assertTrue(window.preview.isEnabled())
            self.assertTrue(window.revoke.isHidden())
            window.preview.click()
            context.prepare_google_account.assert_called_once_with(tool.AUDIT_PURPOSE,account_id='read')
            submitted = context.submit_background_task.call_args.kwargs
            self.assertIs(submitted['runner'],tool.run_share_audit)
            self.assertEqual(submitted['payload']['operation'],'audit')
            window.completed(tool.scan(FakeDrive(),ACTOR,ROOT,Mock(),audit=True))
            window.finished()
            self.assertIn('文件 ID',window.share_detail.toPlainText())
            self.assertTrue(window.copy_access.isEnabled())
            with patch.object(QtWidgets.QApplication,'clipboard') as clipboard:
                window.copy_access.click()
            clipboard.return_value.setText.assert_called_once_with(window.share_detail.toPlainText())
            window.start_revoke()
            self.assertEqual(context.submit_background_task.call_count,1)
            window.account.setCurrentIndex(window.account.findData('full'))
            self.assertTrue(window.preview.isEnabled())
            self.assertFalse(window.copy_access.isEnabled())
        finally:
            window.deleteLater()
            self.app.sendPostedEvents(None,QtCore.QEvent.Type.DeferredDelete)

    def test_editing_folder_discards_previous_preview(self):
        context = Mock()
        context.google_account_choices.return_value = [{'id':'synthetic','email':ACTOR['email'],'ready':True}]
        window = RevokeSharesDialog(context)
        try:
            window.refresh_accounts()
            window.account.setCurrentIndex(1)
            window.folder.setText(ROOT)
            window.completed(tool.scan(FakeDrive(),ACTOR,ROOT,Mock()))
            window.update_buttons()
            self.assertTrue(window.revoke.isEnabled())
            window.folder.setText(OUTSIDE)
            self.assertIsNone(window.plan)
            self.assertFalse(window.revoke.isEnabled())
            self.assertEqual(window.table_model.rowCount(),0)
            window.start_revoke()
            context.submit_background_task.assert_not_called()
        finally:
            window.deleteLater()
            self.app.sendPostedEvents(None,QtCore.QEvent.Type.DeferredDelete)

    def test_no_write_until_preview_and_explicit_confirmation(self):
        context = Mock()
        context.google_account_choices.return_value = [{'id':'synthetic','email':ACTOR['email'],'ready':True}]
        context.prepare_google_account.return_value = {'authorization_id':'google_drive_browser.revoke_shares',
                                                        'account_id':'synthetic'}
        window = RevokeSharesDialog(context)
        try:
            window.refresh_accounts()
            self.assertFalse(window.preview.isEnabled())
            window.account.setCurrentIndex(1)
            self.assertFalse(window.preview.isEnabled())
            window.folder.setText('https://drive.google.com/drive/folders/'+ROOT)
            self.assertTrue(window.preview.isEnabled())
            self.assertFalse(window.revoke.isEnabled())
            window.preview.click()
            first = context.submit_background_task.call_args.kwargs
            self.assertEqual(first['payload']['operation'],'scan')
            self.assertEqual(first['payload']['expected_email'],ACTOR['email'])
            self.assertEqual(first['payload']['root'],ROOT)
            window.completed(tool.scan(FakeDrive(),ACTOR,ROOT,Mock()))
            window.finished()
            self.assertTrue(window.revoke.isEnabled())
            def dismiss(box): box.button(QtWidgets.QMessageBox.StandardButton.Cancel).click()
            with patch.object(QtWidgets.QMessageBox,'exec',new=dismiss):
                window.revoke.click()
            self.assertEqual(context.submit_background_task.call_count,1)
            def accept(box):
                next(button for button in box.buttons()
                     if box.buttonRole(button) == QtWidgets.QMessageBox.ButtonRole.AcceptRole).click()
            with patch.object(QtWidgets.QMessageBox,'exec',new=accept):
                window.revoke.click()
            args = context.submit_background_task.call_args.kwargs
            self.assertEqual(args['payload']['operation'],'revoke')
            self.assertEqual(args['payload']['root'],ROOT)
            self.assertFalse(args['retryable'])
            self.assertFalse(window.revoke.isEnabled())
            self.assertIsNone(window.plan)
        finally:
            window.deleteLater()
            self.app.sendPostedEvents(None,QtCore.QEvent.Type.DeferredDelete)
