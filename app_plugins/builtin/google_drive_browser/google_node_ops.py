"""Explicit, bounded Google Drive, Sheets and Docs operations for workflow nodes."""
import re
from urllib.parse import parse_qs, urlsplit

from model.node_workflow.python_values import PythonValue, parse_json, unpack
from .ownership import FOLDER, SHORTCUT, ID, _execute

FIELDS = 'id,name,mimeType,parents,trashed,ownedByMe,driveId,webViewLink,capabilities(canTrash,canRename,canListChildren,canAddChildren)'
CELL = re.compile(r'([A-Z]{1,3})([1-9][0-9]{0,6})')
MAX_CELLS = 5000


def field(inputs, params, name):
    value = inputs.get(name)
    return params.get(name, '') if value is None else value


def text_value(value, title, *, limit=64000, blank=False):
    if not isinstance(value, str) or len(value) > limit or '\0' in value or (not blank and not value.strip()):
        raise ValueError(f'{title}不能为空、含空字符或超过 {limit} 字符。' if not blank else
                         f'{title}必须是有效文本，最多 {limit} 字符。')
    return value


def google_id(value, service, *, allow_root=False):
    value = text_value(value, '链接或 ID', limit=2048).strip()
    if ID.fullmatch(value) or (allow_root and value == 'root'):
        return value
    url = urlsplit(value)
    if url.scheme == 'https':
        if service == 'drive' and url.netloc == 'drive.google.com':
            found = re.match(r'^/(?:drive/(?:u/[0-9]+/)?folders/|file/d/)([A-Za-z0-9_-]{10,200})(?:/|$)',url.path)
            if found:
                return found[1]
            if url.path == '/open':
                candidates = parse_qs(url.query).get('id', [])
                if len(candidates) == 1 and ID.fullmatch(candidates[0]):
                    return candidates[0]
        if url.netloc == 'docs.google.com':
            paths = {'sheets':'spreadsheets', 'docs':'document', 'drive':'(?:document|spreadsheets|presentation)'}
            found = re.match(r'^/'+paths[service]+r'/(?:u/[0-9]+/)?d/([A-Za-z0-9_-]{10,200})(?:/|$)',url.path)
            if found:
                return found[1]
    raise ValueError('请填写对应 Google 服务的资源链接或 ID。')


def _link(service, resource, *, tab=''):
    if not isinstance(resource,str) or not ID.fullmatch(resource):
        raise ValueError('Google 未返回有效的资源 ID，请核对云端结果。')
    if service == 'drive':
        return 'https://drive.google.com/open?id='+resource
    if service == 'sheets':
        return 'https://docs.google.com/spreadsheets/d/'+resource+'/edit'
    target = 'https://docs.google.com/document/d/'+resource+'/edit'
    return target+'?tab='+tab if tab else target


def result(service, resource, data, **extra):
    return {'id':resource, 'url':_link(service,resource,tab=extra.get('tab_id','')),
            'data':PythonValue.capture(data), **extra}


def _drive_get(files, resource):
    item = _execute(files.get(fileId=resource, fields=FIELDS, supportsAllDrives=True))
    key = item.get('id')
    if (not isinstance(key,str) or not ID.fullmatch(key) or (resource!='root' and key!=resource)
            or item.get('trashed')):
        raise ValueError('Google 返回的项目不符或已在回收站，未继续操作。')
    return item


def _drive_item(item):
    return {name:item[name] for name in ('id','name','mimeType','parents','trashed','webViewLink') if name in item}


def drive_op(api, operation, inputs, params, context):
    files = api.files()
    folder_action = operation in {'list','mkdir'}
    key = google_id(field(inputs,params,'resource'),'drive',allow_root=folder_action)
    meta = _drive_get(files,key)
    key = meta['id']
    caps = meta.get('capabilities') or {}
    if folder_action:
        capability = 'canListChildren' if operation=='list' else 'canAddChildren'
        if meta.get('mimeType')!=FOLDER or not caps.get(capability):
            raise ValueError('请选择当前账号有相应权限的 Google Drive 文件夹。')
    if operation == 'get':
        return result('drive',key,_drive_item(meta))
    if operation == 'list':
        limit = params['limit']
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError('每页项数必须是 1–200。')
        token = text_value(field(inputs,params,'page'),'分页令牌',limit=4096,blank=True) or None
        options = {'corpora':'drive','driveId':meta['driveId']} if meta.get('driveId') else {'corpora':'user'}
        context.check_canceled()
        data = _execute(files.list(q=f"'{key}' in parents and trashed = false",pageToken=token,pageSize=limit,
            fields='nextPageToken,incompleteSearch,files(id,name,mimeType,parents,webViewLink)',
            spaces='drive',supportsAllDrives=True,includeItemsFromAllDrives=bool(meta.get('driveId')),**options))
        if data.get('incompleteSearch'):
            raise ValueError('Google 返回的目录列表不完整，未将其作为成功结果。')
        return result('drive',key,[_drive_item(item) for item in data.get('files',[])],
                      page=data.get('nextPageToken',''))
    context.check_canceled()
    if operation == 'mkdir':
        name = text_value(field(inputs,params,'name'),'文件夹名称',limit=255).strip()
        item = _execute(files.create(body={'name':name,'mimeType':FOLDER,'parents':[key]},fields=FIELDS,
                                     ignoreDefaultVisibility=True,supportsAllDrives=True))
        if item.get('parents') != [key] or item.get('mimeType') != FOLDER:
            raise ValueError('Google 未确认新文件夹的位置，请先检查云端结果再重试。')
        key = item.get('id')
    else:
        if operation == 'rename':
            if not caps.get('canRename'):
                raise ValueError('当前账号无权重命名该项。')
            body = {'name':text_value(field(inputs,params,'name'),'新名称',limit=255).strip()}
        elif operation == 'trash':
            if (meta.get('mimeType') in {FOLDER,SHORTCUT} or meta.get('driveId')
                    or meta.get('ownedByMe') is not True or not caps.get('canTrash')):
                raise ValueError('节点只允许将当前账号拥有的普通文件移入回收站，不处理文件夹和共享云端硬盘。')
            body = {'trashed':True}
        else:
            raise ValueError('未知网盘操作。')
        item = _execute(files.update(fileId=key,body=body,fields=FIELDS,supportsAllDrives=True))
        if item.get('id') != key or any(item.get(field) != value for field,value in body.items()):
            raise ValueError('Google 未确认写入结果，请核对云端状态。')
    return result('drive',key,_drive_item(item))


def _column(letters):
    col = 0
    for char in letters:
        col = col*26 + ord(char)-64
    return col


def _letters(column):
    chars = []
    while column:
        column, digit = divmod(column-1,26)
        chars.append(chr(digit+65))
    return ''.join(reversed(chars))


def sheet_cells(coordinates):
    """Parse a bounded A1 spelling; order and size are checked separately."""
    raw = text_value(coordinates,'单元格区域',limit=40).strip().upper()
    segments = raw.split(':')
    if len(segments) not in {1,2} or any(not CELL.fullmatch(part) for part in segments):
        raise ValueError('区域必须有明确起止单元格，例如 A2:D100；不接受 A:D、整张表、外部分页或命名区域。')
    start_col, start_row = CELL.fullmatch(segments[0]).groups()
    end_col, end_row = CELL.fullmatch(segments[-1]).groups()
    return raw, _column(start_col), int(start_row), _column(end_col), int(end_row)


def sheet_range(sheet, coordinates):
    sheet = text_value(sheet,'分页名称',limit=100)
    raw,column,first,last_col,last_row = sheet_cells(coordinates)
    width, height = last_col-column+1, last_row-first+1
    if width <= 0 or height <= 0:
        raise ValueError('区域倒序：结束列和行不能早于起始列和行。')
    if width*height > MAX_CELLS:
        raise ValueError(f'区域超过 {MAX_CELLS} 个单元格，请拆小范围。')
    return "'"+sheet.replace("'","''")+"'!"+raw, first, width, height


def _values(inputs, params, width, height):
    value = inputs.get('rows')
    rows = parse_json(params['rows']) if value is None else unpack(value)
    if (type(rows) is not list or not rows or len(rows)>height
            or any(type(row) is not list or not row or len(row)>width for row in rows)
            or any(type(cell) not in (str,bool,int,float) for row in rows for cell in row)):
        raise ValueError('请提供区域容得下的二维数据，例如 [["任务01","完成"]]。空单元格可填空字符串。')
    return rows


def sheets_op(api, operation, inputs, params, context):
    if operation=='create':
        name = text_value(field(inputs,params,'name'),'表格标题',limit=255).strip()
        node = _execute(api.spreadsheets().create(body={'properties':{'title':name}},
                                                  fields='spreadsheetId,properties(title)'))
        return result('sheets',node.get('spreadsheetId'),{'title':(node.get('properties') or {}).get('title',name)})
    key = google_id(field(inputs,params,'resource'),'sheets')
    if operation=='search':
        from .sheet_table_search import cloud_search
        return cloud_search(api.spreadsheets(),key,inputs,params,context)
    if operation in {'locate','insert_blank','insert_rows'}:
        from . import sheet_workflow_ops
        spreadsheets = api.spreadsheets()
        if operation=='locate':
            return sheet_workflow_ops.locate(spreadsheets,key,inputs,params,context)
        return sheet_workflow_ops.insert(spreadsheets,key,with_data=operation=='insert_rows',
                                         inputs=inputs,params=params,context=context)
    area, first, width, height = sheet_range(field(inputs,params,'sheet'),field(inputs,params,'area'))
    values = api.spreadsheets().values()
    args = {'spreadsheetId':key,'range':area}
    if operation in {'read','find'}:
        data = _execute(values.get(**args,valueRenderOption='FORMATTED_VALUE')).get('values',[])
        if operation == 'find':
            at = params['column']
            if type(at) is not int or not 1 <= at <= width:
                raise ValueError('查找列必须位于选区内，第一列填 1。')
            needle = text_value(field(inputs,params,'needle'),'匹配值',limit=500)
            data = [{'row':first+offset,'values':row} for offset,row in enumerate(data)
                    if len(row) >= at and row[at-1] == needle]
        return result('sheets',key,data)
    context.check_canceled()
    if operation == 'clear':
        changed = _execute(values.clear(**args,body={}))
        data = {'range':changed.get('clearedRange','')}
    elif operation in {'append','update'}:
        rows = _values(inputs,params,width,height)
        if operation=='append':
            # Choose empty prepared rows within the user's explicit area. Unlike
            # values.append, this cannot expand beyond that area or shift other cells.
            occupied = _execute(values.get(**args,valueRenderOption='FORMULA')).get('values',[])
            last = max((i+1 for i,row in enumerate(occupied) if any(cell not in ('',None) for cell in row)),default=0)
            if last + len(rows) > height:
                raise ValueError('选区末尾没有足够空白行；没有新增、插行或覆盖。')
            start = CELL.fullmatch(area.rsplit('!',1)[1].split(':')[0]).group(1)
            right = _letters(_column(start)+max(map(len,rows))-1)
            args['range'] = area.rsplit('!',1)[0]+f'!{start}{first+last}:{right}{first+last+len(rows)-1}'
        args.update(valueInputOption='RAW',body={'majorDimension':'ROWS','values':rows})
        context.check_canceled()
        changed = _execute(values.update(**args))
        data = {'range':changed.get('updatedRange',''), 'rows':changed.get('updatedRows',0),
                'cells':changed.get('updatedCells',0)}
    else:
        raise ValueError('未知表格操作。')
    if not data['range']:
        raise ValueError('Google 未确认操作范围，请先检查表格，不要盲目重新提交。')
    return result('sheets',key,data)


def _tabs(doc):
    pending = list(reversed(doc.get('tabs') or []))
    while pending:
        tab = pending.pop()
        props = tab.get('tabProperties') or {}
        if props.get('tabId'):
            yield props['tabId'], props.get('title',''), (tab.get('documentTab') or {}).get('body',{})
        pending.extend(reversed(tab.get('childTabs') or []))


def _body_text(body):
    stack = [body]
    text = []
    while stack:
        value = stack.pop()
        if isinstance(value,list):
            stack.extend(reversed(value))
        elif isinstance(value,dict):
            if isinstance(value.get('textRun'),dict):
                text.append(value['textRun'].get('content',''))
            for name in ('content','elements','paragraph','table','tableRows','tableCells','tableOfContents'):
                if name in value:
                    stack.append(value[name])
    return ''.join(text)


def docs_op(api, operation, inputs, params, context):
    docs = api.documents()
    if operation=='create':
        title = text_value(field(inputs,params,'name'),'文档标题',limit=255).strip()
        node = _execute(docs.create(body={'title':title}))
        return result('docs',node.get('documentId'),{'title':node.get('title',title)})
    key = google_id(field(inputs,params,'resource'),'docs')
    tab = text_value(field(inputs,params,'tab'),'分页 ID',limit=200,blank=True).strip()
    if tab and not re.fullmatch(r'[A-Za-z0-9_.-]{1,200}',tab):
        raise ValueError('文档分页 ID 无效，请从读取文档节点取得。')
    node = _execute(docs.get(documentId=key,includeTabsContent=True))
    if node.get('documentId')!=key:
        raise ValueError('Google 返回的文档与目标不符。')
    choices = list(_tabs(node))
    metadata = [{'id':tab_id,'title':title} for tab_id,title,_body in choices]
    if not tab and len(choices)==1:
        tab = choices[0][0]
    selected = next((body for tab_id,_title,body in choices if tab_id==tab),None)
    if operation=='read':
        if tab and selected is None:
            raise ValueError('指定分页不存在。')
        if selected is None and choices:
            # Multi-tab discovery returns metadata without combining unrelated text.
            return result('docs',key,{'title':node['title'],'tabs':metadata},
                          text='',tab_id='')
        text = _body_text(selected or node.get('body',{}))
        return result('docs',key,{'title':node['title'],'tabs':metadata,'text':text},text=text,tab_id=tab)
    if selected is None:
        raise ValueError('修改内容必须指定有效分页；多分页文档无法默认全选，请先用读取文档节点取得分页 ID。')
    revision = node.get('revisionId')
    if not revision:
        raise ValueError('读不到文档编辑版本，未写入。请确认目标账号有编辑权限。')
    if operation=='append':
        text = text_value(field(inputs,params,'text'),'要追加的正文')
        edit = {'insertText':{'text':text,'endOfSegmentLocation':{'tabId':tab}}}
    elif operation in {'replace','delete_text'}:
        phrase = text_value(field(inputs,params,'needle'),'要匹配的原文',limit=8192)
        replacement = '' if operation=='delete_text' else text_value(field(inputs,params,'replacement'),'替换后的文字')
        edit = {'replaceAllText':{'containsText':{'text':phrase,'matchCase':True},'replaceText':replacement,
                                 'tabsCriteria':{'tabIds':[tab]}}}
    else:
        raise ValueError('未知文档操作。')
    context.check_canceled()
    response = _execute(docs.batchUpdate(documentId=key,body={'writeControl':{'requiredRevisionId':revision},
                                                               'requests':[edit]}))
    replies = response.get('replies') or []
    if response.get('documentId')!=key or len(replies)!=1:
        raise ValueError('Google 未确认写入结果，请核对该文档再重试。')
    matches = replies[0].get('replaceAllText',{}).get('occurrencesChanged',0)
    return result('docs',key,{'changed':matches} if operation!='append' else {'appended':True},tab_id=tab)


OPERATIONS = {'drive':drive_op,'sheets':sheets_op,'docs':docs_op}
