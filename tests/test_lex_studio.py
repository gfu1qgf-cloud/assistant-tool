import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from PySide6.QtWebEngineWidgets import QWebEngineView  # Initialize before QApplication.
from qt_compat import QtCore, QtWidgets

from PYUI.lex_studio import ASSETS
from PYUI.node_workspace import NodeWorkspace
from model.BackgroundTasks import BackgroundTaskManager
from model.node_workflow.graph import NodeRegistry, register_core
from model.node_workflow.lex import segment_example
from app_plugins.builtin.script_segmenter.nodes import segment_node


@unittest.skipUnless((ASSETS/'vendor/vs/loader.js').is_file(), '需要已校验的离线 Monaco 编辑器')
class LexStudioTests(unittest.TestCase):
    def test_actual_monaco_completion_signature_edit_and_save(self):
        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        registry=NodeRegistry()
        register_core(registry)
        registry.register('script_segmenter',segment_node())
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
            js("lexEditor.setValue('ctx.text.'); lexEditor.setPosition({lineNumber:1,column:10});"
               "lexEditor.trigger('test','editor.action.triggerSuggest',{});")
            completion=between(lambda:js("document.querySelector('.suggest-widget.visible')?.innerText || ''"))
            self.assertIn('segment',completion)
            js("lexEditor.setValue('ctx.text.segment('); lexEditor.setPosition({lineNumber:1,column:18});"
               "lexEditor.trigger('test','editor.action.triggerParameterHints',{});")
            help_text=between(lambda:js("document.querySelector('.parameter-hints-widget.visible')?.innerText || ''"))
            self.assertIn('duration_mode',help_text)
            self.assertIn('words_per_minute',help_text)
            js("lexEditor.setValue('def main(inputs, ctx):\\n    return {\"segments\": [inputs.text]}\\n');")
            between(lambda:'[inputs.text]' in studio.source)
            studio.save_button.click()
            between(lambda:parent.graph['nodes'][0]['params']['code']==studio.source)
            actual=parent.graph['nodes'][0]['params']
            self.assertEqual(actual['code'],studio.source)
            self.assertFalse(actual['approved'])
            with patch.object(QtWidgets.QMessageBox,'question',return_value=QtWidgets.QMessageBox.StandardButton.Yes):
                studio.run_button.click()
                between(lambda:studio.status.text().startswith('试跑完成'),20)
            self.assertIn('先核对第一段',studio.console.toPlainText())
            js("lexEditor.setValue('def main(inputs, ctx):\\n    raise ValueError(\"试跑错误\")\\n');")
            between(lambda:'试跑错误' in studio.source)
            with patch.object(QtWidgets.QMessageBox,'question',return_value=QtWidgets.QMessageBox.StandardButton.Yes):
                studio.run_button.click()
                between(lambda:'LEX 第 2 行' in studio.console.toPlainText(),20)
            between(lambda:js("monaco.editor.getModelMarkers({owner:'lex'}).some(x=>x.startLineNumber===2)"))
        finally:
            # Do not surface a blocking prompt after a failed assertion.
            studio.saved['code']=studio.source
            studio.close()
            parent.close()
            app.processEvents()


if __name__ == '__main__':
    unittest.main()
