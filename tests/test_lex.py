import copy
import unittest

from model.node_workflow.code_node import clear_code_approvals, signature
from model.node_workflow.contracts import NodeDefinition, NodePort
from model.node_workflow.graph import NodeRegistry, register_core
from model.node_workflow.lex import KIND, LexExposure, catalog, describe, segment_example
from model.node_workflow.preview import run_preview
from model.node_workflow.tasks import prepare_job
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
        arguments = {item['name']:item for item in describe(self.registry)[0]['args']}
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


if __name__ == '__main__':
    unittest.main()
