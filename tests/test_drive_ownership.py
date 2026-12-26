import copy
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from googleapiclient.errors import HttpError
from googleapiclient.discovery import build
from qt_compat import QtWidgets

from app_plugins.builtin.google_drive_browser import ownership as tool
from app_plugins.builtin.google_drive_browser.ownership_ui import OwnershipDialog
from app_plugins.builtin.google_drive_browser.plugin import GoogleDriveBrowserPlugin

ROOT, CHILD, FILE, OTHER, SHORT = ('rootFolder01','childFolder1','clipOriginal01','someoneElse01','shortcutTo01')
OLD = {'email':'old@gmail.com','permission':'oldkey'}
NEW = {'email':'new@gmail.com','permission':'newkey'}


def http(status, reason=''):
    return HttpError(SimpleNamespace(status=status,reason='fake'),
                     json.dumps({'error':{'errors':[{'reason':reason}]}}).encode())


def item(key, parent=None, mime='video/mp4', owner=OLD):
    return dict(id=key,name=key,mimeType=mime,parents=[parent] if parent else [],
                owners=[{'permissionId':owner['permission']}],quotaBytesUsed='100',
                capabilities=dict(canShare=True,canListChildren=True))


class FakeDrive:
    def __init__(self, cloud, account):
        self.cloud, self.account = cloud, account

    def __enter__(self): return self
    def __exit__(self, *_): pass
    def files(self): return SimpleNamespace(get=self.file_get,list=self.file_list)
    def permissions(self): return SimpleNamespace(get=self.perm_get,create=self.create,update=self.update)
    def about(self): return SimpleNamespace(get=lambda **_: self.request(lambda: dict(
        user={'emailAddress':self.account['email'],'permissionId':self.account['permission']},
        storageQuota={'limit':'1500','usage':'1000'})))

    @staticmethod
    def request(action):
        def execute(*, num_retries):
            assert num_retries == 0
            return copy.deepcopy(action())
        return SimpleNamespace(execute=execute)

    def file_get(self, *, fileId, **_):
        def action():
            row = copy.deepcopy(self.cloud.files[fileId])
            row['capabilities']['canAcceptOwnership'] = (self.account == NEW and fileId in self.cloud.pending)
            return row
        return self.request(action)

    def file_list(self, *, q, pageToken, **_):
        def action():
            parent = q.split("'")[1]
            values = [self.file_get(fileId=row['id']).execute(num_retries=0)
                      for row in self.cloud.files.values() if row['parents']==[parent]]
            if self.cloud.incomplete: return {'incompleteSearch':True}
            self.cloud.pages.append((parent,pageToken))
            at = int(pageToken or 0)
            return {'files':values[at:at+1], 'nextPageToken':str(at+1) if at+1<len(values) else ''}
        return self.request(action)

    def perm_get(self, *, fileId, permissionId, **_):
        def action():
            assert permissionId == NEW['permission']
            if fileId in self.cloud.pending:
                return dict(id=permissionId,type='user',role='writer',pendingOwner=True)
            if fileId in self.cloud.existing:
                return dict(id=permissionId,type='user',role='reader')
            raise http(404)
        return self.request(action)

    def create(self, **args): return self.request(lambda:self.write('create',args))
    def update(self, **args): return self.request(lambda:self.write('update',args))

    def write(self, verb, args):
        key, body = args['fileId'], args['body']
        self.cloud.writes.append((self.account,verb,args))
        if self.cloud.failure: raise self.cloud.failure
        if body['role']=='owner':
            assert self.account == NEW and args['transferOwnership'] and key in self.cloud.pending
            self.cloud.files[key]['owners'] = [{'permissionId':NEW['permission']}]
            self.cloud.pending.remove(key)
            if self.cloud.move: self.cloud.files[key]['parents'] = []
            return {'id':NEW['permission'],'type':'user','role':'owner'}
        assert self.account == OLD and body['role']=='writer' and body['pendingOwner']
        if verb=='create':
            assert body['emailAddress']==NEW['email'] and args['sendNotificationEmail']
        else: assert args['permissionId']==NEW['permission']
        self.cloud.pending.add(key)
        return {'id':NEW['permission'],'type':'user','role':'writer','pendingOwner':True}


class TransferTests(unittest.TestCase):
    def setUp(self):
        self.cloud = SimpleNamespace(files={
            ROOT:item(ROOT,mime=tool.FOLDER), CHILD:item(CHILD,ROOT,tool.FOLDER),
            FILE:item(FILE,CHILD), OTHER:item(OTHER,ROOT,owner=NEW | {'permission':'foreign'}),
            SHORT:item(SHORT,ROOT,tool.SHORTCUT)}, pending=set(),existing={CHILD},
            writes=[],pages=[],incomplete=False,failure=None,move=False)
        self.source,self.target = FakeDrive(self.cloud,OLD),FakeDrive(self.cloud,NEW)
        self.run = Mock();self.run.is_canceled.return_value=False

    def scan(self): return tool.scan(self.source,ROOT,OLD,NEW, {'limit':'1500','usage':'1000'}, self.run)
    def apply(self,operation,plan): return tool.apply(self.source,self.target,plan,OLD,NEW,operation,self.run)
    @staticmethod
    def statuses(plan): return {row['id']:row['status'] for row in plan['rows']}

    def test_round_trip_paginates_and_keeps_original_ids_and_parents(self):
        before = {key:row['parents'][:] for key,row in self.cloud.files.items()}
        plan = self.scan()
        self.assertIn((ROOT,'1'),self.cloud.pages)
        self.assertEqual(self.cloud.writes,[])
        self.assertEqual((plan['estimated_bytes'],plan['free_bytes']),(300,500))
        self.assertEqual(self.statuses(plan)[SHORT],'shortcut')
        self.assertEqual(self.statuses(plan)[OTHER],'foreign')
        invited = self.apply('invite',plan)
        self.assertEqual(self.statuses(invited)[FILE],'pending')
        self.assertEqual([(verb,args['fileId']) for _,verb,args in self.cloud.writes],
                         [('create',FILE),('update',CHILD),('create',ROOT)])
        for _account,_verb,args in self.cloud.writes:
            self.assertNotIn('moveToNewOwnersRoot',args)
        recovered=self.scan()
        self.assertEqual(self.statuses(recovered)[FILE],'pending')
        result=self.apply('accept',recovered)
        self.assertEqual([args['fileId'] for _,_,args in self.cloud.writes[3:]],[FILE,CHILD,ROOT])
        self.assertEqual({key:self.statuses(result)[key] for key in (ROOT,CHILD,FILE)},
                         dict.fromkeys((ROOT,CHILD,FILE),'transferred'))
        self.assertEqual({key:row['parents'] for key,row in self.cloud.files.items()},before)
        self.assertEqual(self.statuses(self.scan())[FILE],'transferred')
        self.apply('accept',result)
        self.assertEqual(len(self.cloud.writes),6)

    def test_incomplete_scan_or_unreadable_nested_folder_never_allows_writes(self):
        self.cloud.incomplete=True
        with self.assertRaisesRegex(ValueError,'不完整'):self.scan()
        self.cloud.incomplete=False
        self.cloud.files[CHILD]['capabilities']['canListChildren']=False
        with self.assertRaisesRegex(ValueError,'不能列出'):self.scan()
        self.assertFalse(self.cloud.writes)

    def test_foreign_folder_keeps_its_owner_but_old_account_children_are_transferred(self):
        self.cloud.files[CHILD]['owners'] = [{'permissionId':'foreign'}]
        plan = self.scan()
        self.assertEqual(self.statuses(plan)[CHILD],'foreign_folder')
        self.assertEqual(self.statuses(plan)[FILE],'ready')
        result = self.apply('accept',self.apply('invite',plan))
        self.assertEqual(self.statuses(result)[FILE],'transferred')
        self.assertEqual(self.statuses(result)[OTHER],'foreign')
        self.assertEqual(self.cloud.files[FILE]['parents'],[CHILD])
        self.assertFalse(any(write[2]['fileId'] in {OTHER,CHILD} for write in self.cloud.writes))

    def test_unreadable_foreign_subtree_holds_ancestors_but_not_other_branches(self):
        self.cloud.files[OTHER]['mimeType'] = tool.FOLDER
        self.cloud.files[OTHER]['capabilities']['canListChildren'] = False
        plan = self.scan()
        self.assertEqual(self.statuses(plan)[OTHER],'foreign_unreadable')
        preview = self.apply('invite',plan)
        self.assertEqual(self.statuses(preview)[ROOT],'deferred')
        result = self.apply('accept',preview)
        self.assertEqual(self.statuses(result)[FILE],'transferred')
        self.assertEqual(self.statuses(result)[CHILD],'transferred')
        self.assertFalse(any(write[2]['fileId'] in {OTHER,ROOT} for write in self.cloud.writes))

    def test_moved_descendants_not_written(self):
        plan=self.scan()
        self.cloud.files[CHILD]['parents']=['outsideFolder01']
        result=self.apply('invite',plan)
        self.assertEqual(self.statuses(result)[FILE],'changed')
        self.assertEqual(self.statuses(result)[CHILD],'changed')
        self.assertEqual([args['fileId'] for _,_,args in self.cloud.writes],[ROOT])

    def test_new_files_added_after_preview_are_not_invited(self):
        plan=self.scan()
        self.cloud.files['addedFile01']=item('addedFile01',CHILD)
        self.apply('invite',plan)
        self.assertEqual([args['fileId'] for _,_,args in self.cloud.writes],[FILE,CHILD,ROOT])

    def test_unexpected_parent_move_after_accept_is_not_green(self):
        plan=self.apply('invite',self.scan())
        self.cloud.move=True
        result=self.apply('accept',plan)
        self.assertEqual(self.statuses(result)[FILE],'moved')
        self.assertEqual(self.statuses(result)[ROOT],'deferred')
        self.assertEqual(self.statuses(result)[CHILD],'deferred')

    def test_unknown_network_write_stops_without_second_write(self):
        plan=self.scan()
        self.cloud.failure=TimeoutError('private response body')
        result=self.apply('invite',plan)
        self.assertEqual(len(self.cloud.writes),1)
        self.assertEqual(self.statuses(result)[FILE],'unknown')
        self.assertIn('未自动重发',result['stopped'])
        self.assertNotIn('private response',str(result))

    def test_quota_failure_stops_after_one_accept(self):
        plan=self.apply('invite',self.scan())
        self.cloud.failure=http(403,'storageQuotaExceeded')
        result=self.apply('accept',plan)
        self.assertEqual(len(self.cloud.writes),4)
        self.assertIn('存储空间不足',next(row['detail'] for row in result['rows'] if row['id']==FILE))
        self.assertTrue(result['stopped'])

    def test_cancel_prevents_remaining_mutations(self):
        plan=self.scan()
        self.run.is_canceled.side_effect=[False,True]
        result=self.apply('invite',plan)
        self.assertEqual(len(self.cloud.writes),1)
        self.assertIn('已停止',result['stopped'])

    def test_worker_refuses_same_identity_or_changes_since_preview(self):
        refs=dict(source_ref={'account_id':'one'},target_ref={'account_id':'two'})
        with patch.object(tool,'require_online'),patch.object(tool,'load_google_service', side_effect=[self.source,self.source]):
            with self.assertRaisesRegex(ValueError,'同一个'):tool.run_transfer(dict(refs,operation='scan',root=ROOT),self.run)
        plan=self.scan();plan['target']={'email':'other@gmail.com','permission':'other'}
        with patch.object(tool,'require_online'),patch.object(tool,'load_google_service', side_effect=[self.source,self.target]):
            with self.assertRaisesRegex(ValueError,'预览一致'):tool.run_transfer(dict(refs,operation='invite',plan=plan),self.run)
        self.assertFalse(self.cloud.writes)

    def test_refresh_error_identifies_which_account_before_any_drive_write(self):
        from model.GoogleAccounts import GoogleAccountRefreshError
        refs=dict(source_ref={'account_id':'one'},target_ref={'account_id':'two'})
        with patch.object(tool,'require_online'),patch.object(tool,'load_google_service',
                side_effect=[self.source,GoogleAccountRefreshError('请重新登录该账号。')]):
            with self.assertRaisesRegex(ValueError,'接收账号：请重新登录'):
                tool.run_transfer(dict(refs,operation='invite'),self.run)
        self.assertFalse(self.cloud.writes)

    def test_recipient_can_scan_and_accept_with_no_sender_credentials(self):
        self.cloud.pending.update((ROOT,CHILD,FILE))
        uninvited = 'ordinaryShared01'
        self.cloud.files[uninvited] = item(uninvited,CHILD)
        args = {'target_ref':{'account_id':'only-new'}, 'root':ROOT, 'expected_email':NEW['email']}
        with patch.object(tool,'require_online'), patch.object(tool,'load_google_service',return_value=self.target) as load:
            plan = tool.run_transfer({**args,'operation':'receive_scan'},self.run)
            self.assertIsNone(plan['source'])
            self.assertEqual(self.statuses(plan)[uninvited],'not_invited')
            self.assertEqual(self.cloud.writes,[])
            result = tool.run_transfer({**args,'operation':'accept','plan':plan},self.run)
        self.assertEqual(load.call_count,2)
        self.assertTrue(all(call.args == (args['target_ref'],) for call in load.call_args_list))
        self.assertEqual([args['fileId'] for _,_,args in self.cloud.writes],[FILE,CHILD,ROOT])
        self.assertTrue(all(account == NEW for account,_,_ in self.cloud.writes))
        self.assertEqual(self.statuses(result)[uninvited],'not_invited')
        self.assertEqual(self.statuses(result)[ROOT],'transferred')

    def test_old_preview_can_be_accepted_without_attempting_to_open_old_credentials(self):
        self.cloud.pending.update((ROOT,CHILD,FILE))
        plan = self.scan()
        args = {'source_ref':{'account_id':'revoked'},'target_ref':{'account_id':'new'},'root':ROOT,
                'expected_email':NEW['email'],'operation':'accept','plan':plan}
        with patch.object(tool,'require_online'), patch.object(tool,'load_google_service',return_value=self.target) as load:
            result = tool.run_transfer(args,self.run)
        load.assert_called_once_with(args['target_ref'])
        self.assertEqual(self.statuses(result)[ROOT],'transferred')

    def test_recipient_mismatches_cannot_write_and_moved_branch_or_revoked_invite_is_skipped(self):
        self.cloud.pending.update((ROOT,CHILD,FILE))
        args = {'target_ref':{'account_id':'new'}, 'root':ROOT, 'expected_email':NEW['email']}
        with patch.object(tool,'require_online'), patch.object(tool,'load_google_service',return_value=self.target):
            plan = tool.run_transfer({**args,'operation':'receive_scan'},self.run)
            with self.assertRaisesRegex(ValueError,'所选接收账号不同'):
                tool.run_transfer({**args,'expected_email':OLD['email'],'operation':'accept','plan':plan},self.run)
            with self.assertRaisesRegex(ValueError,'目录与预览不符'):
                tool.run_transfer({**args,'root':'anotherRoot01','operation':'accept','plan':plan},self.run)
            self.cloud.files[CHILD]['parents'] = ['outsideRoot01']
            self.cloud.pending.remove(FILE)
            result = tool.run_transfer({**args,'operation':'accept','plan':plan},self.run)
        self.assertFalse(self.cloud.writes)
        self.assertEqual(self.statuses(result)[FILE],'changed')
        self.assertEqual(self.statuses(result)[ROOT],'deferred')

    def test_recipient_can_accept_visible_folder_even_when_children_unreadable(self):
        self.cloud.pending.add(ROOT)
        self.cloud.files[ROOT]['capabilities']['canListChildren'] = False
        plan = tool.scan(self.target,ROOT,None,NEW,{},self.run)
        self.assertIn('不能列出',plan['rows'][0]['detail'])
        self.assertEqual(self.cloud.pages,[])
        result = tool.apply(self.target,self.target,plan,None,NEW,'accept',self.run)
        self.assertEqual(self.statuses(result)[ROOT],'transferred')
        self.assertEqual([args['fileId'] for _,_,args in self.cloud.writes],[ROOT])

    def test_recipient_will_not_accept_an_invitation_cancelled_after_preview(self):
        self.cloud.pending.add(FILE)
        plan = tool.scan(self.target,ROOT,None,NEW,{},self.run)
        self.cloud.pending.remove(FILE)
        result = tool.apply(self.target,self.target,plan,None,NEW,'accept',self.run)
        self.assertFalse(self.cloud.writes)
        self.assertIn('不再显示',next(row['detail'] for row in result['rows'] if row['id']==FILE))

    def test_recipient_cannot_see_folder_offers_official_pending_invite_lookup(self):
        with patch.object(self.target, 'file_get', side_effect=http(404)):
            with self.assertRaisesRegex(ValueError,'pendingowner:me'):
                tool.scan(self.target,ROOT,None,NEW,{},self.run)
        self.assertFalse(self.cloud.writes)

    def test_folder_url_rejects_non_drive_and_root_alias(self):
        self.assertEqual(tool.folder_id('https://drive.google.com/drive/u/3/folders/'+ROOT+'?usp=sharing'),ROOT)
        for value in ('root','https://drive.google.com.example/drive/folders/'+ROOT,
                      'https://drive.google.com/file/d/'+ROOT):
            with self.assertRaises(ValueError):tool.folder_id(value)

    def test_pinned_sdk_builds_the_documented_requests_without_transport(self):
        # The fake backend above tests behavior; also check actual client method
        # names, query keys and bodies against the shipped Drive discovery schema.
        from urllib.parse import parse_qs, urlsplit
        from google.auth.credentials import AnonymousCredentials
        transport = Mock(credentials=AnonymousCredentials())
        drive = build('drive','v3',http=transport,cache_discovery=False,static_discovery=True)
        invite = drive.permissions().create(fileId=FILE, supportsAllDrives=True, sendNotificationEmail=True,
            body={'type':'user','role':'writer','pendingOwner':True,'emailAddress':NEW['email']}, fields=tool.PERMISSION)
        accept = drive.permissions().update(fileId=FILE, permissionId=NEW['permission'], supportsAllDrives=True,
            transferOwnership=True, body={'role':'owner'}, fields=tool.PERMISSION)
        self.assertEqual((invite.method,accept.method),('POST','PATCH'))
        self.assertTrue(json.loads(invite.body)['pendingOwner'])
        self.assertEqual(json.loads(accept.body),{'role':'owner'})
        self.assertEqual(parse_qs(urlsplit(accept.uri).query)['transferOwnership'],['true'])
        self.assertNotIn('moveToNewOwnersRoot',invite.uri)
        transport.request.assert_not_called()


class OwnershipUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app=QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def make_window(self):
        context = Mock()
        context.google_account_choices.return_value = [
            {'id':'source01','email':OLD['email'],'ready':True},{'id':'target01','email':NEW['email'],'ready':True},
            {'id':'spare000','email':'spare@gmail.com','ready':True},
        ]
        context.google_account_defaults.return_value = {}
        context.prepare_google_account.side_effect=lambda purpose, account_id:dict(purpose=purpose, account_id=account_id)
        window=OwnershipDialog(context)
        self.addCleanup(window.close)
        window.refresh_accounts()
        window.root.setText(ROOT)
        return window,context

    def test_inline_picker_and_explicit_recipient_consent(self):
        context=Mock();plugin=GoogleDriveBrowserPlugin();plugin.register(context)
        declared=[call.args[0] for call in context.register_google_authorization.call_args_list]
        self.assertEqual([v.purpose_id for v in declared[:4]],[tool.PURPOSE,'folder_clone','revoke_shares','inspect_shares'])
        self.assertTrue(declared[0].select_in_plugin)
        window,context=self.make_window()
        self.assertFalse(window.scan.isEnabled())
        self.assertFalse(window.accept.isEnabled())
        window.source_account.setCurrentIndex(window.source_account.findData('source01'))
        window.target_account.setCurrentIndex(window.target_account.findData('target01'))
        self.assertTrue(window.scan.isEnabled())
        window.bindings=window._bindings()
        window.completed(dict(root=ROOT,source=OLD,target=NEW,rows=[dict(id=FILE,name=FILE,status='pending')],
                              free_bytes=None,estimated_bytes=0))
        window.update_buttons()
        self.assertTrue(window.accept.isEnabled())
        with patch.object(QtWidgets.QMessageBox,'exec',return_value=QtWidgets.QMessageBox.StandardButton.Cancel):
            window.start_accept()
        context.submit_background_task.assert_not_called()
        with patch.object(QtWidgets.QMessageBox,'exec',return_value=QtWidgets.QMessageBox.StandardButton.Yes):
            window.start_accept()
        args=context.submit_background_task.call_args.kwargs
        self.assertEqual(args['payload']['operation'],'accept')
        self.assertNotIn('source_ref',args['payload'])
        self.assertEqual(args['payload']['target_ref']['account_id'],'target01')
        self.assertEqual(args['payload']['expected_email'],NEW['email'])
        self.assertFalse(args['retryable'])
        self.assertFalse(window.accept.isEnabled())
        self.assertFalse(window.source_account.isEnabled())
        context.open_google_authorization.assert_not_called()

    def test_switching_account_invalidates_preview_and_same_account_blocks_scan(self):
        window,context=self.make_window()
        window.source_account.setCurrentIndex(window.source_account.findData('source01'))
        window.target_account.setCurrentIndex(window.target_account.findData('target01'))
        window.bindings=window._bindings()
        window.completed(dict(root=ROOT,source=OLD,target=NEW,rows=[dict(id=FILE,name=FILE,status='ready')],
                              free_bytes=None,estimated_bytes=0))
        window.update_buttons()
        self.assertTrue(window.invite.isEnabled())
        window.target_account.setCurrentIndex(window.target_account.findData('source01'))
        self.assertIsNone(window.plan)
        self.assertFalse(window.invite.isEnabled())
        self.assertFalse(window.scan.isEnabled())
        self.assertIn('必须不同',window.status.text())
        context.submit_background_task.assert_not_called()

    def test_receiver_ui_with_only_new_account_can_preview_and_confirm(self):
        window, context = self.make_window()
        context.google_account_choices.return_value = [{'id':'target01','email':NEW['email'],'ready':True}]
        window.refresh_accounts()
        window.target_account.setCurrentIndex(window.target_account.findData('target01'))
        self.assertFalse(window.scan.isEnabled())
        self.assertFalse(window.accept.isEnabled())
        self.assertTrue(window.receive_scan.isEnabled())
        window.receive_scan.click()
        request = context.submit_background_task.call_args.kwargs['payload']
        self.assertNotIn('source_ref',request)
        self.assertEqual(request['operation'],'receive_scan')
        window.completed(dict(root=ROOT,source=None,target=NEW,rows=[dict(id=FILE,name=FILE,status='pending')],
                              free_bytes=None,estimated_bytes=0))
        window._task_finished()
        self.assertTrue(window.accept.isEnabled())
        with patch.object(QtWidgets.QMessageBox,'exec',return_value=QtWidgets.QMessageBox.StandardButton.Yes):
            window.accept.click()
        request = context.submit_background_task.call_args.kwargs['payload']
        self.assertNotIn('source_ref',request)
        self.assertEqual(request['target_ref']['account_id'],'target01')
        self.assertEqual(request['operation'],'accept')
        self.assertTrue(all(call.kwargs['account_id']=='target01' for call in context.prepare_google_account.call_args_list))

    def test_sender_result_refreshes_actions_after_background_handle_is_released(self):
        window, context = self.make_window()
        window.source_account.setCurrentIndex(window.source_account.findData('source01'))
        window.target_account.setCurrentIndex(window.target_account.findData('target01'))
        window.start_scan()
        finish = context.submit_background_task.return_value.finished.connect.call_args.args[0]
        finish()
        result = dict(root=ROOT, source=OLD, target=NEW, free_bytes=None, estimated_bytes=0,
                      rows=[dict(id=f'file{i}', name=f'file{i}', status='ready') for i in range(79)])
        window.completed(result)
        self.assertTrue(window.invite.isEnabled())
        self.assertFalse(window.accept.isEnabled())
        self.assertIn('批量发起', window.status.text())
        with patch.object(QtWidgets.QMessageBox, 'exec', return_value=QtWidgets.QMessageBox.StandardButton.Yes):
            window.invite.click()
        self.assertEqual(context.submit_background_task.call_args.kwargs['payload']['operation'], 'invite')

    def test_receiver_result_recovers_when_finished_signal_is_missing(self):
        window, context = self.make_window()
        window.source_account.setCurrentIndex(window.source_account.findData('source01'))
        window.target_account.setCurrentIndex(window.target_account.findData('target01'))
        window.start_receive_scan()
        handle = context.submit_background_task.return_value
        window.completed(dict(root=ROOT, source=None, target=NEW, free_bytes=None, estimated_bytes=0,
                              rows=[dict(id=FILE, name=FILE, status='not_invited')]))
        handle.isSettled.return_value = True
        window.stop()
        handle.requestInterruption.assert_not_called()
        self.assertIsNone(window.handle)
        self.assertTrue(window.scan.isEnabled())
        self.assertFalse(window.invite.isEnabled())
        self.assertFalse(window.accept.isEnabled())
        self.assertIn('扫描可发起项目', window.status.text())

    def test_real_background_signals_unlock_on_success_and_queued_cancel(self):
        import time
        from model.BackgroundTasks import BackgroundTaskManager

        window, context = self.make_window()
        window.source_account.setCurrentIndex(window.source_account.findData('source01'))
        window.target_account.setCurrentIndex(window.target_account.findData('target01'))
        manager = BackgroundTaskManager(logger=lambda *_: None)
        self.addCleanup(manager.shutdown)
        result = dict(root=ROOT, source=OLD, target=NEW, free_bytes=None, estimated_bytes=0,
                      rows=[dict(id=FILE, name=FILE, status='ready')])

        def submit(**kwargs):
            return manager.submit(owner='google_drive_browser', **{**kwargs, 'runner': lambda *_: result})

        context.submit_background_task.side_effect = submit
        window.start_scan()
        deadline = time.monotonic() + 5
        while (manager.is_busy() or not window.invite.isEnabled()) and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(.005)
        try:
            self.assertIsNone(window.handle)
            self.assertTrue(window.invite.isEnabled())
            self.assertFalse(window.task_watch.isActive())
            window.start_scan()
            window.stop()
            self.assertIsNone(window.handle)
            self.assertTrue(window.scan.isEnabled())
            self.assertFalse(window.invite.isEnabled())
            self.assertIn('已取消', window.status.text())
            self.assertNotIn('等待当前', window.status.text())
        finally:
            manager.cancel_all()
            deadline = time.monotonic() + 5
            while manager.is_busy() and time.monotonic() < deadline:
                self.app.processEvents()
                time.sleep(.005)

    def test_account_manager_refreshes_picker_from_signal(self):
        from qt_compat import QtCore
        class Page(QtCore.QObject):
            accounts_changed = QtCore.pyqtSignal()
        window,context=self.make_window()
        page=Page(window);context.open_google_authorization.return_value=page
        window.open_accounts()
        context.open_google_authorization.assert_called_once_with(tool.PURPOSE,parent=window,account_id=None)
        self.assertEqual(window.source_account.findData('newLogin'),-1)
        context.google_account_choices.return_value.append({'id':'newLogin','email':'fresh@gmail.com','ready':False})
        page.accounts_changed.emit()
        self.assertGreater(window.source_account.findData('newLogin'),0)

    def test_opening_transfer_prefills_saved_defaults_without_overwriting_explicit_selection(self):
        window, context = self.make_window()
        context.google_account_defaults.return_value = {'source':'source01','target':'target01'}
        window.refresh_accounts()
        self.assertEqual(window.source_account.currentData(),'source01')
        self.assertEqual(window.target_account.currentData(),'target01')
        window.source_account.setCurrentIndex(window.source_account.findData('spare000'))
        window.refresh_accounts()
        self.assertEqual(window.source_account.currentData(),'spare000')

    def test_pending_account_can_be_selected_and_authorized_without_leaving_transfer(self):
        from tempfile import TemporaryDirectory
        import time
        from qt_compat import QtCore
        from app_plugins.host import PluginContext
        from model.AppDataStorage import ApplicationStorage
        from model.BackgroundTasks import BackgroundTaskManager
        from model.GoogleAccounts import GoogleAccountManager, SCOPES
        from model.GoogleAuthorizationRegistry import GoogleAuthorization, GoogleAuthorizationRegistry
        from test_google_accounts import CLIENT, IDENTITY, token
        with TemporaryDirectory() as tmp:
            storage = ApplicationStorage(tmp)
            registry = GoogleAuthorizationRegistry()
            plugin = GoogleDriveBrowserPlugin.plugin_id
            registry.register(plugin,GoogleAuthorization(tool.PURPOSE,'网盘批量转移所有权','drive','v3',
                                                         (SCOPES['drive'],),select_in_plugin=True))
            manager = GoogleAccountManager(storage,registry=registry)
            client = manager.add_client(CLIENT,'Fixture')
            identity = {**IDENTITY,'email':OLD['email']}
            source = manager.save_login(client,identity,token(('sheets',)))
            target = manager.save_login(client,{**IDENTITY,'email':NEW['email'],'sub':'recipient'},token(('drive',)))
            tasks = BackgroundTaskManager(logger=lambda *_:None)
            host = SimpleNamespace(data_storage=storage,google_authorizations=registry,
                                   is_enabled=lambda key:key == plugin,background_tasks=tasks)
            window = OwnershipDialog(PluginContext(host,plugin))
            payloads = []
            def authorize(payload,_run,*,publish_url):
                payloads.append(payload)
                account = manager.save_login(client,identity,token(),expected_account_id=payload['expected_account_id'])
                return {'account_id':account}
            try:
                window.show()
                window.root.setText(ROOT)
                window.source_account.setCurrentIndex(window.source_account.findData(source))
                window.target_account.setCurrentIndex(window.target_account.findData(target))
                self.assertIn('待授权',window.source_account.currentText())
                self.assertFalse(window.scan.isEnabled())
                window.start_scan()
                self.assertEqual(tasks.records(),[])
                self.assertIn('发起账号尚未授权',window.status.text())
                with patch('PYUI.google_accounts_pyui.authorize',new=authorize):
                    window.account_controls[0][1].click()
                    page = window.authorization_page
                    self.app.processEvents()
                    self.assertTrue(page.setup_box.isVisible())
                    self.assertFalse(page.isVisible())
                    self.assertIn(OLD['email'],page.setup_tip.text())
                    permission = page.permissions[SCOPES['drive']]
                    self.assertTrue(permission.isChecked())
                    self.assertFalse(permission.isEnabled())
                    page.continue_button.click()
                    deadline = time.monotonic() + 5
                    while page.handle is not None and time.monotonic() < deadline:
                        self.app.processEvents()
                        time.sleep(.005)
                self.assertIsNone(page.handle)
                self.assertEqual(tasks.records()[0]['status'],'succeeded')
                self.assertEqual(payloads[0]['expected_account_id'],source)
                self.assertEqual(set(payloads[0]['scopes']),{SCOPES['sheets'],SCOPES['drive']})
                self.assertEqual(window.source_account.currentData(),source)
                self.assertEqual(window.target_account.currentData(),target)
                self.assertNotIn('待授权',window.source_account.currentText())
                self.assertTrue(window.scan.isEnabled())
                self.assertIn('授权成功',window.status.text())
                self.assertEqual(manager.snapshot()['bindings'],{})
            finally:
                tasks.cancel_all()
                deadline = time.monotonic() + 5
                while tasks.is_busy() and time.monotonic() < deadline:
                    self.app.processEvents()
                    time.sleep(.005)
                tasks.shutdown()
                window.deleteLater(); tasks.deleteLater()
                self.app.sendPostedEvents(None,QtCore.QEvent.Type.DeferredDelete)
