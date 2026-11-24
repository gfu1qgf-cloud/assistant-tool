"""Bounded review-sheet operations, called only by the existing Google worker."""
import csv
from io import StringIO
from itertools import zip_longest

from app_plugins.api import LexExposure, NodeDefinition, NodeParameter, NodePort
from .google_node_ops import MAX_CELLS, _letters, field, result, sheet_cells, sheet_range, text_value
from .ownership import _execute
from model.node_workflow.python_values import PythonValue, parse_json, unpack


def locate(api, key, inputs, params, context):
    sheet = field(inputs, params, 'sheet')
    coordinates = field(inputs, params, 'area')
    area, row, width, height = sheet_range(sheet, coordinates)
    _, column, _, _, _ = sheet_cells(coordinates)
    axis, match = params['axis'], params['match']
    if axis not in {'ROWS', 'COLUMNS'} or match not in {'first', 'last', 'blank'}:
        raise ValueError('请选择按行／按列以及定位方式。')
    # Formula cells count as occupied even when their result is an empty string.
    context.check_canceled()
    values = _execute(api.values().get(spreadsheetId=key, range=area,
        majorDimension=axis, valueRenderOption='FORMULA')).get('values', [])
    by_row = axis == 'ROWS'
    count = height if by_row else width
    order = range(count-1, -1, -1) if match == 'last' else range(count)
    data = {'found':False, 'index':0, 'row':0, 'column':0, 'location':'', 'values':[]}
    for offset in order:
        cells = values[offset] if offset < len(values) else []
        occupied = any(cell is not None and (not isinstance(cell, str) or bool(cell.strip())) for cell in cells)
        if occupied == (match == 'blank'):
            continue
        r, c = (row+offset, column) if by_row else (row, column+offset)
        end_row, end_col = (r,c+width-1) if by_row else (r+height-1,c)
        address = f'{_letters(c)}{r}'
        if (r,c) != (end_row,end_col):
            address += f':{_letters(end_col)}{end_row}'
        data.update(found=True,index=r if by_row else c,row=r,column=c,location=address,values=cells)
        break
    return result('sheets',key,data,**{k:v for k,v in data.items() if k!='values'})


def _integer(value, title, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f'{title}必须是 {minimum}–{maximum} 的整数。')
    return value


def _validate_rows(rows):
    if (type(rows) is not list or not rows or len(rows)>500
            or any(type(row) is not list or not row for row in rows)
            or sum(map(len,rows))>MAX_CELLS
            or any(type(cell) not in (str,bool,int,float,type(None)) for row in rows for cell in row)):
        raise ValueError(f'请输入非空二维行数据（最多 500 行／{MAX_CELLS} 格）。文字、数字、布尔和空值均可。')
    return rows


def _row_values(inputs, params):
    value = inputs.get('rows')
    return _validate_rows(parse_json(params['rows']) if value is None else unpack(value))


AXIS = NodeParameter('axis','组装方向','choice','rows',choices=(('rows','按行组装'),('columns','按列组装')))
ASSEMBLE_OUTPUTS = (NodePort('data','二维数据 · 接插入／写入','data'),NodePort('rows','总行数','integer'),
                    NodePort('columns','最多列数','integer'))
CELL_TYPES = (str,bool,int,float,type(None))


def _assemble(vectors, axis):
    if axis not in {'rows','columns'}:
        raise ValueError('请选择按行或按列组装。')
    # Validate scalar shape and size before allocating a possibly padded transpose.
    if (type(vectors) is not list or not vectors or len(vectors)>MAX_CELLS
            or any(type(vector) is not list or not vector for vector in vectors)
            or sum(map(len,vectors))>MAX_CELLS
            or any(type(cell) not in CELL_TYPES for vector in vectors for cell in vector)):
        raise ValueError('请输入二维行／列数据，每格只接文字、数字、布尔值或空值。')
    if axis=='columns':
        height=max(map(len,vectors))
        if height>500 or height*len(vectors)>MAX_CELLS:
            raise ValueError(f'列转成行后的结果超过 500 行／{MAX_CELLS} 格，请拆小批次。')
        vectors=[list(row) for row in zip_longest(*vectors,fillvalue=None)]
    rows=_validate_rows(vectors)
    return {'data':PythonValue.capture(rows),'rows':len(rows),'columns':max(map(len,rows))}


def assemble_rows(inputs, params, context):
    context.check_canceled()
    vectors, matrix = inputs.get('vectors'), inputs.get('matrix')
    axis=params.get('axis','rows')
    if vectors and matrix is not None:
        raise ValueError('「逐行／逐列列表」与「整批二维数据」只接一种。')
    if vectors:
        return _assemble(list(vectors),axis)
    if matrix is not None:
        return _assemble(unpack(matrix),axis)
    source = text_value(field(inputs,params,'text'),'粘贴的行数据',limit=256000)
    mode = params['format']
    if mode == 'json':
        rows = parse_json(source)
    elif mode == 'tsv':
        try:
            rows = [row or [''] for row in csv.reader(StringIO(source,newline=''),delimiter='\t',strict=True)]
        except csv.Error:
            raise ValueError('粘贴的表格文本格式不完整，请重新复制或改用 JSON 二维数组。') from None
    else:
        raise ValueError('请选择 TSV 或 JSON。')
    return _assemble(rows,axis)


def lex_assemble_rows(text: ('text','备用 TSV／JSON 文本')=None,
                      format: ('text','tsv 或 json')='tsv',
                      *, vectors: ('list','多个行或列列表')=None,
                      matrix: ('any','整个二维列表，或包成 PythonValue 的二维列表')=None,
                      axis: ('text','rows 按行／columns 按列')='rows',
                      context):
    return assemble_rows({'text':text,'vectors':vectors,'matrix':matrix},{'text':'','format':format,'axis':axis},context)


def assemble_node(owner):
    kind=owner+'.sheets_assemble_rows'
    fallback=('text','format')
    return NodeDefinition(kind,'表格 · 组装二维行数据',
        inputs=(NodePort('vectors','逐行／逐列列表 · 可连多个','list',required=False,multiple=True,overrides=fallback),
                NodePort('matrix','整批二维数据 · 列表或数据','any',required=False,type_group='matrix',
                         required_when_connected=True,overrides=fallback),
                NodePort.bound('text','备用 TSV／JSON 文本','text')),
        parameters=(AXIS,NodeParameter('text','未接数据时：粘贴表格或 JSON','multiline','',required=False),
            NodeParameter('format','备用文本格式','choice','tsv',choices=(
                ('tsv','表格复制 · Tab 分列'),('json','JSON · 保留数值／布尔类型')))),
        outputs=ASSEMBLE_OUTPUTS, category='谷歌表格',execution='compute',pure_function=True,build=assemble_rows,
        lex=LexExposure(kind,lex_assemble_rows),
        description='优先用接入的动态数据；可接多条行／列列表（按连线顺序），或一整个二维数组。'
                    '按列时转成表格要的行结构，短列补空，不错位。未接数据时才使用粘贴文本。不联网。')


def _cell_ports(params):
    count=_integer(params.get('count',3),'单元格数量',1,32)
    axis=params.get('axis','rows')
    return tuple(NodePort(f'cell_{index}',f'{_letters(index)} 列' if axis=='rows' else f'第 {index} 行',
                          'any',required=False,type_group=f'cell_{index}') for index in range(1,count+1))


def assemble_cells(inputs, params, context):
    context.check_canceled()
    cells=[]
    for port in _cell_ports(params):
        value=inputs.get(port.key)
        if isinstance(value,PythonValue):
            value=value.value
        if type(value) not in CELL_TYPES:
            raise TypeError(f'「{port.title}」只接受文本、数值、布尔值或空值，请先从列表／对象里取出单个值。')
        cells.append(value)
    return {'vector':cells,**_assemble([cells],params.get('axis','rows'))}


def assemble_cells_node(owner):
    return NodeDefinition(owner+'.sheets_assemble_cells','表格 · 按端口组装一行／一列',
        input_factory=_cell_ports,parameters=(AXIS,NodeParameter('count','单元格端口数量','integer',3,1,32)),
        outputs=(NodePort('vector','单行／单列列表 · 接二维组装','list'),)+ASSEMBLE_OUTPUTS,
        category='谷歌表格',execution='compute',pure_function=True,build=assemble_cells,
        description='每个单元格一个独立输入，可混接日期文字、数值或布尔值。未接的格保留为空，后面的字段不会左移。'
                    '一行可以直接插入；多行或多列把列表接到「组装二维行数据」。')


def _cell(value):
    if value is None or value == '':
        return {}
    # Do not reinterpret imported user text (including =, + or dates).
    key = 'boolValue' if type(value) is bool else 'numberValue' if type(value) in (int,float) else 'stringValue'
    return {'userEnteredValue':{key:value}}


def insert(api, key, *, with_data, inputs, params, context):
    sheet = text_value(field(inputs,params,'sheet'),'分页名称',limit=100)
    row = _integer(field(inputs,params,'at_row'),'插入位置',1,9_999_999)
    column = _integer(field(inputs,params,'start_col'),'起始列',1,18278)
    template = params['template']
    if template not in {'none','above','below'} or (template=='above' and row==1):
        raise ValueError('第 1 行上方没有格式模板，请改选下方一行或不复制格式。')
    rows = _row_values(inputs,params) if with_data else None
    count = len(rows) if rows is not None else _integer(field(inputs,params,'row_count'),'插入行数',1,500)
    filled = max(map(len,rows)) if rows is not None else 0
    columns = _integer(params['style_columns'],'模板复制列数',0,MAX_CELLS)
    columns = (columns or filled or 3) if template!='none' else 0
    span = max(filled,columns)
    if columns*count>MAX_CELLS:
        raise ValueError(f'复制格式的范围超过 {MAX_CELLS} 格，请减少列数或分批。')

    context.check_canceled()
    doc = _execute(api.get(spreadsheetId=key,
        fields='spreadsheetId,sheets(properties(sheetId,title,sheetType,gridProperties(rowCount,columnCount)))'))
    if doc.get('spreadsheetId') != key:
        raise ValueError('Google 未确认目标表格，未插行。')
    matched = [entry['properties'] for entry in doc.get('sheets',[])
               if (entry.get('properties') or {}).get('title')==sheet]
    if len(matched)!=1 or matched[0].get('sheetType')!='GRID':
        raise ValueError('找不到可插行的指定分页，未修改云端。')
    props = matched[0]
    grid = props.get('gridProperties') or {}
    sheet_id, grid_rows, grid_cols = props.get('sheetId'), grid.get('rowCount'), grid.get('columnCount')
    start, left = row-1, column-1
    if (type(sheet_id) is not int or sheet_id < 0 or type(grid_rows) is not int or type(grid_cols) is not int
            or row>grid_rows or column>grid_cols or left+span>grid_cols):
        raise ValueError('插入位置或写入列超出分页范围，未增行、增列或覆盖。')

    requests = [{'insertDimension':{'range':{'sheetId':sheet_id,'dimension':'ROWS',
                    'startIndex':start,'endIndex':start+count},'inheritFromBefore':template=='above'}}]
    if columns:
        def grid_range(first,last):
            return {'sheetId':sheet_id,'startRowIndex':first,'endRowIndex':last,
                    'startColumnIndex':left,'endColumnIndex':left+columns}
        original = start-1 if template=='above' else start+count
        for kind in ('PASTE_FORMAT','PASTE_DATA_VALIDATION'):
            requests.append({'copyPaste':{'source':grid_range(original,original+1),
                'destination':grid_range(start,start+count),'pasteType':kind,'pasteOrientation':'NORMAL'}})
    if rows is not None:
        requests.append({'updateCells':{'start':{'sheetId':sheet_id,'rowIndex':start,'columnIndex':left},
            'rows':[{'values':[_cell(value) for value in cells]} for cells in rows],
            'fields':'userEnteredValue'}})
    context.check_canceled()
    response = _execute(api.batchUpdate(spreadsheetId=key,body={'requests':requests},fields='spreadsheetId,replies'))
    if response.get('spreadsheetId')!=key or len(response.get('replies',[]))!=len(requests):
        raise ValueError('插行结果未获确认，请先核对表格，不要直接重跑。')
    last = row+count-1
    data = {'first_row':row,'last_row':last,'rows':count,'start_column':column,'cells':sum(map(len,rows or []))}
    return result('sheets',key,data,first_row=row,last_row=last)
