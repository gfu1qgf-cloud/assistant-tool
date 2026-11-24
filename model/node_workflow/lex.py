"""LEX public contract. Registry, editor and dispatcher use the same schema."""
from dataclasses import dataclass
import copy
import inspect
import json
import keyword
import re

from .contracts import NodeDefinition, NodeParameter, NodePort
from .code_node import TYPES, check_value, port_specs, ports, signature, validate_script

KIND = 'core.lex'
STARTER = 'def main(inputs, ctx):\n    print(inputs.text)\n    return {"value": inputs.text}\n'
INPUTS = [{'id':'in_text', 'name':'text', 'title':'输入文字', 'type':'text', 'required':False, 'default':'你好，LEX'}]
OUTPUTS = [{'id':'out_value', 'name':'value', 'title':'输出', 'type':'text', 'required':True}]
_VALID_NAME = r'[a-z][a-z0-9_]*'
_PARAM_TYPES = {'text':'text', 'multiline':'text', 'choice':'text', 'integer':'integer', 'number':'number',
                'boolean':'boolean', 'float':'float', 'color':'text'}
_WIRE_TYPES = {*TYPES, 'any'}
_SAFE_CORE_INPUTS = frozenset({
    'core.text', 'core.task', 'core.task_field', 'core.global_data', 'core.directory', 'core.import',
    'core.subtitle_shift', 'core.subtitle_trim', 'core.subtitle_merge', 'core.reroute',
})


@dataclass(frozen=True)
class LexExposure:
    name: str
    # Only pure computation and deferred plans are exported in v1.
    # An adapter can narrow a complex node to a stable, preview-safe signature.
    adapter: object = None


def can_use_node_contract(definition):
    inputs={p.key:p for p in definition.inputs}
    return bool(definition.outputs and not any((definition.prepare, definition.terminal_result,
                definition.input_factory, definition.output_factory, definition.select_input))
                and all(p.kind in _PARAM_TYPES and (p.key not in inputs or p.key in inputs[p.key].overrides)
                        for p in definition.parameters)
                and all(p.data_type in _WIRE_TYPES for p in definition.inputs + definition.outputs))


def automatic_exposure(definition):
    # A compiler contract constructs a deferred effect/source, not an upload or export.
    deferred=(definition.execution=='plan' and (definition.compile_operation or definition.compile_source)
              and all(p.data_type in {'operations','video'} for p in definition.outputs))
    if (definition.pure_function or deferred) and can_use_node_contract(definition):
        names=definition.kind.split('.')+[p.key for p in definition.inputs+definition.parameters]
        if all(k.isidentifier() and not keyword.iskeyword(k) for k in names):
            return LexExposure(definition.kind)
    return None


def fields(definition):
    exposure = definition.lex or automatic_exposure(definition)
    if exposure.adapter is None:
        input_keys={p.key for p in definition.inputs}
        return [(p.key, p.data_type, p.required, None, p.title, (), p.multiple, False)
                for p in definition.inputs] + [
            (p.key, _PARAM_TYPES[p.kind], False, p.default, p.title, tuple(k for k, _ in p.choices), False, False)
            for p in definition.parameters if p.key not in input_keys]
    result = []
    for p in inspect.signature(exposure.adapter).parameters.values():
        if p.name == 'context':
            continue
        dtype, label = p.annotation
        result.append((p.name, dtype, p.default is p.empty,
                       None if p.default is p.empty else p.default, label, (), False, p.kind is p.KEYWORD_ONLY))
    return result


def validate_exposure(definition, registry):
    exposure = definition.lex
    if (not isinstance(exposure, LexExposure)
            or not re.fullmatch(_VALID_NAME+r'\.'+_VALID_NAME, exposure.name)
            or any(keyword.iskeyword(k) for k in exposure.name.split('.'))
            or any(d.lex is not None and d.lex.name == exposure.name for d in registry.definitions.values())
            or not definition.outputs or definition.terminal_result is not None):
        raise ValueError('LEX 能力名必须是唯一的 namespace.function，且有固定输出。')
    if exposure.adapter is None:
        if not can_use_node_contract(definition):
            raise ValueError('该节点需要显式注册一个预览安全的 LEX 适配器。')
    else:
        parameters = inspect.signature(exposure.adapter).parameters
        if ('context' not in parameters or any(p.kind not in (p.POSITIONAL_OR_KEYWORD,p.KEYWORD_ONLY)
                or p.name != 'context' and (not isinstance(p.annotation,tuple) or len(p.annotation)!=2)
                for p in parameters.values())):
            raise ValueError('LEX 适配器必须声明 context 和参数的 (类型, 说明)。')
    values = fields(definition)
    json.dumps(values, allow_nan=False)
    if any(not key.isidentifier() or keyword.iskeyword(key) or dtype not in _WIRE_TYPES or not isinstance(label,str)
           for key,dtype,_,_,label,*_ in values) or any(p.data_type not in _WIRE_TYPES for p in definition.outputs):
        raise ValueError('LEX 参数需使用公共数据类型，且名称不能是 Python 保留字。')


def catalog(registry, mode='detail'):
    eligible=[d for d in registry.definitions.values() if d.execution_scope in {'any', mode}]
    exposed={d.lex.name:d for d in eligible if d.lex is not None}
    for definition in eligible:
        automatic=automatic_exposure(definition) if definition.lex is None else None
        if automatic:
            exposed.setdefault(automatic.name,definition)
    return exposed


def describe(registry, mode='detail'):
    return [{'name': name, 'kind':d.kind, 'title': d.title, 'description':d.description, 'version':d.version,
             'args':[dict(name=k,type=t,required=r,default=v,description=h,choices=c,multiple=m,keyword_only=o)
                     for k,t,r,v,h,c,m,o in fields(d)],
             'outputs':[dict(name=p.key,type=p.data_type,description=p.title) for p in d.outputs]}
            for name,d in sorted(catalog(registry,mode).items())]


def describe_nodes(registry, mode, api=None):
    by_kind={item['kind']:item for item in (describe(registry,mode) if api is None else api)}

    def ports_ui(ports):
        return [dict(name=p.key,type=p.data_type,description=p.title,required=p.required,multiple=p.multiple) for p in ports]

    for kind,d in sorted(registry.definitions.items()):
        values={p.key:copy.deepcopy(p.default) for p in d.parameters}
        callable_api=by_kind.get(kind)
        status=('可调用 · 可试跑' if callable_api else
                f'仅 {d.execution_scope.title()} 模式' if d.execution_scope not in {'any',mode} else
                '仅工作流 · 沿用节点的授权和后台流程')
        yield dict(kind=kind,owner=registry.owners[kind],title=d.title,description=d.description,status=status,
                   api=callable_api,inputs=ports_ui(d.input_ports(values)),outputs=ports_ui(d.result_ports(values)),
                   parameters=[dict(name=p.key,type=p.kind,description=p.title) for p in d.parameters if p.key!='approved'],
                   dynamic=bool(d.input_factory or d.output_factory))


def validate_trial(graph, registry, root_id, order=None):
    """Refuse unsafe upstream work before even calling node prepare() callbacks."""
    nodes={n['id']:n for n in graph['nodes']}
    if nodes.get(root_id,{}).get('kind')!=KIND:
        return False
    if order is None:
        from .graph import validate, GraphError
        errors,order,_=validate(graph,registry,root_id=root_id)
        if errors:
            raise GraphError(errors[0][1])
    blocked=[]
    for key in order:
        if key==root_id:
            continue
        d=registry.definitions[nodes[key]['kind']]
        if not (d.lex_preview_safe or d.pure_function or d.lex or automatic_exposure(d) or d.kind in _SAFE_CORE_INPUTS):
            blocked.append(d.title)
    if blocked:
        raise ValueError('LEX 试跑未启动：上游有「仅工作流」节点：'+'、'.join(dict.fromkeys(blocked))
                         +'。请给 LEX 接样例或已有结果；正式工作流仍可按原流程执行。')
    return True


def lex_value(value,dtype,key):
    return value if dtype=='any' else check_value(value,dtype,key)


def dispatch(definition, args, kwargs, context):
    exposure=definition.lex or automatic_exposure(definition)
    schema=fields(definition)
    positional=[p[0] for p in schema if not p[-1]]
    if not isinstance(args,list) or not isinstance(kwargs,dict) or len(args)>len(positional):
        raise TypeError('LEX 调用参数格式无效。')
    bound=dict(zip(positional,args))
    if set(bound)&set(kwargs) or set(kwargs)-{p[0] for p in schema}:
        raise TypeError('参数重复或未声明。')
    bound.update(kwargs)
    for key,dtype,required,default,title,choices,multiple,_ in schema:
        supplied=key in bound
        if not supplied: bound[key]=copy.deepcopy(default)
        value=bound[key]
        if required and (not supplied or (value is None and dtype!='any')):
            raise ValueError('缺少必填参数：'+key)
        if choices and value not in choices: raise ValueError(f'{title} 只接受 {", ".join(choices)}')
        if multiple and value is not None:
            if not isinstance(value,(tuple,list)): raise TypeError('参数需要列表：'+key)
            bound[key]=tuple(lex_value(item,dtype,key) for item in value)
        else:
            bound[key]=lex_value(value,dtype,key)
    from .mutexes import node_mutex
    context.check_canceled()
    with node_mutex(definition.mutex,context):
        if exposure.adapter is None:
            inputs={p.key:bound[p.key] for p in definition.inputs}
            params={p.key:copy.deepcopy(p.default) if p.key in inputs else bound[p.key] for p in definition.parameters}
            for p in definition.parameters:
                if p.key not in inputs and p.kind in {'integer','number','float'}:
                    v=params[p.key]
                    if v is not None and not p.minimum<=v<=p.maximum:
                        raise ValueError(f'{p.title}范围：{p.minimum}–{p.maximum}')
            if definition.validate_parameters: definition.validate_parameters(params)
            result=definition.build(inputs,params,context)
        else:
            result=exposure.adapter(context=context,**bound)
    context.check_canceled()
    if not isinstance(result,dict): raise TypeError('LEX 能力必须返回声明的输出。')
    values={}
    for p in definition.outputs:
        value=result.get(p.key)
        if p.required and (p.key not in result or value is None and p.data_type!='any'):
            raise ValueError('能力未返回：'+p.key)
        values[p.key]=lex_value(value,p.data_type,p.key)
    return next(iter(values.values())) if len(values)==1 else values


def run_lex(inputs, params, context):
    prepare_lex(None,params,None)
    values={}
    for p in port_specs(params,'inputs'):
        value=inputs.get(p['id'])
        if value is None: value=copy.deepcopy(p.get('default'))
        if value is None and p['required']: raise ValueError('缺少 LEX 输入：'+p['name'])
        values[p['name']]=check_value(value,p['type'],p['name'])
    mode=getattr(getattr(context,'workflow_globals',None),'mode','detail')
    api=catalog(context.workflow_registry,mode)
    from .lex_process import execute
    outputs=execute(params,values,api,context)
    declared=port_specs(params,'outputs')
    if not isinstance(outputs,dict) or set(outputs)-{p['name'] for p in declared}:
        raise TypeError('main 必须返回字典，键名须对应已声明的输出端。')
    result={}
    for p in declared:
        value=outputs.get(p['name'])
        if value is None and p['required']: raise ValueError('main 未返回：'+p['name'])
        result[p['id']]=check_value(value,p['type'],p['name'])
    if not hasattr(context,'lex_io'):
        context.lex_io={}
    context.lex_io[context.node_id]={'inputs':summary(values),'outputs':summary(outputs)}
    return result


def prepare_lex(_task, params, _services):
    validate_script(params)
    if params.get('approved') != signature(params):
        raise ValueError('LEX 脚本尚未授权或已修改。请双击节点，在 LEX 工作台试跑并授权此版本。')
    return {'signature':signature(params)}


def segment_example(registry):
    from .graph import empty_graph, new_node
    if 'text.segment' not in catalog(registry):
        raise ValueError('请先启用智能文案分段插件。')
    node = new_node(registry.definitions[KIND], (80,80))
    node['params'].update(code='def main(inputs, ctx):\n'
        '    result = ctx.text.segment(inputs.text, duration_mode="10")\n'
        '    print(f"共 {result[\'count\']} 段")\n'
        '    return {"segments": result["segments"]}\n',
        inputs=[{**INPUTS[0], 'default':'先核对第一段的原文，再检查下一段的朗读时间。'
                   '这个示例不改写原文，只调用现有的智能文案分段功能。'}],
        outputs=[{'id':'out_segments','name':'segments','title':'分段列表','type':'list','required':True}])
    return {**empty_graph(),'nodes':[node],'output_node':node['id']}


def summary(values):
    def compact(value):
        if value is None: return '（无）'
        if isinstance(value,(str,float,int,bool)): return str(value)[:240]
        if hasattr(value,'cues'): return f'{len(value.cues)} 条字幕 · {value.timing}'
        if isinstance(value,(list,tuple)):
            return f'{len(value)} 项'+(' · '+str(getattr(value[0],'title',value[0]))[:100] if value else '')
        return type(value).__name__
    return {k:compact(v) for k,v in values.items()}


def register_lex_node(registry):
    registry.register('core',NodeDefinition(KIND,'LEX · 插件脚本',category='Python 原生/自定义代码',
        parameters=(NodeParameter('code','脚本','object',STARTER),
                    NodeParameter('inputs','输入','object',INPUTS),NodeParameter('outputs','输出','object',OUTPUTS),
                    NodeParameter('timeout','最长执行秒数','integer',30,1,600),
                    NodeParameter('memory','进程组内存上限(MB)','integer',512,64,32768),
                    NodeParameter('approved','本地授权',default='',required=False)),
        input_factory=lambda p:ports(p,'inputs'),output_factory=lambda p:ports(p,'outputs'),
        build=run_lex, prepare=prepare_lex,validate_parameters=validate_script, execution='compute', lex_preview_safe=True,
        description='双击打开 LEX 工作台。main(inputs, ctx) 返回声明的输出字典；左侧目录列出注册节点及其调用方式。'))
