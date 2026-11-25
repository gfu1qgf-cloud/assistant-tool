"""Bounded Sheets search and local tabular operations; no implicit cloud reads."""
from app_plugins.api import NodeDefinition, NodeParameter, NodePort
from model.node_workflow.python_values import PythonValue, parse_json, unpack
from .google_node_ops import MAX_CELLS, _letters, field, result, sheet_cells, sheet_range, text_value
from .ownership import _execute


AXIS = NodeParameter('axis','返回方向','choice','rows',choices=(('rows','按行'),('columns','按列')))
SEARCH = (AXIS,
    NodeParameter('match','匹配规则','choice','contains',choices=(
        ('contains','包含'),('exact','完全相等'),('prefix','开头是'),('suffix','结尾是'),
        ('blank','单元格为空'),('nonblank','单元格有数据'))),
    NodeParameter('needle','查找内容','text','',required=False),
    NodeParameter('case','大小写','choice','ignore',choices=(('ignore','忽略'),('sensitive','区分'))),
    NodeParameter('within','只检查区域内第几列／行（0＝全部）','integer',0,0,MAX_CELLS))
SEARCH_PORTS = (
    NodePort('found','有命中','boolean'), NodePort('count','命中行／列数','integer'),
    NodePort('indices','命中的原始序号 · 从 1 开始','list'),
    NodePort('first_index','第一个命中的序号（无匹配＝0）','integer'),
    NodePort('ranges','全部命中的 A1 区域','list'), NodePort('first_range','第一个命中的 A1 区域','text'),
    NodePort('values','命中行／列的二维值','list'),
)
MATRIX = NodePort('matrix','二维列表／读取区域的数据','any',type_group='matrix')
CELL_TYPES = (str,bool,int,float,type(None))


def matrix_shape(matrix):
    matrix=unpack(matrix)
    if (type(matrix) is not list or len(matrix)>MAX_CELLS
            or any(type(row) is not list or len(row)>MAX_CELLS for row in matrix)):
        raise ValueError('请输入二维数组，例如 [["状态","负责人"],["待审核","甲"]]。')
    width=max(map(len,matrix),default=0)
    if width*len(matrix)>MAX_CELLS:
        raise ValueError(f'数据区域超过 {MAX_CELLS} 格，请先缩小选区。')
    if any(type(cell) not in CELL_TYPES for row in matrix for cell in row):
        raise ValueError('每个单元格只接受文字、数字、布尔或空值。')
    return matrix,len(matrix),width


def blank(value):
    return value is None or isinstance(value,str) and not value.strip()


def axis_rows(value):
    if value not in {'rows','columns'}:
        raise ValueError('请选择按行或按列。')
    return value=='rows'


def condition(params, inputs, cross_limit):
    match,case=params['match'],params['case']
    within=field(inputs,params,'within')
    if type(within) is not int or not 0<=within<=cross_limit:
        raise ValueError('指定检查的行／列超出了当前数据范围。')
    if match in {'blank','nonblank'}:
        return (blank if match=='blank' else lambda value:not blank(value)),within
    if match not in {'contains','exact','prefix','suffix'} or case not in {'ignore','sensitive'}:
        raise ValueError('匹配规则或大小写设置无效。')
    needle=text_value(field(inputs,params,'needle'),'查找内容',limit=1000)
    if case=='ignore':
        needle=needle.casefold()

    def matches(value):
        if blank(value):
            return False
        text=('TRUE' if value else 'FALSE') if type(value) is bool else str(value)
        if case=='ignore': text=text.casefold()
        if match=='contains': return needle in text
        if match=='exact': return text==needle
        if match=='prefix': return text.startswith(needle)
        return text.endswith(needle)
    return matches,within


def _a1(row,column):
    return f'{_letters(column)}{row}'


def _get(matrix,row,column):
    return matrix[row][column] if row<len(matrix) and column<len(matrix[row]) else None


def groups(matrix,height,width,by_row,indices):
    for i in indices:
        yield ([_get(matrix,i,j) for j in range(width)] if by_row
               else [_get(matrix,j,i) for j in range(height)])


def collect(matrix,height,width,*,by_row,checker,within,first_row=1,first_col=1):
    entries=[]
    count=height if by_row else width
    if not height or not width:
        count=0
    for i,vector in enumerate(groups(matrix,height,width,by_row,range(count))):
        row,column=(first_row+i,first_col) if by_row else (first_row,first_col+i)
        offsets=(within-1,) if within else range(len(vector))
        hits=[_a1(row,column+j) if by_row else _a1(row+j,column) for j in offsets if checker(vector[j])]
        if not hits:
            continue
        start=_a1(row,column)
        end=_a1(row,column+width-1) if by_row else _a1(row+height-1,column)
        entries.append({'index':row if by_row else column,'range':start if start==end else start+':'+end,
                        'cells':hits,'values':vector})
    indices=[entry['index'] for entry in entries]
    ranges=[entry['range'] for entry in entries]
    return {'found':bool(entries),'count':len(entries),'indices':indices,'first_index':indices[0] if entries else 0,
            'ranges':ranges,'first_range':ranges[0] if entries else '', 'values':[entry['values'] for entry in entries]},entries


def cloud_search(api,key,inputs,params,context):
    coordinates=field(inputs,params,'area')
    area, row, width, height=sheet_range(field(inputs,params,'sheet'),coordinates)
    _, column, _, _, _=sheet_cells(coordinates)
    by_row=axis_rows(params['axis'])
    checker,within=condition(params,inputs,width if by_row else height)
    view=params['view']
    if view not in {'FORMATTED_VALUE','UNFORMATTED_VALUE','FORMULA'}:
        raise ValueError('请选择显示值、原始值或公式。')
    context.check_canceled()
    response=_execute(api.values().get(spreadsheetId=key,range=area,majorDimension='ROWS',valueRenderOption=view))
    matrix,h,w=matrix_shape(response.get('values',[]))
    if h>height or w>width:
        raise ValueError('Google 返回的数据超出指定区域，未作为结果。')
    values,details=collect(matrix,height,width,by_row=by_row,checker=checker,within=within,first_row=row,first_col=column)
    return result('sheets',key,details,**values)


def local_search(inputs,params,context):
    context.check_canceled()
    matrix,h,w=matrix_shape(inputs['matrix'])
    by_row=axis_rows(params['axis'])
    checker,within=condition(params,inputs,w if by_row else h)
    values,details=collect(matrix,h,w,by_row=by_row,checker=checker,within=within)
    return {'data':PythonValue.capture(details),**values}


def extract(inputs,params,context):
    context.check_canceled()
    matrix,h,w=matrix_shape(inputs['matrix'])
    by_row=axis_rows(params['axis'])
    indices=inputs.get('indices')
    if indices is None: indices=parse_json(params['indices'])
    limit=h if by_row else w
    if (type(indices) is not list or len(indices)>MAX_CELLS
            or any(type(x) is not int or not 1<=x<=limit for x in indices)):
        raise ValueError('序号必须是范围内的整数列表，从 1 开始，例如 [1,3]。')
    if len(indices)*(w if by_row else h)>MAX_CELLS:
        raise ValueError(f'提取后的结果超过 {MAX_CELLS} 格。')
    vectors=list(groups(matrix,h,w,by_row,(i-1 for i in indices)))
    rows = vectors if by_row else [list(row) for row in zip(*vectors)]
    return {'data':PythonValue.capture(rows),'values':rows}


def headers(inputs,params,context):
    context.check_canceled()
    matrix,h,w=matrix_shape(inputs['matrix'])
    at=field(inputs,params,'header')
    if type(at) is not int or not 1<=at<=h:
        raise ValueError('表头行号必须在输入的二维数据内，从 1 开始。')
    labels={}
    for index in range(w):
        value=_get(matrix,at-1,index)
        if blank(value):
            continue
        if not isinstance(value,str):
            raise ValueError(f'第 {_letters(index+1)} 列的表头不是文字。')
        label=value.strip()
        if label in labels:
            raise ValueError('表头名称重复，无法明确取字段：'+label[:80])
        labels[label]=index+1
    if not labels:
        raise ValueError('表头没有可用字段名。')
    records=[]
    row_numbers=[]
    allowed={index-1 for index in labels.values()}
    for row in range(at,h):
        cells=matrix[row]
        if all(blank(cell) for cell in cells):
            continue
        if any(index not in allowed and not blank(cell) for index,cell in enumerate(cells)):
            raise ValueError(f'第 {row+1} 行在没有表头的列中有数据，未静默丢弃。')
        records.append({key:_get(matrix,row,column-1) for key,column in labels.items()})
        row_numbers.append(row+1)
    return {'data':PythonValue.capture(records),'records':records,'columns':labels,'row_numbers':row_numbers}


def definitions(owner):
    def node(name,title,description,inputs,parameters,outputs,build):
        return NodeDefinition(owner+'.'+name,title,inputs=inputs,parameters=parameters,
            outputs=(NodePort('data','结果数据','data'),)+outputs,build=build,category='谷歌表格',
            execution='compute',pure_function=True,description=description)

    return (
        node('sheets_search_local','表格 · 在二维数据中搜索',
            '在已有二维数组中找出所有命中的行或列；每条只列一次并保留命中的单元格。序号相对输入数据。不联网。',
            (MATRIX,NodePort.bound('needle','查找内容','text'),NodePort.bound('within','限定匹配行／列','integer')),
            SEARCH,SEARCH_PORTS,local_search),
        node('sheets_extract','表格 · 提取指定行／列',
            '从已有二维数组提取需要的行或列，支持动态序号列表和重排。1 表示输入数组的第一行／列；输出统一为二维行数据。',
            (MATRIX,NodePort.bound('indices','序号列表','list')),
            (AXIS,NodeParameter('indices','未接线时使用序号列表','multiline','[1]')),
            (NodePort('values','提取后的二维行列表','list'),),extract),
        node('sheets_headers','表格 · 按表头拆字段',
            '把每条记录变成字典，之后可按列名取字段。支持指定表头行，保留数值和布尔，跳过空行；重复表头会提示。',
            (MATRIX,NodePort.bound('header','表头所在行','integer')),
            (NodeParameter('header','表头所在行（从 1 开始）','integer',1,1,MAX_CELLS),),
            (NodePort('records','记录字典列表','list'),NodePort('columns','表头 → 列号','mapping'),
             NodePort('row_numbers','记录在原输入中的行号','list')),headers),
    )
