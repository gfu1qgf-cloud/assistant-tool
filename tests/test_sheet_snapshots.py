import copy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

from app_plugins.builtin.google_drive_browser import sheet_snapshots as shots
from model.AppDataStorage import ApplicationStorage
from model.node_workflow.code_node import signature
from model.node_workflow.graph import NodeRegistry, empty_graph, new_node, register_core
from model.node_workflow.preview import run_preview
from model.node_workflow.python_values import PythonValue
from model.node_workflow.tasks import prepare_job


OWNER='google_drive_browser'
BOOK='testspreadsheet01001'
READ=dict(authorization_id=OWNER+'.node_sheets_read',account_id='test-account')


def capture_with_mock():
    api=MagicMock()
    conn=MagicMock()
    conn.__enter__.return_value=api
    sheets=api.spreadsheets.return_value
    sheets.get.return_value.execute.return_value={'spreadsheetId':BOOK,'sheets':[
        {'properties':{'sheetId':5,'title':'审核','sheetType':'GRID'}},
        {'properties':{'sheetId':8,'title':'数量','sheetType':'GRID'}}]}
    get=sheets.values.return_value.batchGet
    get.return_value.execute.return_value={'spreadsheetId':BOOK,'valueRanges':[
        {'range':"'审核'!B2:D4",'values':[['真实占位',False,0],['待审核']]},
        {'range':"'数量'!A1",'values':[[3]]}]}
    payload=dict(resource=BOOK,google=READ,view='UNFORMATTED_VALUE',
                 areas=[{'sheet':'审核','area':'B2:D4'},{'sheet':'数量','area':'A1'}])
    return conn,sheets,get,payload


class SnapshotTests(unittest.TestCase):
    def capture(self):
        connection,_sheets,get,payload=capture_with_mock()
        with patch.object(shots,'load_google_service',return_value=connection) as service:
            snapshot=shots.capture(payload,Mock())
        service.assert_called_once_with(READ)
        get.assert_called_once_with(spreadsheetId=BOOK,ranges=["'审核'!B2:D4","'数量'!A1"],
                                   valueRenderOption='UNFORMATTED_VALUE',majorDimension='ROWS')
        return snapshot

    def test_capture_once_for_multiple_regions_and_diff_typed_values(self):
        old=self.capture()
        self.assertEqual(old['areas'][0]['values'],[['真实占位',False,0],['待审核',None,None],[None,None,None]])
        self.assertEqual(old['areas'][0]['sheet_id'],5)
        new=copy.deepcopy(old)
        new['areas'][0]['values'][0][1]=0
        self.assertEqual(shots.changes(old,new),1)
        self.assertNotEqual(shots.fingerprint(old['areas']),shots.fingerprint(new['areas']))
        new['areas'][1]['sheet_id']=505
        self.assertIsNone(shots.changes(old,new))

    def test_unexpected_range_keeps_old_snapshot(self):
        connection,_sheets,get,payload=capture_with_mock()
        get.return_value.execute.return_value['valueRanges'][0]['range']='审核!A1:C3'
        with patch.object(shots,'load_google_service',return_value=connection), self.assertRaisesRegex(ValueError,'不一致'):
            shots.capture(payload,Mock())

    def test_capture_optionally_records_version_from_explicit_same_account(self):
        connection,_sheets,_get,payload=capture_with_mock()
        drive=MagicMock()
        drive.__enter__.return_value.files.return_value.get.return_value.execute.return_value={'id':BOOK,'version':'390'}
        payload['version_google']={'authorization_id':OWNER+'.node_drive_read','account_id':READ['account_id']}
        with patch.object(shots,'load_google_service',side_effect=[drive,connection]):
            self.assertEqual(shots.capture(payload,Mock())['drive_version'],'390')
        payload['version_google']['account_id']='different'
        with patch.object(shots,'load_google_service') as loader, self.assertRaisesRegex(ValueError,'同一个'):
            shots.capture(payload,Mock())
        loader.assert_not_called()

    def test_lock_save_and_reopen_never_replace_a_node_snapshot(self):
        captured=self.capture()
        with TemporaryDirectory() as location:
            directory=ApplicationStorage(Path(location)).for_plugin(OWNER).directory('snapshots')
            store=shots.SnapshotStore(directory)
            key=store.add(captured)
            self.assertFalse(directory.path.exists())
            changed=copy.deepcopy(captured)
            changed['areas'][0]['values'][0][0]='新样例'
            new=store.add(changed)
            self.assertNotEqual(key,new)
            self.assertEqual(store.read(key)['areas'][0]['values'][0][0],'真实占位')
            store.save(key)
            self.assertNotIn('真实占位'.encode(),(directory.path/(key+'.snapshot')).read_bytes())
            reopened=shots.SnapshotStore(directory)
            self.assertEqual(reopened.read(key),captured)
            self.assertEqual(reopened.keys(),[key])

    def test_lex_previews_the_pinned_snapshot_and_plan_never_opens_google(self):
        captured=self.capture()
        registry=NodeRegistry()
        register_core(registry)
        with TemporaryDirectory() as location:
            storage=ApplicationStorage(Path(location)).for_plugin(OWNER).directory('snapshots')
            store=shots.SnapshotStore(storage)
            key=store.add(captured)
            context=SimpleNamespace(register_node=lambda d:registry.register(OWNER,d))
            shots.register_nodes(context,store,OWNER)
            source=new_node(registry.definitions[OWNER+'.sheets_snapshot'])
            source['params']['snapshot']=key
            root=new_node(registry.definitions['core.lex'])
            root['params'].update(code='def main(inputs, ctx):\n    return {"value": inputs.matrix.value[0][0]}\n',
                inputs=[dict(id='in_matrix',name='matrix',title='快照二维值',type='data',required=True,default=None)])
            root['params']['approved']=signature(root['params'])
            graph=empty_graph()
            graph.update(nodes=[source,root],output_node=root['id'],connections=[[source['id'],'data',root['id'],'in_matrix']])
            worker=SimpleNamespace(task=None,check_canceled=Mock(),report=Mock())
            with patch.object(shots,'load_google_service') as loader:
                payload,_=prepare_job(graph,registry,None,None,root_id=root['id'])
                result=run_preview({**payload,'preview_node':root['id']},worker,registry=registry)
                self.assertIn('真实占位',result['text'])
                area=shots.prepare_local(store,None,source['params'],None)['area']
                outputs=shots.plan_preview(dict(snapshot=PythonValue.capture(area),rows=[[0,False]]),
                    dict(row=2,column=2,mode='insert'),worker)
                self.assertEqual(outputs['data'].value['inserted_rows'],1)
                self.assertFalse(outputs['data'].value['write_performed'])
                self.assertEqual(outputs['preview'].value[1],[None,0,False])
                self.assertEqual(outputs['data'].value['changes'][0]['cell'],'C3')
                self.assertEqual(store.read(key)['areas'][0]['values'][1][0],'待审核')
            loader.assert_not_called()


class SnapshotDialogTests(unittest.TestCase):
    def test_opening_window_never_reads_google_and_display_updates_current_version(self):
        from qt_compat import QtWidgets
        from app_plugins.builtin.google_drive_browser.snapshot_ui import SnapshotDialog
        app=QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        with TemporaryDirectory() as location:
            store=shots.SnapshotStore(ApplicationStorage(Path(location)).for_plugin(OWNER).directory('snapshots'))
            handler=Mock()
            handler.google_account_choices.return_value=[]
            dialog=SnapshotDialog(handler,store)
            try:
                with patch.object(shots,'load_google_service') as loader:
                    dialog.show()
                    app.processEvents()
                    handler.prepare_google_account.assert_not_called()
                    handler.submit_background_task.assert_not_called()
                    loader.assert_not_called()
                connection,_sheets,_get,payload=capture_with_mock()
                with patch.object(shots,'load_google_service',return_value=connection):
                    sample=shots.capture(payload,Mock())
                dialog.on_capture(sample)
                self.assertEqual(dialog.table.item(0,0).text(),'真实占位')
                self.assertIn('指纹',dialog.status.text())
            finally:
                dialog.close()
