"""Parity with exact commits and a structural no-full-scans drag regression."""
import random
import time
import unittest
from unittest.mock import patch

from qt_compat import QtCore, QtTest, QtWidgets
from PYUI.node_graph_canvas import NodeScene, NodeView
from model.node_workflow.contracts import NodeDefinition, NodePort
from model.node_workflow.editing import connection_candidate
from model.node_workflow.graph import MAX_NODES, NodeRegistry, empty_graph, new_node, register_core
from model.node_workflow.wire_compatibility import WireCompatibility

QTest = QtTest.QTest


def registry_for_test():
    registry = NodeRegistry()
    register_core(registry)
    def add(name, inputs, outputs):
        registry.register('test', NodeDefinition('test.' + name, name, inputs, outputs, build=lambda *_: {}))
    for kind in ('text', 'video', 'integer', 'number', 'float'):
        add(kind, (NodePort('value', '入', kind),), (NodePort('value', '出', kind),))
    add('fan', (NodePort('value', '任意', 'any', multiple=True, type_group='value'),),
        (NodePort('value', '任意', 'any', type_group='value'),))
    add('dense', tuple(NodePort('i' + str(i), '输入', 'video' if i % 2 == 0 else 'text') for i in range(12)),
        tuple(NodePort('o' + str(i), '输出', 'video' if i % 2 == 0 else 'text') for i in range(12)))
    return registry


def record(registry, key, kind, position=(0, 0), **params):
    node = new_node(registry.definitions[kind], position)
    node['id'] = key
    node['params'].update(params)
    return node


class CompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.registry = registry_for_test()

    def compare(self, graph, *, replacing=()):
        ports = [(node['id'], out, pin.key) for node in graph['nodes']
                 for out in (False, True)
                 for pin in (self.registry.definitions[node['kind']].output_ports(node['params']) if out
                             else self.registry.definitions[node['kind']].input_ports(node['params']))]
        for anchor in ports:
            index = WireCompatibility(graph, self.registry, anchor, replacing)
            for other in ports:
                if anchor[1] == other[1]:
                    self.assertFalse(index.accepts(other))
                    continue
                a, b = (anchor, other) if anchor[1] else (other, anchor)
                try:
                    connection_candidate(graph, self.registry, (a[0], a[2]), (b[0], b[2]), replacing=replacing)
                except ValueError:
                    exact = False
                else:
                    exact = True
                self.assertEqual(index.accepts(other), exact, (anchor, other, graph['connections'], replacing))

    def test_inference_single_replacement_multiple_and_feedback_match_commit(self):
        nodes = [record(self.registry, name, kind, **params)
            for name, kind, params in (
                ('text', 'test.text', {}), ('video', 'test.video', {}),
                ('integer', 'test.integer', {}), ('number', 'test.number', {}), ('float', 'test.float', {}),
                ('switch', 'core.reroute', {}), ('fan', 'test.fan', {}),
                ('b1', 'core.loop_begin', {'feedback': 'yes'}), ('b2', 'core.loop_begin', {'feedback': 'yes'}),
                ('e1', 'core.loop_end', {}), ('e2', 'core.loop_end', {}), ('block_link', 'core.reroute', {}))]
        edges = [['text', 'value', 'switch', 'value'], ['integer', 'value', 'number', 'value'],
                 ['number', 'value', 'fan', 'value'], ['b1', 'block', 'block_link', 'value'],
                 ['block_link', 'value', 'e1', 'block'], ['b2', 'block', 'e2', 'block'],
                 ['video', 'value', 'e1', 'result'], ['text', 'value', 'e2', 'result']]
        graph = {**empty_graph(), 'nodes': nodes, 'connections': edges}
        self.compare(graph)
        self.compare(graph, replacing=(edges[0],))
        self.compare(graph, replacing=(edges[4],))

    def test_mixed_existing_graphs_match_commit_for_both_drag_directions(self):
        rng = random.Random(501)
        kinds = ('test.text', 'test.video', 'test.integer', 'test.number', 'test.float', 'test.fan', 'core.reroute')
        for _ in range(20):
            kinds_in_use = [rng.choice(kinds) for i in range(9)]
            nodes = [record(self.registry, str(i), kind) for i, kind in enumerate(kinds_in_use)]
            graph = {**empty_graph(), 'nodes': nodes, 'connections': []}
            for _j in range(16):
                a, b = rng.sample(range(len(nodes)), 2)
                try:
                    graph['connections'] = connection_candidate(
                        graph, self.registry, (str(a), 'value'), (str(b), 'value'))
                except ValueError:
                    pass
            self.compare(graph)
            if graph['connections']:
                self.compare(graph, replacing=(rng.choice(graph['connections']),))


class HighlightTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.registry = registry_for_test()

    def test_highlight_rewire_cancel_and_commit(self):
        a = record(self.registry, 'a', 'test.video', (0, 0))
        b = record(self.registry, 'b', 'test.video', (450, 0))
        c = record(self.registry, 'c', 'test.text', (450, 200))
        d = record(self.registry, 'd', 'test.video', (900, 0))
        edge = ['a', 'value', 'b', 'value']
        graph = {**empty_graph(), 'nodes': [a, b, c, d], 'connections': [edge]}
        scene = NodeScene(graph, self.registry)
        origin = scene.nodes['a'].ports[(True, 'value')]
        good = scene.nodes['d'].ports[(False, 'value')]
        bad = scene.nodes['c'].ports[(False, 'value')]
        same_side = scene.nodes['c'].ports[(True, 'value')]
        scene.begin_wire(origin, replacing=(edge,))
        self.assertEqual([p.wire_hint for p in (origin, good, bad, same_side)], ['ready', 'ready', 'dim', 'dim'])
        self.assertEqual(bad.pin_color().name(), '#647280')
        scene.move_wire(good.scenePos())
        self.assertIs(scene.snap_target, good)
        self.assertEqual(good.snap_state, 'valid')
        scene.move_wire(bad.scenePos())
        self.assertIsNone(scene.snap_target)
        self.assertFalse(good.snap_state)
        scene.finish_wire(bad.scenePos())
        self.assertIsNone(scene.pending)
        self.assertTrue(all(not p.wire_hint for node in scene.nodes.values() for p in node.ports.values()))
        self.assertEqual(graph['connections'], [edge])
        scene.begin_wire(origin, replacing=(edge,))
        scene.finish_wire(good.scenePos())
        self.assertIsNone(scene.wire)
        self.assertEqual(graph['connections'], [['a', 'value', 'd', 'value']])
        scene.refresh_timer.stop()

    def test_real_mouse_drag_snaps_then_restores_colors_after_commit(self):
        a = record(self.registry, 'a', 'test.video', (0, 0))
        b = record(self.registry, 'b', 'test.video', (450, 0))
        c = record(self.registry, 'c', 'test.text', (450, 200))
        graph = {**empty_graph(), 'nodes': [a, b, c]}
        scene = NodeScene(graph, self.registry)
        view = NodeView(scene)
        view.resize(920, 560)
        view.show()
        view.centerOn(scene.sceneRect().center())
        self.app.processEvents()
        try:
            origin = scene.nodes['a'].ports[(True, 'value')]
            good = scene.nodes['b'].ports[(False, 'value')]
            bad = scene.nodes['c'].ports[(False, 'value')]
            start, end = (view.mapFromScene(p.scenePos()) for p in (origin, good))
            left = QtCore.Qt.MouseButton.LeftButton
            QTest.mousePress(view.viewport(), left, pos=start)
            self.assertEqual(bad.wire_hint, 'dim')
            QTest.mouseMove(view.viewport(), end)
            self.assertIs(scene.snap_target, good)
            self.assertEqual(good.pin_color().name(), '#f4f8ff')
            QTest.mouseRelease(view.viewport(), left, pos=end)
            self.assertEqual(graph['connections'], [['a', 'value', 'b', 'value']])
            self.assertTrue(all(not pin.wire_hint and not pin.snap_state
                                for node in scene.nodes.values() for pin in node.ports.values()))
        finally:
            scene.refresh_timer.stop()
            view.deleteLater()
            self.app.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)

    def test_nearby_lookup_does_not_scan_pins_on_max_size_graph(self):
        class NoScan(dict):
            def values(self):
                raise AssertionError('鼠标移动不应遍历节点')

        nodes = [record(self.registry, str(i), 'test.dense', (i % 16 * 650, i // 16 * 510))
                 for i in range(MAX_NODES)]
        edges = [[str(i - 1), 'o0', str(i), 'i0'] for i in range(1, len(nodes))]
        graph = {**empty_graph(), 'nodes': nodes, 'connections': edges}
        scene = NodeScene(graph, self.registry)
        view = NodeView(scene)
        view.scale(.35, .35)
        source = scene.nodes['0'].ports[(True, 'o0')]
        good = scene.nodes['1'].ports[(False, 'i0')]
        checkpoints = [good.scenePos() + QtCore.QPointF(12, 0),
                       QtCore.QPointF(-400, -400), QtCore.QPointF(520, 380)]
        self.app.processEvents()
        start = time.perf_counter()
        scene.begin_wire(source)
        begin_ms = (time.perf_counter() - start) * 1000
        self.assertEqual(len(scene._wire_pins), MAX_NODES * 24)
        original = scene.nodes
        scene.nodes = NoScan(original)
        try:
            with patch.object(scene, 'candidate', side_effect=AssertionError('移动时不做全图校验')):
                self.assertIs(scene.nearest_port(checkpoints[0]), good)
                start = time.perf_counter()
                for _i in range(600):
                    for point in checkpoints:
                        scene.move_wire(point)
                move_ms = (time.perf_counter() - start) * 1000
            print(f'WIRE_DRAG nodes={MAX_NODES} ports={MAX_NODES * 24} start_ms={begin_ms:.1f} '
                  f'updates=1800 mean_ms={move_ms / 1800:.3f}', flush=True)
        finally:
            scene.nodes = original
            scene.cancel_wire()
            view.deleteLater()
            self.app.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
