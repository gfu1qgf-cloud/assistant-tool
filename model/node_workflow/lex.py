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
_PARAM_TYPES = {'text':'text', 'choice':'text', 'integer':'integer', 'number':'number', 'boolean':'boolean',
                'float':'float', 'color':'color'}


@dataclass(frozen=True)
class LexExposure:
    name: str
    # Only pure computation and deferred plans are exported in v1.
    # An adapter can narrow a complex node to a stable, preview-safe signature.
    adapter: object = None


def fields(definition):
    exposure = definition.lex
    if exposure.adapter is None:
        return [(p.key, p.data_type, p.required, None, p.title, (), p.multiple, False)
                for p in definition.inputs] + [
            (p.key, _PARAM_TYPES[p.kind], False, p.default, p.title, tuple(k for k, _ in p.choices), False, False)
            for p in definition.parameters]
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
        if (definition.prepare or definition.input_factory or definition.output_factory or definition.select_input
                or any(p.kind not in _PARAM_TYPES for p in definition.parameters)
                or set(p.key for p in definition.inputs) & set(p.key for p in definition.parameters)):
            raise ValueError('该节点需要显式注册一个预览安全的 LEX 适配器。')
    else:
        parameters = inspect.signature(exposure.adapter).parameters
        if ('context' not in parameters or any(p.kind not in (p.POSITIONAL_OR_KEYWORD,p.KEYWORD_ONLY)
                or p.name != 'context' and (not isinstance(p.annotation,tuple) or len(p.annotation)!=2)
                for p in parameters.values())):
            raise ValueError('LEX 适配器必须声明 context 和参数的 (类型, 说明)。')
    values = fields(definition)
    json.dumps(values, allow_nan=False)
    if any(not key.isidentifier() or keyword.iskeyword(key) or dtype not in TYPES or not isinstance(label,str)
           for key,dtype,_,_,label,*_ in values) or any(p.data_type not in TYPES for p in definition.outputs):
        raise ValueError('LEX 参数需使用公共数据类型，且名称不能是 Python 保留字。')


def catalog(registry, mode='detail'):
    return {d.lex.name:d for d in registry.definitions.values()
            if d.lex is not None and d.execution_scope in {'any', mode}}


def describe(registry, mode='detail'):
    return [{'name': name, 'title': d.title, 'description':d.description, 'version':d.version,
             'args':[dict(name=k,type=t,required=r,default=v,description=h,choices=c,multiple=m,keyword_only=o)
                     for k,t,r,v,h,c,m,o in fields(d)],
             'outputs':[dict(name=p.key,type=p.data_type,description=p.title) for p in d.outputs]}
            for name,d in sorted(catalog(registry,mode).items())]


def dispatch(definition, args, kwargs, context):
    schema=fields(definition)
    positional=[p[0] for p in schema if not p[-1]]
    if not isinstance(args,list) or not isinstance(kwargs,dict) or len(args)>len(positional):
        raise TypeError('LEX 调用参数格式无效。')
    bound=dict(zip(positional,args))
    if set(bound)&set(kwargs) or set(kwargs)-{p[0] for p in schema}:
        raise TypeError('参数重复或未声明。')
    bound.update(kwargs)
    for key,dtype,required,default,title,choices,multiple,_ in schema:
        if key not in bound: bound[key]=copy.deepcopy(default)
        value=bound[key]
        if required and value is None: raise ValueError('缺少必填参数：'+key)
        if choices and value not in choices: raise ValueError(f'{title} 只接受 {", ".join(choices)}')
        if multiple and value is not None:
            if not isinstance(value,(tuple,list)): raise TypeError('参数需要列表：'+key)
            bound[key]=tuple(check_value(item,dtype,key) for item in value)
        else:
            bound[key]=check_value(value,dtype,key)
    from .mutexes import node_mutex
    context.check_canceled()
    with node_mutex(definition.mutex,context):
        if definition.lex.adapter is None:
            inputs={p.key:bound[p.key] for p in definition.inputs}
            params={p.key:bound[p.key] for p in definition.parameters}
            if definition.validate_parameters: definition.validate_parameters(params)
            result=definition.build(inputs,params,context)
        else:
            result=definition.lex.adapter(context=context,**bound)
    context.check_canceled()
    if not isinstance(result,dict): raise TypeError('LEX 能力必须返回声明的输出。')
    values={}
    for p in definition.outputs:
        value=result.get(p.key)
        if value is None and p.required: raise ValueError('能力未返回：'+p.key)
        values[p.key]=check_value(value,p.data_type,p.key)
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
        build=run_lex, prepare=prepare_lex,validate_parameters=validate_script, execution='compute',
        description='双击打开 LEX 工作台。main(inputs, ctx) 返回声明的输出字典。只有插件主动公开的能力可从 ctx 调用。'))
