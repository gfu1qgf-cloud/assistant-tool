"""Registered Google CRUD nodes; UI selects credentials, workers receive only references."""
from dataclasses import dataclass
from functools import partial

from google.auth.exceptions import TransportError
from googleapiclient.errors import HttpError
from httplib2 import HttpLib2Error

from app_plugins.api import GoogleAuthorization, NodeDefinition, NodeParameter, NodePort, load_google_service
from .google_node_ops import OPERATIONS
from .sheet_table_search import SEARCH, SEARCH_PORTS
from .ownership import RESOURCE, _http_failure

OWNER = 'google_drive_browser'
SERVICES = {'drive':('谷歌网盘','drive','v3','drive'),
            'sheets':('谷歌表格','sheets','v4','spreadsheets'),
            'docs':('谷歌文档','docs','v1','documents')}
READ = frozenset(('list','get','read','find','locate','search'))
DESTRUCTIVE = frozenset(('trash','clear','delete_text'))
ACCOUNT = NodeParameter('account','Google 账号',required=False)
CONFIRM = NodeParameter('allow_delete','允许正式执行此删除','choice','no',
                        choices=(('no','不允许（默认）'),('yes','允许对下方指定范围执行')))


def p(key,title,default='',*,multiline=False):
    return NodeParameter(key,title,'multiline' if multiline else 'text',default,required=False)


@dataclass(frozen=True)
class Spec:
    service: str
    op: str
    title: str
    params: tuple
    help: str
    extra_outputs: tuple = ()

    @property
    def read(self):
        return self.op in READ


DRIVE_ID = p('resource','网盘项目链接或 ID')
FOLDER_ID = p('resource','文件夹链接或 ID（root = 我的云端硬盘）','root')
SHEET_RANGE = (p('resource','表格链接或 ID'),p('sheet','分页名称'),p('area','明确的 A1 区域','A1:D100'))
DOC = (p('resource','文档链接或 ID'),p('tab','文档分页 ID（只有一个分页时可留空）'))
DOC_TEXT = p('needle','要精确匹配的原文',multiline=True)
ROWS = p('rows','二维行数据（JSON，接线时覆盖）',multiline=True)
INSERT = SHEET_RANGE[:2]+(
    NodeParameter('at_row','插入到第几行上方', 'integer',2,1,9_999_999),
    NodeParameter('start_col','数据／格式从哪一列开始','integer',1,1,18278),
    NodeParameter('template','模板格式和下拉','choice','below',choices=(
        ('below','复制原插入位置这一行'),('above','复制上一行'),('none','不复制模板'))),
    NodeParameter('style_columns','复制格式列数（0＝数据宽度；空行默认 3 列）','integer',0,0,5000),
)
INSERT_OUTPUTS = (NodePort('first_row','插入的第一行','integer'),NodePort('last_row','插入的最后一行','integer'))

SPECS = (
    Spec('drive','list','网盘 · 列出文件夹',
         (FOLDER_ID,NodeParameter('limit','每页项目数','integer',100,1,200),p('page','分页令牌（可不填）')),
         '只列指定文件夹的一页，不递归。连上「下一页令牌」可显式分页。',
         (NodePort('page','下一页令牌','text'),)),
    Spec('drive','get','网盘 · 查询文件信息',(DRIVE_ID,),
         '读取名称、类型、父目录等元数据，不下载原件。'),
    Spec('drive','mkdir','网盘 · 新建文件夹',(FOLDER_ID,p('name','新文件夹名称')),
         '在指定目录新建文件夹，返回 ID 与链接。新文件夹继承目标目录的共享权限。'),
    Spec('drive','rename','网盘 · 重命名项目',(DRIVE_ID,p('name','新名称')),
         '仅修改指定项目的名称。不移动文件，不改共享权限。'),
    Spec('drive','trash','网盘 · 移入回收站',(DRIVE_ID,),
         '仅允许当前账号拥有的单个普通文件。不能删除目录、共享云端硬盘项目或永久删除。'),
    Spec('sheets','create','表格 · 新建空白表格',(p('name','表格标题'),),
         '创建空白表格并返回 ID 和链接，可把 ID 接给写入节点。'),
    Spec('sheets','read','表格 · 读取区域',SHEET_RANGE,'返回指定分页、区域的显示值数组。'),
    Spec('sheets','find','表格 · 按列查找行',
         SHEET_RANGE+(NodeParameter('column','选区内第几列','integer',1,1,5000),p('needle','精确匹配值')),
         '返回所有精确匹配的行及当前表格行号。多人协作时，行号不是稳定的任务 ID。'),
    Spec('sheets','search','表格 · 搜索所有匹配行／列',
         SHEET_RANGE+SEARCH+(NodeParameter('view','比对值的形式','choice','FORMATTED_VALUE',choices=(
             ('FORMATTED_VALUE','显示值（表格里看到的文字）'),('UNFORMATTED_VALUE','原值（数字和布尔保留类型）'),
             ('FORMULA','原始公式／输入值'))),),
         '在指定区域一次找全匹配行或列，支持包含、全等、前后缀和空值。可只查某列／行但返回选区的整条数据。'
         '输出绝对行列号、命中格和 A1 区域；不修改表格。',
         SEARCH_PORTS),
    Spec('sheets','locate','表格 · 定位首末数据行／列',
         SHEET_RANGE+(
            NodeParameter('axis','扫描方向','choice','ROWS',choices=(('ROWS','逐行'),('COLUMNS','逐列'))),
            NodeParameter('match','定位方式','choice','first',choices=(
                ('first','第一个有数据的行／列'),('last','最后一个有数据的行／列'),
                ('blank','第一个全空的行／列')))),
         '只在你设置的起始行、起始列和结束位置内查找。从表格行列 1 开始计数，找不到时输出 0；'
         '数字 0、FALSE 和有公式的单元格均算有数据。输出行号可以直连插行节点。',
         (NodePort('found','找到了','boolean'),NodePort('index','原表行号或列号','integer'),
          NodePort('row','原表行号','integer'),NodePort('column','原表列号','integer'),
          NodePort('location','选中行／列的 A1 区域','text'))),
    Spec('sheets','insert_blank','表格 · 插入空行',
         INSERT+(NodeParameter('row_count','空行条数','integer',1,1,500),),
         '整行向下推移，默认从指定列复制原行的格式和下拉，不复制正文。请与只填现有空行的追加节点区分。',
         INSERT_OUTPUTS),
    Spec('sheets','insert_rows','表格 · 插入组装好的数据行',
         INSERT+(ROWS,), '将二维数据作为新行插到指定位置。从起始列写入，同时保留所选模板格式和下拉；'
         '公式样式的文本仍按文字写入，不重新解释。整批插行和写值一次完成。',
         INSERT_OUTPUTS),
    Spec('sheets','append','表格 · 在空白行追加',SHEET_RANGE+(ROWS,),
         '在指定区域内最后一个非空行下方写入；不插行，不改格式。区域必须预留空白行。不要与其他程序同时写同一区域。'),
    Spec('sheets','update','表格 · 更新区域的值',SHEET_RANGE+(ROWS,),
         '从选区左上角开始写入二维值，不越出选区。只写值，不改格式或下拉框；以文字而非公式写入。'),
    Spec('sheets','clear','表格 · 清空区域的值',SHEET_RANGE[:2]+(p('area','必须填写要清空的 A1 区域'),),
         '只清除明确区域的值和公式，不删除行、分页、格式或下拉框。'),
    Spec('docs','create','文档 · 新建空白文档',(p('name','文档标题'),),
         '创建空白文档，返回 ID 和链接。可连接追加正文节点。'),
    Spec('docs','read','文档 · 读正文与分页',DOC,
         '有多个分页且未指定时，仅返回分页列表，不混合正文。',
         (NodePort('text','正文','text'),NodePort('tab_id','当前分页 ID','text'))),
    Spec('docs','append','文档 · 追加正文',DOC+(p('text','要追加的正文',multiline=True),),
         '在指定分页末尾追加正文；有多个分页时必须指定 ID。'),
    Spec('docs','replace','文档 · 替换文字',DOC+(DOC_TEXT,p('replacement','替换后的文字',multiline=True)),
         '在指定分页替换所有大小写完全一致的字面匹配，不用正则。'),
    Spec('docs','delete_text','文档 · 删除匹配文字',DOC+(DOC_TEXT,),
         '仅删除指定分页内的精确文字匹配，不删除整份文档或分页。'),
)


def purpose(service, read):
    return f'node_{service}_'+('read' if read else 'write')


def account_rows(context, spec):
    writable = context.google_account_choices(purpose(spec.service,False), include_unready=True)
    rows = {row['id']:{**row,'purpose':purpose(spec.service,False) if row['ready'] else None} for row in writable}
    if spec.read:
        for row in context.google_account_choices(purpose(spec.service,True), include_unready=True):
            if row['ready'] or row['id'] not in rows:
                rows[row['id']] = {**row,'purpose':purpose(spec.service,True) if row['ready'] else None}
    return rows


def prepare(context,spec,_task,params,_services):
    if spec.op in DESTRUCTIVE and params.get(CONFIRM.key) != 'yes':
        raise ValueError('删除默认关闭；请在节点里明确允许后再运行。')
    key = params.get(ACCOUNT.key)
    if not key:
        raise ValueError('请先在节点里选择 Google 账号。')
    entry = account_rows(context,spec).get(key)
    if not entry or not entry['purpose']:
        raise ValueError('所选账号已移除或缺少本节点的 Google 权限，请在节点里补授权。')
    request = context.prepare_google_account(entry['purpose'],account_id=key)
    resources = [] if spec.read else [f'google-workspace:{spec.service}:{key}']
    if not spec.read and spec.service=='drive':
        resources.append(RESOURCE)
    return {'google':request,'resources':resources}


def build(spec,inputs,params,context):
    if not spec.read:
        flags = getattr(context,'workflow_globals',None)
        if flags is None or flags.is_preview is not False:
            raise ValueError('预览不执行云端写入；请连接数据输出节点并正式运行。')
        if spec.op in DESTRUCTIVE and params.get(CONFIRM.key) != 'yes':
            raise ValueError('删除默认关闭；未修改云端。')
    ref = getattr(context,'node_prepared',{}).get('google',{})
    allowed = {OWNER+'.'+purpose(spec.service,False)}
    if spec.read:
        allowed.add(OWNER+'.'+purpose(spec.service,True))
    if ref.get('authorization_id') not in allowed or ref.get('account_id') != params.get(ACCOUNT.key):
        raise ValueError('账号与运行快照不一致，请重新提交工作流。')
    context.check_canceled()
    try:
        with load_google_service(ref) as api:
            return OPERATIONS[spec.service](api,spec.op,inputs,params,context)
    except HttpError as error:
        code, _stop, details = _http_failure(error)
        advice = ('写入未获确认，请先核对目标，不要盲目重跑。' if not spec.read else
                  '请核对链接、账号权限以及 Cloud 项目是否启用了对应 API。')
        if code==412:
            advice = '目标版本已变化，重新读取后再试。'
        raise ValueError(f'Google 请求失败（{details}）。{advice}') from None
    except (OSError,TransportError,HttpLib2Error):
        raise ValueError('连不上 Google API；如正在写入，请先核对云端结果再重跑。') from None


def inspector(context,spec,parameters,params,changed,parent):
    from .google_node_inspector import GoogleNodeInspector
    return GoogleNodeInspector(context,spec,parameters,params,changed,parent)


def register_google_nodes(context):
    from .sheet_workflow_ops import assemble_cells_node, assemble_node
    from .sheet_table_search import definitions
    for service,(title,api,version,scope) in SERVICES.items():
        for read in (True,False):
            context.register_google_authorization(GoogleAuthorization(
                purpose(service,read),f'{title}工作流节点 · '+('只读' if read else '读写'),api,version,
                ('https://www.googleapis.com/auth/'+scope+('.readonly' if read else ''),),
                120, select_in_plugin=True))
    for spec in SPECS:
        parameters = (ACCOUNT,)+spec.params+((CONFIRM,) if spec.op in DESTRUCTIVE else ())
        inputs = tuple(NodePort.bound(parameter.key,parameter.title.split('（',1)[0],
                       'data' if parameter.key=='rows' else 'integer' if parameter.kind=='integer' else 'text')
                       for parameter in spec.params if parameter.kind in {'text','multiline'}
                       or parameter.key in {'at_row','start_col','row_count','within'})
        outputs = (NodePort('data','结果数据','data'),NodePort('id','资源 ID','text'),
                   NodePort('url','资源链接','text'))+spec.extra_outputs
        context.register_node(NodeDefinition(
            f'{OWNER}.{spec.service}_{spec.op}',spec.title,inputs=inputs,outputs=outputs,
            parameters=parameters,prepare=partial(prepare,context,spec),build=partial(build,spec),
            inspector_factory=partial(inspector,context,spec,parameters),execution='compute',
            category=SERVICES[spec.service][0],keywords=('Google','增删改查','Workspace'),
            description=spec.help+(' 只读；显式预览时会联网读取。' if spec.read else ' 正式运行才修改，预览不会写入。')))
    context.register_node(assemble_node(OWNER))
    context.register_node(assemble_cells_node(OWNER))
    for definition in definitions(OWNER):
        context.register_node(definition)
