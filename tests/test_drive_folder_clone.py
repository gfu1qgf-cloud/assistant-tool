import copy
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from googleapiclient.discovery import build
from qt_compat import QtCore, QtWidgets

from app_plugins.builtin.google_drive_browser import folder_clone as tool
from app_plugins.builtin.google_drive_browser.folder_clone_ui import FolderCloneDialog
from model.BackgroundTasks import BackgroundTaskResultError
from test_drive_ownership import CHILD, FILE, NEW, OLD, ROOT, SHORT, http

HOME, DEST, DOC, RESTRICTED, LOCKED = ('targetDriveRoot','targetFolder001','googleDoc0001','restricted01','lockedFolder01')
DOC_TYPE = 'application/vnd.google-apps.document'
REF = {'authorization_id':'google_drive_browser.folder_clone','account_id':'new'}
QUOTA = {'limit':'1000000','usage':'100'}


def item(key, name, mime, parent=None, actor=OLD, **fields):
    row = {'id':key,'name':name,'mimeType':mime,'parents':[parent] if parent else [],
           'owners':[{'permissionId':actor['permission']}],
           'version':'1','capabilities':{'canListChildren':True,'canCopy':True,'canAddChildren':True}}
    row.update(fields)
    return row


class FakeDrive:
    def __init__(self):
        entries = (
            item(HOME,'My Drive',tool.FOLDER,actor=NEW),
            item(DEST,'备份目标',tool.FOLDER,HOME,actor=NEW),
            item(ROOT,'源目录',tool.FOLDER),
            item(CHILD,'子目录',tool.FOLDER,ROOT),
            item(FILE,'视频.mp4','video/mp4',CHILD,size='5000'),
            item(DOC,'文档',DOC_TYPE,ROOT),
            item(SHORT,'快捷方式',tool.SHORTCUT,ROOT),
            item(RESTRICTED,'不允许复制','video/mp4',ROOT,capabilities={'canCopy':False}),
            item(LOCKED,'无权浏览',tool.FOLDER,ROOT,capabilities={'canListChildren':False}),
        )
        self.data = {row['id']:row for row in entries}
        self.writes = []
        self.pages = []
        self.fail_after = None
        self.move_after = None
        self.quota = QUOTA

    def __enter__(self): return self
    def __exit__(self,*_): pass

    @staticmethod
    def req(fn):
        def execute(*,num_retries):
            assert num_retries == 0
            return copy.deepcopy(fn())
        return SimpleNamespace(execute=execute)

    def about(self):
        return SimpleNamespace(get=lambda **_: self.req(lambda: {
            'user':{'emailAddress':NEW['email'],'permissionId':NEW['permission']},'storageQuota':self.quota}))

    def files(self):
        def get(*,fileId,**_):
            def read():
                key = HOME if fileId == 'root' else fileId
                if key not in self.data: raise http(404)
                return self.data[key]
            return self.req(read)
        def listing(*,q,pageToken,**_):
            def read():
                parent = q.split("'")[1]
                self.pages.append((parent,pageToken))
                rows = [row for row in self.data.values() if row['parents']==[parent] and not row.get('trashed')]
                if " and name = " in q:
                    name = q.split(" and name = ",1)[1][1:-1]
                    rows = [row for row in rows if tool._query(row['name']) == name]
                pos = int(pageToken or 0)
                return {'files':rows[pos:pos+2],'nextPageToken':str(pos+2) if pos+2 < len(rows) else ''}
            return self.req(read)
        def create(**kwargs):
            return self.req(lambda:self.write('create',None,kwargs))
        def remote_copy(fileId,**kwargs):
            return self.req(lambda:self.write('copy',fileId,kwargs))
        return SimpleNamespace(get=get,list=listing,create=create,copy=remote_copy)

    def write(self,action,source,kwargs):
        body = kwargs['body']
        self.writes.append((action,source,copy.deepcopy(body)))
        key = f'createdCopy{len(self.writes):05}'
        row = item(key,body['name'],body['mimeType'] if action=='create' else self.data[source]['mimeType'],
                   body['parents'][0],actor=NEW,appProperties=body['appProperties'])
        self.data[key] = row
        if source and source == self.fail_after:
            self.fail_after = None
            raise TimeoutError('write result unknown')
        if self.move_after and len(self.writes)==1:
            row['parents'] = [self.move_after]
        return row


class FolderCloneTests(unittest.TestCase):
    def setUp(self):
        self.drive = FakeDrive()
        self.run = Mock()

    def preview(self,*,source=ROOT,target=DEST,name=''):
        return tool.preview(self.drive,NEW,QUOTA,source,target,name,self.run)

    def test_builds_subfolders_and_cloud_copies_cross_account_without_touching_original(self):
        original = copy.deepcopy(self.drive.data)
        plan = self.preview(name="副本 '一' \\")
        self.assertFalse(self.drive.writes)
        self.assertEqual(plan['bytes'],5000)
        self.assertEqual(plan['unknown_sizes'],1)
        self.assertIn((ROOT,'2'),self.drive.pages)
        self.assertNotIn((SHORT,None),self.drive.pages)
        result = tool.clone(self.drive,plan,self.run)
        copies = {row['id']:row['copy_id'] for row in result['rows']}
        self.assertNotEqual(result['root_copy'],ROOT)
        self.assertEqual(self.drive.data[result['root_copy']]['parents'],[DEST])
        self.assertEqual(self.drive.data[copies[FILE]]['parents'],[copies[CHILD]])
        self.assertEqual(self.drive.data[copies[DOC]]['mimeType'],DOC_TYPE)
        self.assertEqual({source for act,source,_ in self.drive.writes if act=='copy'},{FILE,DOC})
        self.assertEqual({key:self.drive.data[key] for key in original},original)
        resumed = self.preview(name=plan['name'])
        self.assertTrue(all(row['status']=='existing' for row in resumed['rows'] if row['id'] in {ROOT,CHILD,FILE,DOC}))

    def test_resume_after_uncertain_write_skips_copies_already_in_destination(self):
        plan = self.preview()
        self.drive.fail_after = DOC
        partial = tool.clone(self.drive,plan,self.run)
        self.assertTrue(partial['stopped'])
        self.assertTrue(partial['root_copy'])
        ready = self.preview()
        self.assertEqual(ready['root_copy'],partial['root_copy'])
        self.assertEqual(next(row['status'] for row in ready['rows'] if row['id']==DOC),'existing')
        result = tool.clone(self.drive,ready,self.run)
        self.assertFalse(result['stopped'])
        self.assertEqual([source for act,source,_ in self.drive.writes if act=='copy'],[DOC,FILE])

    def test_target_in_source_existing_user_folder_and_missing_source_cannot_write(self):
        self.drive.data[CHILD]['owners'] = [{'permissionId':NEW['permission']}]
        with self.assertRaisesRegex(ValueError,'不能是源'):
            self.preview(target=CHILD)
        self.drive.data['manualFolder01'] = item('manualFolder01','源目录（副本）',tool.FOLDER,DEST,actor=NEW)
        with self.assertRaisesRegex(ValueError,'不会合并'):
            self.preview()
        with self.assertRaisesRegex(ValueError,'共享给目标'):
            self.preview(source='missingFolder01')
        self.assertEqual(self.drive.writes,[])

    def test_moved_copied_branch_prevents_more_writes(self):
        plan = self.preview()
        self.drive.move_after = HOME
        result = tool.clone(self.drive,plan,self.run)
        self.assertTrue(result['stopped'])
        self.assertEqual(len(self.drive.writes),1)

    def test_worker_uses_only_target_credential_and_rejects_stale_preview_and_quota(self):
        payload = {'reference':REF,'source':ROOT,'target':'','email':NEW['email'],'operation':'scan'}
        with patch.object(tool,'require_online'), patch.object(tool,'_open_account',return_value=self.drive) as load:
            plan = tool.run_folder_clone(payload,self.run)
            self.assertEqual(plan['parent'],HOME)
            self.drive.data[FILE]['version'] = '2'
            with self.assertRaisesRegex(ValueError,'重新预览'):
                tool.run_folder_clone({**payload,'operation':'clone','plan':plan},self.run)
            self.drive.data[FILE]['version'] = '1'
            self.drive.quota = {'limit':'100','usage':'99'}
            with self.assertRaisesRegex(ValueError,'超过'):
                tool.run_folder_clone({**payload,'operation':'clone','plan':plan},self.run)
            self.assertTrue(all(call.args==(REF,'目标账号') for call in load.call_args_list))
        self.assertEqual(self.drive.writes,[])

    def test_worker_can_complete_and_discover_the_new_folder_on_next_preview(self):
        payload = {'reference':REF,'source':ROOT,'target':DEST,'email':NEW['email'],'operation':'scan'}
        with patch.object(tool,'require_online'), patch.object(tool,'_open_account',return_value=self.drive):
            first = tool.run_folder_clone(payload,self.run)
            result = tool.run_folder_clone({**payload,'operation':'clone','plan':first},self.run)
            resumed = tool.run_folder_clone(payload,self.run)
        self.assertEqual(result['root_copy'],resumed['root_copy'])
        self.assertEqual({row['id'] for row in result['rows'] if row['status']=='copied'},{ROOT,CHILD,FILE,DOC})
        self.assertFalse(any(row['status'] in {'folder','copy'} for row in resumed['rows']))

    def test_sdk_builds_copy_and_create_without_upload_or_delete(self):
        transport = Mock(spec=['request'])
        drive = build('drive','v3',http=transport,static_discovery=True)
        options = {'body':{'name':'新副本','parents':[DEST]},'fields':tool.FIELDS,
                   'ignoreDefaultVisibility':True,'supportsAllDrives':True}
        copy_request = drive.files().copy(fileId=FILE,**options)
        create_request = drive.files().create(**options)
        self.assertEqual((copy_request.method,create_request.method),('POST','POST'))
        self.assertIn('/files/'+FILE+'/copy',copy_request.uri)
        self.assertNotIn('/upload/',create_request.uri)
        transport.request.assert_not_called()


class FolderCloneUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def test_preview_and_confirmation_only_choose_target(self):
        context = Mock()
        context.google_account_choices.return_value = [{'id':'new','email':NEW['email'],'ready':True}]
        context.prepare_google_account.return_value = REF
        window = FolderCloneDialog(context)
        try:
            window.refresh_accounts()
            window.account.setCurrentIndex(1)
            window.source.setText(ROOT)
            window.target.setText(DEST)
            self.assertTrue(window.preview.isEnabled())
            self.assertFalse(window.copy.isEnabled())
            window.preview.click()
            request = context.submit_background_task.call_args.kwargs['payload']
            self.assertEqual(request['operation'],'scan')
            self.assertEqual(request['reference'],REF)
            window.completed(tool.preview(FakeDrive(),NEW,QUOTA,ROOT,DEST,'',Mock()))
            window.finished()
            self.assertTrue(window.copy.isEnabled())
            with patch.object(QtWidgets.QMessageBox,'exec',return_value=QtWidgets.QMessageBox.StandardButton.Cancel):
                window.copy.click()
            self.assertEqual(context.submit_background_task.call_count,1)
            with patch.object(QtWidgets.QMessageBox,'exec',return_value=QtWidgets.QMessageBox.StandardButton.Yes):
                window.copy.click()
            request = context.submit_background_task.call_args.kwargs['payload']
            self.assertEqual(request['operation'],'clone')
            self.assertEqual(request['target'],DEST)
            self.assertNotIn('source_ref',request)
        finally:
            window.deleteLater()
            self.app.sendPostedEvents(None,QtCore.QEvent.Type.DeferredDelete)
