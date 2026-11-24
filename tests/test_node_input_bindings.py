import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from qt_compat import QtCore, QtWidgets
from model.BackgroundTasks import BackgroundTaskManager, TaskRunContext
from model.node_workflow.contracts import NodeDefinition, NodeParameter, NodePort
from model.node_workflow.graph import GraphError, NodeRegistry, empty_graph, evaluate_graph, new_node, register_core


class InputBindingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.registry = NodeRegistry()
        register_core(self.registry)
        self.report = Mock()
        self.context = TaskRunContext(threading.Event(), self.report, lambda *_: None)

    def node(self, kind, **params):
        node = new_node(self.registry.definitions[kind])
        node['params'].update(params)
        return node

    def graph(self, source, target, out, inp):
        graph = empty_graph()
        graph.update(nodes=[source, target], connections=[[source['id'], out, target['id'], inp]])
        return graph

    def test_bad_binding_cannot_register(self):
        with self.assertRaisesRegex(ValueError, '参数绑定'):
            self.registry.register('demo', NodeDefinition('demo.bad', 'Bad',
                inputs=(NodePort.bound('x', 'x', 'text', 'typo'),),
                parameters=(NodeParameter('value', 'Value'),), build=lambda *_: {}))

    def test_runtime_uses_wired_zero_and_reports_missing_value_without_using_default(self):
        target = self.node('core.fit', value=.5)
        source = self.node('core.number', value=0)
        graph = self.graph(source, target, 'number', 'value')
        self.assertEqual(evaluate_graph(graph, self.registry, self.context, root_id=target['id'])['number'], 0)
        self.assertEqual(target['params']['value'], .5)
        self.registry.register('demo', NodeDefinition('demo.empty', 'Empty',
            outputs=(NodePort('number', 'Number', 'number'),), build=lambda *_: {'number': None}))
        graph = self.graph(self.node('demo.empty'), target, 'number', 'value')
        with self.assertRaisesRegex(GraphError, '已接线，但上游没有提供值'):
            evaluate_graph(graph, self.registry, self.context, root_id=target['id'])

    def test_condition_does_not_reject_unused_wired_value(self):
        self.registry.register('demo', NodeDefinition('demo.empty', 'Empty',
            outputs=(NodePort('color', 'Color', 'color'),), build=lambda *_: {}))
        target = self.node('core.text_palette', family='random')
        graph = self.graph(self.node('demo.empty'), target, 'color', 'base')
        self.assertIn('text', evaluate_graph(graph, self.registry, self.context, root_id=target['id']))
        target['params']['family'] = 'custom'
        with self.assertRaisesRegex(GraphError, '已接线'):
            evaluate_graph(graph, self.registry, self.context, root_id=target['id'])

    def test_print_is_typed_and_bounded_without_modifying_value(self):
        source = self.node('core.text', text='甲\n' + '乙' * 5000)
        target = self.node('core.print', label='测试\n标签')
        graph = self.graph(source, target, 'text', 'value')
        self.assertEqual(evaluate_graph(graph, self.registry, self.context, root_id=target['id'])['value'], source['params']['text'])
        printed, = [args.args[0] for args in self.report.call_args_list if args.args[0].startswith('[Print]')]
        self.assertIn('测试 标签', printed)
        self.assertNotIn('\n', printed)
        self.assertLess(len(printed), 400)
        self.context._workflow_print_count = 200
        for _ in range(3):
            self.assertEqual(evaluate_graph(graph, self.registry, self.context, root_id=target['id'])['value'],
                             source['params']['text'])
        suppressed = [args.args[0] for args in self.report.call_args_list if '已记录 200 条' in args.args[0]]
        self.assertEqual(len(suppressed), 1)

    def test_constants_search_and_generic_controls_lock_then_restore(self):
        from PYUI.node_catalog import NodePicker
        from PYUI.node_workspace import NodeWorkspace
        picker = NodePicker(self.registry)
        self.addCleanup(picker.deleteLater)
        picker.filter('常量')
        ids = {item.data(0, QtCore.Qt.ItemDataRole.UserRole) for item, _ in picker.entries if not item.isHidden()}
        self.assertTrue({'core.text', 'core.number', 'core.integer', 'core.float', 'core.boolean', 'core.directory'} <= ids)
        window = QtWidgets.QWidget()
        window.appendLog = Mock()
        tasks = BackgroundTaskManager()
        host = SimpleNamespace(main_window=window, background_tasks=tasks, available_nodes=lambda: self.registry)
        workspace = NodeWorkspace(host)
        self.addCleanup(tasks.shutdown)
        self.addCleanup(tasks.deleteLater)
        self.addCleanup(window.deleteLater)
        self.addCleanup(workspace.deleteLater)
        source, target = self.node('core.number'), self.node('core.fit', value=.25)
        graph = empty_graph()
        graph.update(nodes=[source, target])
        workspace.replace_graph(graph)
        workspace.scene.nodes[target['id']].setSelected(True)

        def control(key):
            return workspace.inspector.widget().findChild(QtWidgets.QWidget, 'node_parameter_' + key)

        self.assertTrue(control('value').isEnabled())
        self.assertEqual(control('value').value(), .25)
        scene = workspace.scene
        scene.port_pressed(scene.nodes[source['id']].ports[(True, 'number')])
        scene.port_pressed(scene.nodes[target['id']].ports[(False, 'value')])
        workspace.flush_canvas_changes()
        self.assertFalse(control('value').isEnabled())
        self.assertIn('由连线提供', control('value').toolTip())
        self.assertTrue(control('source_max').isEnabled())
        workspace.undo()
        self.assertTrue(control('value').isEnabled())
        self.assertEqual(control('value').value(), .25)
