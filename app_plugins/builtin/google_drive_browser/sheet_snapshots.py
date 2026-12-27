"""Explicit cloud capture, immutable local snapshots and read-only write previews."""
import base64
from collections import OrderedDict
import copy
from datetime import datetime, timezone
from functools import partial
import hashlib
import json
import re
from threading import RLock
from uuid import uuid4

from app_plugins.api import NodeDefinition, NodeParameter, NodePort, load_google_service
from model.AIProviderKeys import _dpapi
from model.AppDataStorage import require_managed_file
from model.node_workflow.python_values import PythonValue, unpack, validate_data
from .google_node_ops import MAX_CELLS, _letters, google_id, sheet_cells, sheet_range
from .ownership import _execute
from .sheet_table_search import matrix_shape


def encoded(obj):
    return json.dumps(obj,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode('utf-8')


def fingerprint(areas):
    return hashlib.sha256(encoded(areas)).hexdigest()


def ranges_of(rows):
    if not isinstance(rows,list) or not 1<=len(rows)<=8:
        raise ValueError('请选择 1–8 个明确的表格区域。')
    requested=[]
    total=0
    for row in rows:
        sheet,area=row['sheet'].strip(),row['area']
        qualified,r,width,height=sheet_range(sheet,area)
        normalized,c,_,_,_=sheet_cells(area)
        total+=width*height
        requested.append(dict(sheet=sheet,area=normalized,row=r,column=c,width=width,height=height,qualified=qualified))
    if total>MAX_CELLS or len({x['qualified'] for x in requested})!=len(requested):
        raise ValueError(f'区域不能重复，合计最多 {MAX_CELLS} 格。')
    return requested


def capture(payload, context):
    spreadsheet=google_id(payload['resource'],'sheets')
    areas=ranges_of(payload['areas'])
    view=payload['view']
    if view not in {'UNFORMATTED_VALUE','FORMATTED_VALUE','FORMULA'}:
        raise ValueError('快照的值类型无效。')
    auth=payload['google']
    if auth.get('authorization_id') not in {'google_drive_browser.node_sheets_read','google_drive_browser.node_sheets_write'}:
        raise ValueError('快照需要明确选择谷歌表格账号。')
    version=''
    extra=payload.get('version_google')
    context.check_canceled()
    if extra:
        if extra.get('authorization_id')!='google_drive_browser.node_drive_read' or extra.get('account_id')!=auth.get('account_id'):
            raise ValueError('读取版本号必须是同一个已授予 Drive 只读权限的账号。')
        with load_google_service(extra) as drive:
            data=_execute(drive.files().get(fileId=spreadsheet,supportsAllDrives=True,fields='id,version'))
        if data.get('id')!=spreadsheet:
            raise ValueError('Google 未确认文件身份，未采信版本号。')
        version=str(data.get('version') or '')
        if version and not re.fullmatch(r'[0-9]{1,24}',version):
            raise ValueError('Google 未返回可用的文件版本号。')
    context.check_canceled()
    with load_google_service(auth) as service:
        sheets=service.spreadsheets()
        meta=_execute(sheets.get(spreadsheetId=spreadsheet,fields='spreadsheetId,sheets(properties(sheetId,title,sheetType))'))
        if meta.get('spreadsheetId')!=spreadsheet:
            raise ValueError('Google 返回的表格身份不符。')
        ids={p['title']:p['sheetId'] for entry in meta.get('sheets',[]) if (p:=entry.get('properties',{}))
             and p.get('sheetType')=='GRID' and isinstance(p.get('title'),str) and type(p.get('sheetId')) is int}
        if any(area['sheet'] not in ids for area in areas):
            raise ValueError('有区域所属分页已删除、改名或不是普通表格。')
        context.check_canceled()
        data=_execute(sheets.values().batchGet(spreadsheetId=spreadsheet,ranges=[x['qualified'] for x in areas],
            valueRenderOption=view,majorDimension='ROWS'))
    context.check_canceled()
    ranges=data.get('valueRanges')
    if data.get('spreadsheetId')!=spreadsheet or not isinstance(ranges,list) or len(ranges)!=len(areas):
        raise ValueError('Google 未返回全部指定区域，没有替换快照。')
    for item,wanted in zip(ranges,areas):
        tab,sep,actual=str(item.get('range') or '').rpartition('!')
        tab=tab[1:-1].replace("''","'") if tab.startswith("'") and tab.endswith("'") else tab
        if (not sep or tab!=wanted['sheet'] or sheet_cells(actual)[1:]!=sheet_cells(wanted['area'])[1:]):
            raise ValueError('返回的区域与请求不一致，没有替换快照。')
        matrix,h,w=matrix_shape(item.get('values',[]))
        if h>wanted['height'] or w>wanted['width']:
            raise ValueError('返回的数据超出了选定区域。')
        pad=lambda row:list(row)+[None]*(wanted['width']-len(row))
        wanted['values']=[pad(matrix[i] if i<h else []) for i in range(wanted['height'])]
        wanted.update(sheet_id=ids[wanted['sheet']],view=view)
    result={'spreadsheet_id':spreadsheet,'drive_version':version,'view':view,'areas':areas,
            'captured_at':datetime.now(timezone.utc).isoformat(timespec='seconds'),
            'fingerprint':fingerprint([spreadsheet,areas])}
    validate_data(result)
    return result


class SnapshotStore:
    """Memory by default; storage is encrypted only on explicit save."""
    def __init__(self,directory):
        self.directory=directory
        self.memory=OrderedDict()
        self.lock=RLock()

    def add(self,result):
        with self.lock:
            key=uuid4().hex
            self.memory[key]=copy.deepcopy(result)
            while len(self.memory)>20:
                self.memory.popitem(last=False)
            return key

    def _file(self,key):
        if not isinstance(key,str) or not re.fullmatch(r'[0-9a-f]{32}',key):
            raise ValueError('请选择或粘贴有效的快照编号。')
        return self.directory.file(key+'.snapshot')

    def read(self,key):
        handle=require_managed_file(self._file(key))
        with self.lock:
            if key in self.memory:
                return copy.deepcopy(self.memory[key])
        if not handle.exists():
            raise ValueError('快照不在本次会话，也未保存。请在「表格快照」中抓取或选择已有快照。')
        try:
            with handle.open('rb') as stream:
                raw=stream.read(2*1024*1024+1)
            if len(raw)>2*1024*1024:
                raise ValueError()
            snapshot=json.loads(_dpapi(base64.b64decode(raw,validate=True),decrypt=True))
            validate_data(snapshot)
            if snapshot['fingerprint']!=fingerprint([snapshot['spreadsheet_id'],snapshot['areas']]):
                raise ValueError()
            return snapshot
        except (OSError,ValueError,KeyError,TypeError):
            raise ValueError('本地快照损坏、过大或不是由当前 Windows 用户保存。') from None

    def save(self,key):
        handle=require_managed_file(self._file(key))
        snapshot=self.read(key)
        raw=base64.b64encode(_dpapi(encoded(snapshot)))
        handle.write_bytes(raw)

    def keys(self):
        with self.lock:
            keys=list(reversed(self.memory))
        return list(dict.fromkeys(keys + sorted((p.stem for p in self.directory.path.glob('*.snapshot')
                      if re.fullmatch(r'[0-9a-f]{32}',p.stem)),reverse=True)))


def changes(old,new):
    old_areas={(a['sheet_id'],a['area'],a['view']):a['values'] for a in old['areas']}
    new_areas={(a['sheet_id'],a['area'],a['view']):a['values'] for a in new['areas']}
    if old['spreadsheet_id']!=new['spreadsheet_id'] or old_areas.keys()!=new_areas.keys():
        return None
    return sum(encoded(left)!=encoded(right) for key in new_areas
               for old_row,new_row in zip(old_areas[key],new_areas[key]) for left,right in zip(old_row,new_row))


def prepare_local(store,_task,params,_services):
    key=params['snapshot'].strip()
    snapshot=store.read(key)
    number=params['area_index']
    if type(number) is not int or not 1<=number<=len(snapshot['areas']):
        raise ValueError('区域编号超出此快照的范围。')
    area=copy.deepcopy(snapshot['areas'][number-1])
    area.update(snapshot_id=key,fingerprint=snapshot['fingerprint'],spreadsheet_id=snapshot['spreadsheet_id'],
                captured_at=snapshot['captured_at'])
    return {'area':area}


def read_local(_inputs,_params,context):
    area=context.node_prepared['area']
    return {'data':PythonValue.capture(area['values']),'snapshot':PythonValue.capture(area),
            'fingerprint':area['fingerprint']}


def plan_preview(inputs,params,context):
    context.check_canceled()
    area=unpack(inputs['snapshot'])
    if type(area) is not dict or not {'values','row','column','fingerprint','sheet'}<=area.keys():
        raise ValueError('请接入「读取锁定快照」的快照区域输出。')
    original,h,w=matrix_shape(area['values'])
    values,n,m=matrix_shape(inputs['rows'])
    row=inputs.get('row') if inputs.get('row') is not None else params['row']
    col=inputs.get('column') if inputs.get('column') is not None else params['column']
    mode=params['mode']
    if (type(row) is not int or type(col) is not int or not 1<=row<=h or not 1<=col<=w
            or not n or not m or mode not in {'update','insert'}):
        raise ValueError('修改位置必须在快照范围内，并且输入要写入的二维数据。')
    if col-1+m>w or mode=='update' and row-1+n>h or mode=='insert' and (h+n)*w>MAX_CELLS:
        raise ValueError('修改超出预演范围或容量；请抓取更合适的快照。')
    preview=[list(vector)+[None]*(w-len(vector)) for vector in original]
    if mode=='insert':
        preview[row-1:row-1]=[[None]*w for _ in range(n)]
    updates=[]
    for i,record in enumerate(values,row-1):
        for j,new in enumerate(record,col-1):
            if encoded(preview[i][j])!=encoded(new):
                updates.append({'cell':_letters(area['column']+j)+str(area['row']+i),
                                'before':preview[i][j],'after':new})
                preview[i][j]=new
    plan={'sheet':area['sheet'],'source_fingerprint':area['fingerprint'],'mode':mode,
          'first_row':area['row']+row-1,'inserted_rows':n if mode=='insert' else 0,
          'changes':updates,'write_performed':False}
    return {'data':PythonValue.capture(plan),'preview':PythonValue.capture(preview),'changed':len(updates)}


def register_nodes(context,store,owner):
    from .snapshot_ui import snapshot_inspector
    context.register_node(NodeDefinition(owner+'.sheets_snapshot','表格 · 读取锁定快照',
        parameters=(NodeParameter('snapshot','快照编号（在「表格快照」窗口复制）'),
                    NodeParameter('area_index','区域编号','integer',1,1,8)),
        outputs=(NodePort('data','二维数据','data'),NodePort('snapshot','快照区域 · 接修改预览','data'),
                 NodePort('fingerprint','内容指纹','text')),
        prepare=partial(prepare_local,store),build=read_local,lex_preview_safe=True,
        inspector_factory=partial(snapshot_inspector,store),
        category='谷歌表格',execution='compute',description='只使用指定版本的本地快照；F5 不联网，也不会被刷新覆盖。'))
    context.register_node(NodeDefinition(owner+'.sheets_preview_changes','表格 · 预演写值／插行',
        inputs=(NodePort('snapshot','快照区域','data'),NodePort('rows','准备好的二维数据','any',type_group='rows'),
                NodePort.bound('row','快照内的行号','integer'),NodePort.bound('column','快照内的列号','integer')),
        parameters=(NodeParameter('mode','预演动作','choice','update',choices=(('update','修改单元格'),('insert','插入行'))),
                    NodeParameter('row','起始行（相对快照，从 1 开始）','integer',1,1,MAX_CELLS),
                    NodeParameter('column','起始列（相对快照，从 1 开始）','integer',1,1,MAX_CELLS)),
        outputs=(NodePort('data','变更明细（可预览）','data'),NodePort('preview','预计二维结果','data'),
                 NodePort('changed','变更的单元格数','integer')),build=plan_preview,pure_function=True,
        category='谷歌表格',execution='compute',description='只在本机按快照预演插行和写值，显示 A1 地址及前后值。'
                    '范围外的行和格式不在预演内；此节点不会提交任何云端写入。'))
