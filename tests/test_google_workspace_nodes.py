import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, MagicMock, patch

from googleapiclient.discovery import build as google_build
from qt_compat import QtCore, QtWidgets

from app_plugins.builtin.google_drive_browser import google_node_ops as ops, google_nodes as nodes
from model.node_workflow.graph import NodeRegistry, empty_graph, new_node, register_core
from model.node_workflow.preview import run_data_workflow
from model.node_workflow.python_values import PythonValue
from model.node_workflow.tasks import prepare_job

DRIVE, PARENT, SHEET, DOC = 'ownedFile0001','myResource001','spreadsheet001','documentTest01'
ACCOUNT = 'selected-test-account'


def spec(service,operation):
    return next(s for s in nodes.SPECS if s.service==service and s.op==operation)


def respond(method, response):
    method.return_value.execute.return_value = response


def doc_tabs(*ids):
    return {'documentId':DOC,'title':'检查文档','revisionId':'rev-1','tabs':[
        {'tabProperties':{'tabId':tab,'title':tab},'documentTab':{'body':{'content':[
            {'paragraph':{'elements':[{'textRun':{'content':'你好，{任务}\n'}}]}}]}}} for tab in ids]}


class GoogleOperationsTests(unittest.TestCase):
    def setUp(self):
        self.run, self.api = Mock(), MagicMock()

    def test_drive_folder_list_and_create_take_only_explicit_parent(self):
        files = self.api.files.return_value
        respond(files.get,{'id':PARENT,'mimeType':ops.FOLDER,'capabilities':{
            'canAddChildren':True,'canListChildren':True}})
        respond(files.list,{'files':[{'id':DRIVE,'name':'片段'}],'nextPageToken':'page-2'})
        found = ops.drive_op(self.api,'list',{},dict(resource=PARENT,limit=20),self.run)
        self.assertEqual(found['page'],'page-2')
        self.assertEqual(found['data'].value,[{'id':DRIVE,'name':'片段'}])
        self.assertEqual(files.list.call_args.kwargs['q'],f"'{PARENT}' in parents and trashed = false")
        respond(files.create,{'id':DRIVE,'name':'新增','mimeType':ops.FOLDER,'parents':[PARENT]})
        result = ops.drive_op(self.api,'mkdir',{},dict(resource='root',name='新增'),self.run)
        self.assertEqual(result['id'],DRIVE)
        self.assertEqual(files.create.call_args.kwargs['body']['parents'],[PARENT])
        files.create.return_value.execute.assert_called_once_with(num_retries=0)

    def test_drive_rename_is_narrow_and_delete_is_trash_only_for_owned_file(self):
        files = self.api.files.return_value
        info = {'id':DRIVE,'name':'旧名','mimeType':'video/mp4','ownedByMe':True,
                'capabilities':{'canRename':True,'canTrash':True}}
        respond(files.get,info)
        respond(files.update,{**info,'name':'新名'})
        ops.drive_op(self.api,'rename',{'resource':f'https://drive.google.com/file/d/{DRIVE}/view'},
                     dict(name='新名'),self.run)
        self.assertEqual(files.update.call_args.kwargs['body'],{'name':'新名'})
        respond(files.update,{**info,'trashed':True})
        ops.drive_op(self.api,'trash',{},dict(resource=DRIVE),self.run)
        self.assertEqual(files.update.call_args.kwargs['body'],{'trashed':True})
        for changes in ({'ownedByMe':False},{'mimeType':ops.FOLDER},{'driveId':'sharedDrive'}):
            with self.subTest(changes=changes):
                respond(files.get,{**info,**changes})
                with self.assertRaisesRegex(ValueError,'拥有的普通文件'):
                    ops.drive_op(self.api,'trash',{},dict(resource=DRIVE),self.run)
        self.assertEqual(files.update.call_count,2)
        files.delete.assert_not_called()

    def test_sheets_bounded_ranges_literal_write_and_non_structural_clear(self):
        base = {'resource':SHEET,'sheet':"今日'任务",'area':'B4:C5','rows':'[["=1+2","done"]]'}
        values = self.api.spreadsheets.return_value.values.return_value
        respond(values.get,{'values':[['任务01','完成'],['任务02','待审核']]})
        exact = ops.sheets_op(self.api,'find',{},dict(base,column=1,needle='任务02'),self.run)
        self.assertEqual(exact['data'].value,[{'row':5,'values':['任务02','待审核']}])
        respond(values.update,{'updatedRange':"'今日''任务'!B4:C4",'updatedRows':1,'updatedCells':2})
        ops.sheets_op(self.api,'update',{},base,self.run)
        payload = values.update.call_args.kwargs
        self.assertEqual(payload['range'],"'今日''任务'!B4:C5")
        self.assertEqual(payload['valueInputOption'],'RAW')
        self.assertEqual(payload['body']['values'],[['=1+2','done']])
        with self.assertRaisesRegex(ValueError,'二维数据'):
            ops.sheets_op(self.api,'update',{'rows':PythonValue.capture([['A','B','C']])},base,self.run)
        for bad in ('A:A','A1:B','A1!B5','D10:A12','A1:Z2000'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ops.sheets_op(self.api,'clear',{},dict(base,area=bad),self.run)
        values.clear.assert_not_called()
        respond(values.clear,{'clearedRange':"'今日''任务'!B4:C5"})
        ops.sheets_op(self.api,'clear',{},base,self.run)
        self.assertEqual(values.clear.call_args.kwargs['body'],{})
        self.api.spreadsheets.return_value.batchUpdate.assert_not_called()

    def test_append_writes_after_formulas_within_selected_blank_rows_or_refuses(self):
        base = {'resource':SHEET,'sheet':'任务','area':'B4:C6','rows':'[["新行"]]'}
        values = self.api.spreadsheets.return_value.values.return_value
        respond(values.get,{'values':[[],['="显示为空也有公式"']]})
        respond(values.update,{'updatedRange':"'任务'!B6:B6"})
        ops.sheets_op(self.api,'append',{},base,self.run)
        self.assertEqual(values.get.call_args.kwargs['valueRenderOption'],'FORMULA')
        self.assertEqual(values.update.call_args.kwargs['range'],"'任务'!B6:B6")
        respond(values.get,{'values':[[],[],['最后一行']]})
        with self.assertRaisesRegex(ValueError,'没有足够空白行'):
            ops.sheets_op(self.api,'append',{},base,self.run)
        values.update.assert_called_once()
        values.append.assert_not_called()

    def test_locate_rows_and_columns_reports_absolute_coordinates_and_keeps_zero(self):
        values = self.api.spreadsheets.return_value.values.return_value
        base = dict(resource=SHEET,sheet="审'核",area='C5:F8',axis='ROWS',match='first')
        respond(values.get,{'values':[[],[0],[False],['=""']]})
        lookup = lambda **kwargs:ops.sheets_op(self.api,'locate',{},dict(base,**kwargs),self.run)
        first=lookup()
        self.assertEqual((first['found'],first['index'],first['row'],first['column'],first['location']),
                         (True,6,6,3,'C6:F6'))
        self.assertEqual(first['data'].value['values'],[0])
        self.assertEqual(lookup(match='last')['row'],8)
        self.assertEqual(lookup(match='blank')['row'],5)
        respond(values.get,{'values':[[' '],[],[False]]})
        column=lookup(axis='COLUMNS')
        self.assertEqual((column['index'],column['location']),(5,'E5:E8'))
        self.assertEqual(values.get.call_args.kwargs,{'spreadsheetId':SHEET,'range':"'审''核'!C5:F8",
            'majorDimension':'COLUMNS','valueRenderOption':'FORMULA'})
        respond(values.get,{})
        self.assertEqual((lookup()['found'],lookup()['row']),(False,0))
        self.assertEqual(lookup(match='blank')['row'],5)
        self.api.spreadsheets.return_value.batchUpdate.assert_not_called()

    def test_search_returns_all_matching_rows_with_absolute_positions_and_full_values(self):
        values=self.api.spreadsheets.return_value.values.return_value
        base=dict(resource=SHEET,sheet="审'核",area='C5:F8',axis='rows',match='contains',
                  needle='unused',case='ignore',within=2,view='FORMATTED_VALUE')
        respond(values.get,{'values':[['待审并不是这列','done'],['甲','待审核',True],[],
                                       ['乙','还没待审核完',0,'链接']]})
        found=ops.sheets_op(self.api,'search',{'needle':'待审核'},base,self.run)
        self.assertEqual(found['indices'],[6,8])
        self.assertEqual(found['ranges'],['C6:F6','C8:F8'])
        self.assertEqual((found['found'],found['first_index'],found['count']),(True,6,2))
        self.assertEqual(found['values'],[['甲','待审核',True,None],['乙','还没待审核完',0,'链接']])
        self.assertEqual([entry['cells'] for entry in found['data'].value],[['D6'],['D8']])
        values.get.assert_called_once_with(spreadsheetId=SHEET,range="'审''核'!C5:F8",
                                           majorDimension='ROWS',valueRenderOption='FORMATTED_VALUE')
        with self.assertRaisesRegex(ValueError,'超出'):
            ops.sheets_op(self.api,'search',{},dict(base,within=5),self.run)
        values.get.assert_called_once()

    def test_search_columns_supports_case_prefix_suffix_and_true_blank_cells(self):
        values=self.api.spreadsheets.return_value.values.return_value
        base=dict(resource=SHEET,sheet='审核',area='Z10:AC13',axis='columns',match='prefix',
                  needle='ab',case='ignore',within=2,view='UNFORMATTED_VALUE')
        respond(values.get,{'values':[['标题',None,False,0],['ABC',None,'about','xxAB']]})
        find=lambda **changes:ops.sheets_op(self.api,'search',{},dict(base,**changes),self.run)
        found=find()
        self.assertEqual(found['indices'],[26,28])
        self.assertEqual(found['ranges'],['Z10:Z13','AB10:AB13'])
        self.assertEqual(found['values'],[['标题','ABC',None,None],[False,'about',None,None]])
        self.assertEqual(find(case='sensitive')['indices'],[28])
        self.assertEqual(find(match='suffix')['indices'],[29])
        self.assertEqual(find(match='exact',needle='false',within=1)['indices'],[28])
        self.assertEqual(find(match='exact',needle='0',within=1)['indices'],[29])
        self.assertEqual(find(match='blank',within=3)['indices'],[26,27,28,29])
        miss=find(match='exact',needle='no match')
        self.assertEqual((miss['found'],miss['count'],miss['first_index'],miss['first_range']),(False,0,0,''))
        self.api.spreadsheets.return_value.batchUpdate.assert_not_called()

    def test_insert_rows_uses_one_batch_and_preserves_formats_without_copying_values(self):
        sheets=self.api.spreadsheets.return_value
        respond(sheets.get,{'spreadsheetId':SHEET,'sheets':[{'properties':{'sheetId':0,'title':'审核','sheetType':'GRID',
            'gridProperties':{'rowCount':80,'columnCount':20}}}]})
        respond(sheets.batchUpdate,{'spreadsheetId':SHEET,'replies':[{}, {}, {}, {}]})
        base=dict(resource=SHEET,sheet='审核',at_row=2,start_col=3,template='below',style_columns=0)
        data=PythonValue.capture([['=1+2', False, 0],['第二行',None]])
        outcome=ops.sheets_op(self.api,'insert_rows',{'at_row':7,'rows':data},base,self.run)
        self.assertEqual((outcome['first_row'],outcome['last_row']),(7,8))
        requests=sheets.batchUpdate.call_args.kwargs['body']['requests']
        self.assertEqual(requests[0],{'insertDimension':{'range':{'sheetId':0,'dimension':'ROWS','startIndex':6,
            'endIndex':8},'inheritFromBefore':False}})
        self.assertEqual([item['copyPaste']['pasteType'] for item in requests[1:3]],['PASTE_FORMAT','PASTE_DATA_VALIDATION'])
        self.assertEqual(requests[1]['copyPaste']['source'],{'sheetId':0,'startRowIndex':8,'endRowIndex':9,
            'startColumnIndex':2,'endColumnIndex':5})
        self.assertEqual(requests[-1]['updateCells'],{'start':{'sheetId':0,'rowIndex':6,'columnIndex':2},
            'fields':'userEnteredValue','rows':[{'values':[{'userEnteredValue':{'stringValue':'=1+2'}},
                {'userEnteredValue':{'boolValue':False}},{'userEnteredValue':{'numberValue':0}}]},
                {'values':[{'userEnteredValue':{'stringValue':'第二行'}},{}]}]})
        sheets.batchUpdate.return_value.execute.assert_called_once_with(num_retries=0)
        sheets.values.return_value.update.assert_not_called()

    def test_insert_blank_refuses_invalid_location_and_never_writes_cell_values(self):
        sheets=self.api.spreadsheets.return_value
        respond(sheets.get,{'spreadsheetId':SHEET,'sheets':[{'properties':{'sheetId':8,'title':'审核','sheetType':'GRID',
            'gridProperties':{'rowCount':80,'columnCount':12}}}]})
        base=dict(resource=SHEET,sheet='审核',at_row=2,start_col=1,template='below',style_columns=0,row_count=3)
        for change in ({'at_row':0},{'at_row':1,'template':'above'},{'start_col':11},{'sheet':'别的表'}):
            with self.subTest(change=change),self.assertRaises(ValueError):
                ops.sheets_op(self.api,'insert_blank',{},dict(base,**change),self.run)
        sheets.batchUpdate.assert_not_called()
        respond(sheets.batchUpdate,{'spreadsheetId':SHEET,'replies':[{}, {}, {}]})
        outcome=ops.sheets_op(self.api,'insert_blank',{},dict(base,template='above'),self.run)
        self.assertEqual(outcome['data'].value['rows'],3)
        requests=sheets.batchUpdate.call_args.kwargs['body']['requests']
        self.assertEqual([next(iter(x)) for x in requests],['insertDimension','copyPaste','copyPaste'])
        self.assertTrue(requests[0]['insertDimension']['inheritFromBefore'])
        self.assertEqual(requests[1]['copyPaste']['source']['startRowIndex'],0)

    def test_create_spreadsheet_returns_id_and_fixed_google_url(self):
        call = self.api.spreadsheets.return_value.create
        respond(call,{'spreadsheetId':SHEET,'properties':{'title':'新表'}})
        outcome = ops.sheets_op(self.api,'create',{},dict(name='新表'),self.run)
        self.assertEqual(outcome['id'],SHEET)
        self.assertEqual(outcome['url'],f'https://docs.google.com/spreadsheets/d/{SHEET}/edit')
        call.return_value.execute.assert_called_once_with(num_retries=0)

    def test_docs_writes_selected_tab_only_using_revision_and_exact_literal(self):
        docs = self.api.documents.return_value
        respond(docs.get,doc_tabs('t.one','t.two'))
        result = ops.docs_op(self.api,'read',{},dict(resource=DOC,tab=''),self.run)
        self.assertEqual(len(result['data'].value['tabs']),2)
        self.assertFalse(result['text'])
        with self.assertRaisesRegex(ValueError,'多分页'):
            ops.docs_op(self.api,'delete_text',{},dict(resource=DOC,tab='',needle='{任务}'),self.run)
        docs.batchUpdate.assert_not_called()
        respond(docs.batchUpdate,{'documentId':DOC,'replies':[{'replaceAllText':{'occurrencesChanged':1}}]})
        ops.docs_op(self.api,'delete_text',{},dict(resource=DOC,tab='t.two',needle='{任务}'),self.run)
        self.assertEqual(docs.batchUpdate.call_args.kwargs['body'],{'writeControl':{'requiredRevisionId':'rev-1'},
            'requests':[{'replaceAllText':{'containsText':{'text':'{任务}','matchCase':True},'replaceText':'',
                                          'tabsCriteria':{'tabIds':['t.two']}}}]})
        self.assertEqual(ops.docs_op(self.api,'read',{},dict(resource=DOC,tab='t.one'),self.run)['text'],'你好，{任务}\n')

    def test_real_sdk_accepts_fields_and_parameters_without_transport(self):
        client = Mock(spec=['request'])
        docs = google_build('docs','v1',http=client,static_discovery=True)
        sheets = google_build('sheets','v4',http=client,static_discovery=True)
        drive = google_build('drive','v3',http=client,static_discovery=True)
        self.assertIn('includeTabsContent=true',docs.documents().get(documentId=DOC,includeTabsContent=True).uri)
        self.assertEqual(sheets.spreadsheets().values().clear(spreadsheetId=SHEET,range="'任务'!A1",body={}).method,'POST')
        self.assertEqual(drive.files().update(fileId=DRIVE,fields=ops.FIELDS,body={'trashed':True}).method,'PATCH')
        client.request.assert_not_called()


class RegistrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.registry = NodeRegistry()
        register_core(self.registry)
        self.context = Mock()
        self.context.google_account_choices.return_value = [{'id':ACCOUNT,'email':'test@example.test','ready':True}]
        self.context.prepare_google_account.side_effect=lambda purpose,account_id:{
            'authorization_id':nodes.OWNER+'.'+purpose,'account_id':account_id,'authorization_revision':'test-pin'}
        self.context.register_node.side_effect = lambda definition:self.registry.register(nodes.OWNER,definition)
        nodes.register_google_nodes(self.context)

    def test_all_three_categories_and_two_oauth_purposes_per_service(self):
        self.assertEqual(self.context.register_node.call_count,25)
        self.assertEqual(self.context.register_google_authorization.call_count,6)
        self.assertEqual({d.category for key,d in self.registry.definitions.items() if key.startswith(nodes.OWNER+'.')},
                         {'谷歌网盘','谷歌表格','谷歌文档'})

    def test_preview_and_unconfirmed_delete_never_open_service(self):
        runtime = SimpleNamespace(workflow_globals=SimpleNamespace(is_preview=True))
        cases = [('drive','mkdir'),('drive','rename'),('drive','trash'),('sheets','append'),
                 ('sheets','insert_blank'),('sheets','insert_rows'),
                 ('sheets','update'),('sheets','clear'),('sheets','create'),('docs','create'),('docs','append'),
                 ('docs','replace'),('docs','delete_text')]
        with patch.object(nodes,'load_google_service') as load:
            for service,operation in cases:
                with self.subTest(operation=operation), self.assertRaisesRegex(ValueError,'预览'):
                    nodes.build(spec(service,operation),{}, {'allow_delete':'yes'},runtime)
            runtime.workflow_globals.is_preview = False
            for service,operation in [('drive','trash'),('sheets','clear'),('docs','delete_text')]:
                with self.assertRaisesRegex(ValueError,'默认关闭'):
                    nodes.build(spec(service,operation),{}, {},runtime)
            load.assert_not_called()

    def test_insert_targets_are_wirable_and_account_is_readwrite(self):
        definition = self.registry.definitions[nodes.OWNER+'.sheets_insert_rows']
        locator = self.registry.definitions[nodes.OWNER+'.sheets_locate']
        inputs={p.key:p for p in definition.inputs}
        self.assertEqual(inputs['at_row'].data_type,'integer')
        self.assertEqual(inputs['rows'].data_type,'data')
        self.assertEqual(next(p for p in locator.outputs if p.key=='row').data_type,'integer')
        changed=Mock()
        node=new_node(definition)
        node['params']['account']=ACCOUNT
        parent=QtWidgets.QWidget()
        panel=definition.inspector_factory(node['params'],changed,parent)
        from app_plugins.builtin.google_drive_browser.sheet_range_editor import ColumnSpinBox
        col=panel.findChild(ColumnSpinBox)
        col.lineEdit().setText('AA')
        col.interpretText()
        changed.assert_called_with({'start_col':27})
        request=definition.prepare(None,node['params'],None)['google']
        self.assertEqual(request['authorization_id'],nodes.OWNER+'.node_sheets_write')
        parent.close()

    def test_assemble_rows_is_local_and_callable_from_lex(self):
        from model.node_workflow.lex import catalog, dispatch
        api=catalog(self.registry)
        kind=nodes.OWNER+'.sheets_assemble_rows'
        self.assertIn(kind,api)
        runtime=Mock()
        parsed=dispatch(api[kind],['001\t张三\t=1+2\r\n002\t"两行\n文字"\t'],{},runtime)
        self.assertEqual(parsed['data'].value,[['001','张三','=1+2'],['002','两行\n文字','']])
        self.assertEqual((parsed['rows'],parsed['columns']),(2,3))
        typed=dispatch(api[kind],['[[12,true,null]]','json'],{},runtime)
        self.assertEqual(typed['data'].value,[[12,True,None]])
        columns=dispatch(api[kind],[],{'vectors':[['001','002'],[False]],'axis':'columns'},runtime)
        self.assertEqual(columns['data'].value,[['001',False],['002',None]])
        matrix=dispatch(api[kind],[],{'matrix':PythonValue.capture([['动态'],[0]])},runtime)
        self.assertEqual(matrix['data'].value,[['动态'],[0]])
        with self.assertRaisesRegex(ValueError,'只接一种'):
            dispatch(api[kind],[],{'vectors':[[1]],'matrix':[[2]]},runtime)

    def test_local_search_extract_and_header_records_connect_and_are_lex_callable(self):
        from model.node_workflow.lex import catalog, dispatch
        from model.node_workflow.graph import validate
        api=catalog(self.registry)
        search,extract,headers=(nodes.OWNER+'.sheets_'+name for name in ('search_local','extract','headers'))
        fake=Mock()
        data=[['日期','状态','链接'],['11-25','待审核','test'],['11-25','通过',None],[],['11-26','补审',False]]
        result=dispatch(api[search],[data,'审'],{'within':2},fake)
        self.assertEqual(result['indices'],[2,5])
        self.assertEqual(result['data'].value[1]['cells'],['B5'])
        picked=dispatch(api[extract],[data,[3,1]],{'axis':'columns'},fake)
        self.assertEqual(picked['values'][1],['test','11-25'])
        records=dispatch(api[headers],[picked['data']],{},fake)
        self.assertEqual(records['columns'],{'链接':1,'日期':2})
        self.assertEqual(records['records'][-1],{'链接':False,'日期':'11-26'})
        self.assertEqual(records['row_numbers'],[2,3,5])
        with self.assertRaisesRegex(ValueError,'重复'):
            dispatch(api[headers],[[['状态','状态']]],{},fake)
        with self.assertRaisesRegex(ValueError,'没有表头'):
            dispatch(api[headers],[[['状态',''],['待审核','不应丢']]],{},fake)
        cloud=self.registry.definitions[nodes.OWNER+'.sheets_search']
        self.assertNotIn(cloud.kind,api)
        self.assertTrue(spec('sheets','search').read)
        node=new_node(cloud)
        node['params']['account']=ACCOUNT
        self.assertEqual(cloud.prepare(None,node['params'],None)['google']['authorization_id'],
                         nodes.OWNER+'.node_sheets_read')

        source,find,select,output=(new_node(self.registry.definitions[key]) for key in
                                   ('core.py_json',search,extract,'core.py_output'))
        source['params']['content']=json.dumps(data,ensure_ascii=False)
        find['params'].update(within=2,needle='审')
        graph=empty_graph()
        graph.update(nodes=[source,find,select,output],output_node=output['id'],connections=[
            [source['id'],'value',find['id'],'matrix'],[source['id'],'value',select['id'],'matrix'],
            [find['id'],'indices',select['id'],'indices'],[select['id'],'data',output['id'],'value']])
        self.assertEqual(validate(graph,self.registry)[0],[])
        payload,_=prepare_job(graph,self.registry,None,None)
        with patch.object(nodes,'load_google_service') as load:
            native=run_data_workflow(payload,SimpleNamespace(check_canceled=Mock(),report=Mock()),registry=self.registry)
        self.assertEqual(json.loads(native['data_json']),[data[1],data[4]])
        load.assert_not_called()

    def test_graph_packs_mixed_dynamic_fields_to_mocked_sheet_insert(self):
        def create(kind,**params):
            node=new_node(self.registry.definitions[kind])
            node['params'].update(params)
            return node

        row=create(nodes.OWNER+'.sheets_assemble_cells',count=4)
        second=create(nodes.OWNER+'.sheets_assemble_cells',count=2)
        combine=create(nodes.OWNER+'.sheets_assemble_rows',text='这段旧文本不应该被解析')
        date=create('core.text',text='2026-11-25')
        quantity=create('core.integer',value=0)
        checked=create('core.py_json',content='false')
        next_label=create('core.text',text='下一条')
        insert=create(nodes.OWNER+'.sheets_insert_rows',
                      account=ACCOUNT,resource=SHEET,sheet='审核',template='none')
        finish=create('core.py_output')
        graph=empty_graph()
        graph.update(nodes=[row,second,combine,date,quantity,checked,next_label,insert,finish],
            output_node=finish['id'],connections=[
                [checked['id'],'value',row['id'],'cell_4'],
                [date['id'],'text',row['id'],'cell_1'],
                [quantity['id'],'number',row['id'],'cell_3'],
                [next_label['id'],'text',second['id'],'cell_2'],
                [row['id'],'vector',combine['id'],'vectors'],
                [second['id'],'vector',combine['id'],'vectors'],
                [combine['id'],'data',insert['id'],'rows'],
                [insert['id'],'data',finish['id'],'value']])
        payload,_=prepare_job(graph,self.registry,None,None)
        api=MagicMock()
        sheets=api.spreadsheets.return_value
        respond(sheets.get,{'spreadsheetId':SHEET,'sheets':[{'properties':{'sheetId':2,'sheetType':'GRID','title':'审核',
                'gridProperties':{'rowCount':20,'columnCount':8}}}]})
        respond(sheets.batchUpdate,{'spreadsheetId':SHEET,'replies':[{},{}]})
        connection=MagicMock()
        connection.__enter__.return_value=api
        with patch.object(nodes,'load_google_service',return_value=connection) as load:
            run_data_workflow(payload,SimpleNamespace(check_canceled=Mock(),report=Mock()),registry=self.registry)
            load.assert_called_once()
        sent=sheets.batchUpdate.call_args.kwargs['body']['requests'][-1]['updateCells']['rows']
        self.assertEqual(sent,[{'values':[{'userEnteredValue':{'stringValue':'2026-11-25'}},{},
            {'userEnteredValue':{'numberValue':0}},{'userEnteredValue':{'boolValue':False}}]},
            {'values':[{}, {'userEnteredValue':{'stringValue':'下一条'}}]}])

    def test_inspector_uses_account_ids_and_prepare_prefers_readonly_snapshot(self):
        definition = self.registry.definitions[nodes.OWNER+'.sheets_read']
        node = new_node(definition)
        parent = QtWidgets.QWidget()
        changed = Mock()
        widget = definition.inspector_factory(node['params'],changed,parent)
        try:
            widget.account.setCurrentIndex(widget.account.findData(ACCOUNT))
            changed.assert_called_with({'account':ACCOUNT})
            node['params']['account']=ACCOUNT
            result = definition.prepare(None,node['params'],None)
            self.assertEqual(result['google']['authorization_id'],nodes.OWNER+'.node_sheets_read')
            self.assertEqual(set(result['google']),{'authorization_id','account_id','authorization_revision'})
        finally:
            parent.deleteLater()
            self.app.sendPostedEvents(None,QtCore.QEvent.Type.DeferredDelete)

    def test_sheet_range_editor_preserves_legacy_values_and_updates_from_cells(self):
        from app_plugins.builtin.google_drive_browser.sheet_range_editor import SheetRangeEditor
        parent = QtWidgets.QWidget()
        editor = SheetRangeEditor('AA8:AB12',parent)
        changed = Mock()
        editor.changed.connect(changed)
        try:
            self.assertEqual(editor.start_col.text(),'AA')
            self.assertEqual(editor.end_col.text(),'AB')
            self.assertIn('2 列 × 5 行',editor.hint.text())
            changed.assert_not_called()
            editor.end_col.lineEdit().setText('AC')
            editor.end_col.interpretText()
            changed.assert_called_with('AA8:AC12')
            editor.end_row.setValue(7)
            changed.assert_called_with('AA8:AC7')
            self.assertIn('无效',editor.hint.text())
            with self.assertRaisesRegex(ValueError,'倒序'):
                ops.sheet_range('表',changed.call_args.args[0])
            editor.end_row.setValue(9000)
            self.assertIn('5000',editor.hint.text())
            editor.fixed.setChecked(False)
            changed.assert_called_with('')
            self.assertFalse(editor.cells.isEnabled())
        finally:
            parent.deleteLater()
            self.app.sendPostedEvents(None,QtCore.QEvent.Type.DeferredDelete)

    def test_narrow_real_workspace_wraps_titles_and_google_settings(self):
        from PYUI.node_workspace import NodeWorkspace
        from model.BackgroundTasks import BackgroundTaskManager
        from app_plugins.builtin.google_drive_browser.sheet_range_editor import SheetRangeEditor
        tasks = BackgroundTaskManager()
        window = QtWidgets.QWidget()
        window.appendLog = Mock()
        host = SimpleNamespace(available_nodes=lambda:self.registry,background_tasks=tasks,main_window=window)
        workspace = NodeWorkspace(host)
        try:
            workspace.resize(1040,620)
            workspace.show()
            for suffix in ('drive_list','sheets_read','sheets_clear','sheets_search'):
                kind = nodes.OWNER+'.'+suffix
                workspace.add_node(kind)
                workspace.inspector.parentWidget().setSizes([810,220])
                self.app.processEvents()
                content = workspace.inspector.widget()
                description = next(label for label in content.findChildren(QtWidgets.QLabel)
                                   if label.text()==self.registry.definitions[kind].description)
                viewport = workspace.inspector.viewport()
                self.assertLess(viewport.width(),280)
                self.assertEqual(workspace.inspector.horizontalScrollBar().maximum(),0,suffix)
                self.assertLessEqual(description.geometry().right(),viewport.width()-1)
                self.assertGreaterEqual(description.height(),description.heightForWidth(description.width()))
                editor = content.findChild(SheetRangeEditor)
                if suffix == 'sheets_clear':
                    self.assertIsNotNone(editor)
                    self.assertFalse(editor.fixed.isChecked())
                    self.assertEqual(workspace.graph['nodes'][-1]['params']['area'],'')
                elif suffix == 'sheets_read':
                    self.assertIsNotNone(editor)
                    editor.start_row.setValue(2)
                    self.assertEqual(workspace.graph['nodes'][-1]['params']['area'],'A2:D100')
                elif suffix == 'sheets_search':
                    self.assertIsNotNone(editor)
                    matches=next(combo for combo in content.findChildren(QtWidgets.QComboBox)
                                 if combo.findData('suffix')>=0)
                    matches.setCurrentIndex(matches.findData('suffix'))
                    self.assertEqual(workspace.graph['nodes'][-1]['params']['match'],'suffix')
        finally:
            workspace.deleteLater()
            window.deleteLater()
            tasks.shutdown()
            tasks.deleteLater()
            self.app.sendPostedEvents(None,QtCore.QEvent.Type.DeferredDelete)

    def test_detail_graph_executes_real_connection_from_read_node_to_data_output(self):
        node = new_node(self.registry.definitions[nodes.OWNER+'.sheets_read'])
        node['params'].update(account=ACCOUNT,resource=SHEET,sheet='任务',area='A1:A4')
        output = new_node(self.registry.definitions['core.py_output'])
        graph = empty_graph()
        graph.update(nodes=[node,output],output_node=output['id'],connections=[[node['id'],'data',output['id'],'value']])
        payload,resources = prepare_job(graph,self.registry,None,None)
        self.assertEqual(resources,())
        api = MagicMock()
        respond(api.spreadsheets.return_value.values.return_value.get,{'values':[['任务01']]})
        connection = MagicMock()
        connection.__enter__.return_value = api
        with patch.object(nodes,'load_google_service',return_value=connection):
            result = run_data_workflow(payload,SimpleNamespace(check_canceled=Mock(),report=Mock()),registry=self.registry)
        self.assertEqual(json.loads(result['data_json']),[['任务01']])

    def test_detail_write_chain_creates_doc_and_passes_id_to_append(self):
        create = new_node(self.registry.definitions[nodes.OWNER+'.docs_create'])
        create['params'].update(account=ACCOUNT,name='交付说明')
        append = new_node(self.registry.definitions[nodes.OWNER+'.docs_append'])
        append['params'].update(account=ACCOUNT,text='成品已就绪')
        output = new_node(self.registry.definitions['core.py_output'])
        graph = empty_graph()
        graph.update(nodes=[create,append,output],output_node=output['id'],
            connections=[[create['id'],'id',append['id'],'resource'],[append['id'],'data',output['id'],'value']])
        payload,resources = prepare_job(graph,self.registry,None,None)
        self.assertEqual(resources,(f'google-workspace:docs:{ACCOUNT}',))
        api = MagicMock()
        docs = api.documents.return_value
        respond(docs.create,{'documentId':DOC,'title':'交付说明'})
        respond(docs.get,doc_tabs('t.one'))
        respond(docs.batchUpdate,{'documentId':DOC,'replies':[{}]})
        connection = MagicMock()
        connection.__enter__.return_value = api
        with patch.object(nodes,'load_google_service',return_value=connection):
            result = run_data_workflow(payload,SimpleNamespace(check_canceled=Mock(),report=Mock()),registry=self.registry)
        self.assertEqual(json.loads(result['data_json']),{'appended':True})
        self.assertEqual(docs.batchUpdate.call_args.kwargs['documentId'],DOC)
        self.assertEqual(docs.batchUpdate.call_args.kwargs['body']['requests'][0]['insertText']['endOfSegmentLocation'],
                         {'tabId':'t.one'})

    def test_mutating_node_prepares_lock_and_bound_account_must_match(self):
        chosen = {'account':ACCOUNT,'allow_delete':'yes'}
        destructive = spec('drive','trash')
        prepared = nodes.prepare(self.context,destructive,None,chosen,None)
        self.assertIn(nodes.RESOURCE,prepared['resources'])
        with patch.object(nodes,'load_google_service') as load:
            c = SimpleNamespace(workflow_globals=SimpleNamespace(is_preview=False),node_prepared=prepared)
            with self.assertRaisesRegex(ValueError,'快照不一致'):
                nodes.build(destructive,{},dict(chosen,account='another'),c)
            load.assert_not_called()
