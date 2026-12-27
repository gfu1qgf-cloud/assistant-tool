import json
import os
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from PySide6.QtWebEngineWidgets import QWebEngineView  # Initialize before QApplication.
from qt_compat import QtCore, QtTest, QtWidgets

from PYUI.lex_studio import ASSETS
from PYUI.node_workspace import NodeWorkspace
from model.BackgroundTasks import BackgroundTaskManager
from model.node_workflow.graph import NodeRegistry, register_core
from model.node_workflow.contracts import NodeDefinition, NodePort
from model.node_workflow.lex import segment_example
from app_plugins.builtin.script_segmenter.nodes import segment_node
from app_plugins.builtin.batch_text_video.workflow_layers import layer_node
from app_plugins.builtin.batch_text_video.workflow_timing import timing_node


class LexReleaseAssetTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("ASSISTANTTOOL_REQUIRE_LEX_EDITOR") == "1", "仅在发行构建强制校验")
    def test_release_environment_has_nonoptional_local_editor(self):
        for resource in ("LICENSE", "ThirdPartyNotices.txt", "vs/loader.js", "vs/editor/editor.main.js"):
            self.assertTrue((ASSETS / "vendor" / resource).is_file(), resource)
        self.assertEqual((ASSETS / "vendor" / "VERSION").read_text().strip(), "0.52.2")


@unittest.skipUnless((ASSETS/'vendor/vs/loader.js').is_file(), '需要已校验的离线 Monaco 编辑器')
class LexStudioTests(unittest.TestCase):
    def test_actual_monaco_completion_signature_edit_and_save(self):
        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        registry=NodeRegistry()
        register_core(registry)
        registry.register('script_segmenter',segment_node())
        registry.register('batch_text_video',layer_node('text'))
        registry.register('batch_text_video',timing_node())
        registry.register('fixture',NodeDefinition('fixture.drive_write','网盘 · 写入',
            outputs=(NodePort('value','结果','text'),),
            build=lambda *_: self.fail('目录或试跑不应触发写入')))
        graph=segment_example(registry)
        node=graph['nodes'][0]
        manager=BackgroundTaskManager()
        parent=NodeWorkspace(SimpleNamespace(available_nodes=lambda: registry,background_tasks=manager,
            main_window=SimpleNamespace(appendLog=lambda *_args,**_kwargs:None)))
        parent.replace_graph(graph)
        parent.open_lex(node['id'])
        studio=parent.lex_windows[node['id']]

        def between(predicate, maximum=10):
            end=time.monotonic()+maximum
            while time.monotonic()<end:
                app.processEvents()
                result=predicate()
                if result: return result
                time.sleep(.025)
            self.fail('编辑器事件超时；状态：'+studio.status.text())

        def js(script):
            values=[]
            studio.web.page().runJavaScript(script,lambda value: values.append(value))
            between(lambda:bool(values))
            return values[0]

        try:
            between(lambda:studio.editor_ready,20)
            studio.list_capabilities('网盘 · 写入')
            self.assertIn('仅工作流',studio.help.toPlainText())
            self.assertIn('节点输出',studio.help.toPlainText())
            studio.only_callable.setChecked(True)
            studio.list_capabilities('网盘 · 写入')
            self.assertEqual(studio.capabilities.topLevelItemCount(),0)
            for prefix, expected in [('ctx.core.py_json_p','py_json_parse'),('ctx.batch_text_video.','display_window')]:
                js(f"lexEditor.setValue('{prefix}'); lexEditor.setPosition({{lineNumber:1,column:{len(prefix)+1}}});"
                   "lexEditor.trigger('test','editor.action.triggerSuggest',{});")
                between(lambda:expected in (js("document.querySelector('.suggest-widget.visible')?.innerText || ''") or ''))
            call='ctx.batch_text_video.display_window('
            js(f"lexEditor.setValue('{call}'); lexEditor.setPosition({{lineNumber:1,column:{len(call)+1}}});"
               "lexEditor.trigger('test','editor.action.triggerParameterHints',{});")
            between(lambda:'enter_duration' in (js("document.querySelector('.parameter-hints-widget.visible')?.innerText || ''") or ''))
            js("lexEditor.setValue('ctx.text.'); lexEditor.setPosition({lineNumber:1,column:10});"
               "lexEditor.trigger('test','editor.action.triggerSuggest',{});")
            completion=between(lambda:js("document.querySelector('.suggest-widget.visible')?.innerText || ''"))
            self.assertIn('segment',completion)
            js("lexEditor.setValue('ctx.text.segment('); lexEditor.setPosition({lineNumber:1,column:18});"
               "lexEditor.trigger('test','editor.action.triggerParameterHints',{});")
            help_text=between(lambda:js("document.querySelector('.parameter-hints-widget.visible')?.innerText || ''"))
            self.assertIn('duration_mode',help_text)
            self.assertIn('words_per_minute',help_text)
            source = ('def main(inputs, ctx):\n'
                      '    title = ctx.core.py_json_parse(\'"LEX"\').value\n'
                      '    layers = ctx.video.text_layer(title)\n'
                      '    ops = ctx.batch_text_video.display_window([layers], start=0, end=1)\n'
                      '    return {"segments": [inputs.text, ops[0].name]}\n')
            js('lexEditor.setValue('+json.dumps(source)+');')
            between(lambda:'[inputs.text, ops[0].name]' in studio.source)
            studio.save_button.click()
            between(lambda:parent.graph['nodes'][0]['params']['code']==studio.source)
            actual=parent.graph['nodes'][0]['params']
            self.assertEqual(actual['code'],studio.source)
            self.assertFalse(actual['approved'])
            with patch.object(QtWidgets.QMessageBox,'question',return_value=QtWidgets.QMessageBox.StandardButton.Yes):
                js('lexEditor.focus()')
                QtTest.QTest.keyClick(studio.web.focusProxy() or studio.web,QtCore.Qt.Key.Key_F5)
                between(lambda:studio.status.text().startswith('试跑完成'),20)
            self.assertIn('先核对第一段',studio.console.toPlainText())
            self.assertIn('batch_text_video.display_window',studio.console.toPlainText())
            js("lexEditor.setValue('def main(inputs, ctx):\\n    raise ValueError(\"试跑错误\")\\n');")
            between(lambda:'试跑错误' in studio.source)
            with patch.object(QtWidgets.QMessageBox,'question',return_value=QtWidgets.QMessageBox.StandardButton.Yes):
                studio.run_button.click()
                between(lambda:'LEX 第 2 行' in studio.console.toPlainText(),20)
            between(lambda:js("monaco.editor.getModelMarkers({owner:'lex'}).some(x=>x.startLineNumber===2)"))
        finally:
            # Do not surface a blocking prompt after a failed assertion.
            studio.saved['code']=studio.source
            studio.params=dict(studio.saved)
            studio.close()
            parent.close()
            app.processEvents()


if __name__ == '__main__':
    unittest.main()
