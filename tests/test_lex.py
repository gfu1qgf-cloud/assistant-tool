import copy
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from model.node_workflow.code_node import clear_code_approvals, signature
from model.node_workflow.contracts import NodeDefinition, NodePort
from model.node_workflow.graph import NodeRegistry, evaluate_graph, new_node, register_core
from model.node_workflow.function_library import node_function
from model.node_workflow.lex import KIND, LexExposure, catalog, describe, describe_nodes, segment_example, validate_trial
from model.node_workflow.preview import run_preview
from model.node_workflow.tasks import prepare_job
from model.node_workflow.scope import initialize_execution
from app_plugins.builtin.script_segmenter.nodes import segment_node


class Context:
    task = None

    def __init__(self):
        self.messages = []

    def report(self, text, _progress=None):
        self.messages.append(text)

    def is_canceled(self):
        return False

    def check_canceled(self):
        pass


class LexTests(unittest.TestCase):
    def setUp(self):
        self.registry = NodeRegistry()
        register_core(self.registry)
        self.registry.register('script_segmenter', segment_node())
        self.graph = segment_example(self.registry)
        self.node = self.graph['nodes'][0]

    def payload(self):
        frozen, _ = prepare_job(self.graph, self.registry, None, None, root_id=self.node['id'])
        return {**frozen, 'preview_node': self.node['id']}

    def approve(self):
        params = self.node['params']
        params['approved'] = signature(params)

    def test_real_child_invokes_segmenter_and_frozen_script(self):
        self.approve()
        frozen = self.payload()
        self.node['params']['code'] = 'raise RuntimeError("edit not in queued snapshot")'
        context = Context()
        result = run_preview(frozen, context, registry=self.registry)
        self.assertIn('段', result['text'])
        self.assertIn('先核对第一段', result['text'])
        self.assertIn('LEX 输出', '\n'.join(context.messages))
        self.assertEqual(result['lex_io']['inputs']['text'], self.node['params']['inputs'][0]['default'])

    def test_contract_is_opt_in_filtered_and_rejects_duplicate(self):
        self.registry.register('test', NodeDefinition('test.private', '私有节点',
            build=lambda *_: {'value': 'not exposed'}, outputs=(NodePort('value', '值', 'text'),)))
        self.registry.register('test', NodeDefinition('test.line', '行模式',
            build=lambda *_: {'value': 'scope'}, outputs=(NodePort('value', '值', 'text'),),
            execution_scope='line', lex=LexExposure('test.scope')))
        self.assertNotIn('test.scope', catalog(self.registry, 'detail'))
        self.assertIn('test.scope', catalog(self.registry, 'line'))
        self.assertNotIn('test.private', catalog(self.registry, 'line'))
        arguments = {item['name']:item for item in next(d for d in describe(self.registry) if d['name']=='text.segment')['args']}
        self.assertIn('10', arguments['duration_mode']['choices'])
        with self.assertRaisesRegex(ValueError, '唯一'):
            self.registry.register('test', NodeDefinition('test.duplicate','重复',
                build=lambda *_: {'value':'duplicate'}, outputs=(NodePort('value','值','text'),),
                lex=LexExposure('text.segment')))

    def test_error_line_and_import_drops_approval(self):
        self.node['params']['code'] = 'def main(inputs, ctx):\n    return ctx.text.segment(inputs.text, duration_mode="90")\n'
        self.approve()
        with self.assertRaisesRegex(ValueError, r'LEX 第 2 行.*时长规则'):
            run_preview(self.payload(), Context(), registry=self.registry)
        imported = copy.deepcopy(self.graph)
        clear_code_approvals(imported)
        self.assertFalse(imported['nodes'][0]['params']['approved'])

    def test_timeout(self):
        self.node['params'].update(timeout=1,code='def main(inputs, ctx):\n    while True: pass\n')
        self.approve()
        with self.assertRaisesRegex(ValueError, '运行超时'):
            run_preview(self.payload(), Context(), registry=self.registry)

    def test_plain_function_registration_is_enough_and_disabled_plugin_disappears(self):
        @node_function(kind='fixture.double',title='双倍',
                       inputs=(NodePort('value','数值','number'),),
                       outputs=(NodePort('value','结果','number'),))
        def double(value):
            return value*2
        self.registry.register_function('fixture',double)
        self.node['params']['code']='def main(inputs, ctx):\n    return {"segments": [ctx.fixture.double(7)]}\n'
        self.approve()
        result=run_preview(self.payload(),Context(),registry=self.registry)
        self.assertIn('14',result['text'])
        entries={n['kind']:n for n in describe_nodes(self.registry,'detail')}
        self.assertEqual(entries['fixture.double']['api']['name'],'fixture.double')
        disabled=self.registry.subset(lambda plugin:plugin!='fixture')
        self.assertNotIn('fixture.double',catalog(disabled))
        self.assertFalse(any(n['owner']=='fixture' for n in describe_nodes(disabled,'detail')))

    def test_trial_blocks_preparation_and_build_while_production_still_uses_original_node(self):
        prep=Mock(return_value={})
        build=Mock(return_value={'text':'只在正常流程返回'})
        self.registry.register('fixture',NodeDefinition('fixture.ai','付费 AI',prepare=prep,build=build,
            outputs=(NodePort('text','回答','text'),)))
        paid=new_node(self.registry.definitions['fixture.ai'])
        self.graph['nodes'].append(paid)
        self.graph['connections'].append([paid['id'],'text',self.node['id'],'in_text'])
        self.approve()
        item=next(n for n in describe_nodes(self.registry,'detail') if n['kind']=='fixture.ai')
        self.assertIsNone(item['api'])
        self.assertIn('仅工作流',item['status'])
        with self.assertRaisesRegex(ValueError,'上游.*付费 AI'):
            self.payload()
        prep.assert_not_called(); build.assert_not_called()
        with self.assertRaisesRegex(ValueError,'上游.*付费 AI'):
            run_preview({'graph':self.graph,'preview_node':self.node['id']},Context(),registry=self.registry)
        build.assert_not_called()
        box=new_node(self.registry.definitions['core.py_data'])
        sink=new_node(self.registry.definitions['core.py_output'])
        self.graph['nodes'].extend((box,sink))
        self.graph['connections'].extend(([self.node['id'],'out_segments',box['id'],'value'],
                                           [box['id'],'value',sink['id'],'value']))
        self.graph['output_node']=sink['id']
        frozen,_=prepare_job(self.graph,self.registry,None,None)
        context=Context()
        initialize_execution(frozen,context)
        context.prepared=frozen['prepared']
        result=evaluate_graph(frozen['graph'],self.registry,context)
        prep.assert_called_once()
        build.assert_called_once()
        self.assertEqual(result['value'].value,['只在正常流程返回'])

    def test_trial_blocks_ordinary_python_file_writes(self):
        with tempfile.TemporaryDirectory() as temp:
            target=Path(temp)/'must-not-exist.txt'
            self.node['params']['code']=f'def main(inputs, ctx):\n    open({str(target)!r}, "w")\n'
            self.approve()
            with self.assertRaisesRegex(ValueError, '试跑是只读'):
                run_preview(self.payload(), Context(), registry=self.registry)
            self.assertFalse(target.exists())

    def test_real_ai_speech_and_drive_nodes_listed_but_blocked_from_lex_trial(self):
        from app_plugins.builtin.ai_model_client import nodes as ai
        from app_plugins.builtin.speech_workflow import KIND as SPEECH, register_speech_node
        from app_plugins.builtin.google_drive_browser.google_nodes import register_google_nodes

        for owner, register in [('ai_model_client',ai.register_nodes), ('task_audio_subtitle',register_speech_node),
                                ('google_drive_browser',register_google_nodes)]:
            register(SimpleNamespace(register_node=lambda d:self.registry.register(owner,d),
                                     register_google_authorization=Mock(),ai_workflows=Mock()))
        entries={node['kind']:node for node in describe_nodes(self.registry,'detail')}
        self.assertEqual(set(entries),set(self.registry.definitions))
        for kind in (ai.KIND,SPEECH,'google_drive_browser.drive_mkdir'):
            with self.subTest(kind=kind):
                self.assertIsNone(entries[kind]['api'])
                self.assertIsNotNone(self.registry.definitions[kind].prepare)
                upstream=new_node(self.registry.definitions[kind])
                with self.assertRaisesRegex(ValueError,'上游.*'+entries[kind]['title']):
                    validate_trial({'nodes':[upstream,self.node]},self.registry,self.node['id'],
                                   [upstream['id'],self.node['id']])

    def test_trial_blocks_python_network_calls(self):
        self.node['params']['code']='def main(inputs, ctx):\n    import socket\n    socket.getaddrinfo("example.invalid", 80)\n'
        self.approve()
        with self.assertRaisesRegex(ValueError,'离线安全模式已阻止'):
            run_preview(self.payload(),Context(),registry=self.registry)


if __name__ == '__main__':
    unittest.main()
