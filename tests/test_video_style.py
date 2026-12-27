from pathlib import Path
from fractions import Fraction
import os
import tempfile
import threading
import unittest
import numpy as np
from model.node_workflow.artistic_lut import PRESETS, ARTISTIC_LOOKS, artistic_rgb, cube_text
from model.node_workflow.visual_nodes import look_rgb, compile_lut, build_lut, read_cube
from model.node_workflow.graph import NodeRegistry, register_core
from model.BackgroundTasks import TaskRunContext
from app_plugins.builtin.video_style.engine import NativeStylizer, style_native, green_mask, render_one, MODEL
from app_plugins.builtin.video_style.plugin import VideoStylePlugin
from qt_compat import QtWidgets

class VideoStyleTests(unittest.TestCase):
    def test_legacy_and_new_presets(self):
        registry=NodeRegistry();register_core(registry)
        choices=dict(next(p.choices for p in registry.definitions['core.lut'].parameters if p.key=='style'))
        self.assertTrue(all(k in choices for k,_,_ in ARTISTIC_LOOKS))
        self.assertEqual(look_rgb('mono',1,1,1),(1.,1.,1.))
        for k,_,_ in PRESETS:
            for variant in (k,k+'_green'):
                self.assertTrue(all(0<=c<=1 for c in look_rgb(variant,.8,.3,.1)))
            self.assertEqual(artistic_rgb(k+'_green',.1,.8,.1),(.1,.8,.1))
            self.assertNotEqual(artistic_rgb(k,.8,.3,.1),(.8,.3,.1))

    def test_33_cube_and_identity(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'look.cube';p.write_text(cube_text('warm_gold_green',0),encoding='utf8')
            n,rows=read_cube(p)
            self.assertEqual(n,33); self.assertEqual(len(rows),33**3)
            self.assertEqual(rows[0],(0,0,0));self.assertEqual(rows[-1],(1,1,1))
            self.assertEqual(rows[32],(1,0,0))

    def test_neural_entire_native_frame_not_resized(self):
        class Net:
            def setInput(self,x): self.x=x
            def forward(self): return self.x
        frame=np.zeros((481,273,3),np.uint8);frame[:]=(15,180,20)
        net=Net()
        result=style_native(net,frame,.65,True)
        self.assertEqual(net.x.shape,(1,3,484,276))
        self.assertEqual(result.shape,frame.shape)
        np.testing.assert_array_equal(result,frame)

    def test_invalid_model_never_reaches_the_decoder(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as d:
            model=Path(d)/'model.onnx'
            with patch('cv2.dnn.readNetFromONNX') as load:
                for contents in (None,b'incorrect model'):
                    if contents is not None:
                        model.write_bytes(contents)
                    with self.assertRaisesRegex(ValueError,'未安装或校验失败'):
                        NativeStylizer(model,1,False)
                load.assert_not_called()

    def test_no_overwrite(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'source.mp4';p.write_bytes(b'source')
            ctx=TaskRunContext(threading.Event(),lambda *_:None,lambda *_:None)
            with self.assertRaises(ValueError): render_one(p,p,'warm_gold',1,True,ctx)
            self.assertEqual(p.read_bytes(),b'source')

    def test_plugin_registration_and_dialog(self):
        from app_plugins.builtin.video_style.ui import StyleDialog
        app=QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        commands=[]
        class Context:
            def register_command(self,command): commands.append(command)
        plugin=VideoStylePlugin();plugin.register(Context())
        self.assertEqual(len(commands),1)
        dialog=StyleDialog(None)
        self.assertEqual(dialog.mode.count(),7)
        dialog.mode.setCurrentIndex(5)
        self.assertEqual(dialog.strength.value(),65)
        dialog.mode.setCurrentIndex(0)
        self.assertEqual(dialog.strength.value(),100)
        dialog.close()

    def test_style_dialog_uses_host_handle_for_gui_completion(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from qt_compat import QtCore
        from model.BackgroundTasks import BackgroundTaskHandle
        from app_plugins.builtin.video_style.ui import StyleDialog
        app=QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        host=QtCore.QObject()
        handle=BackgroundTaskHandle(host,'synthetic-style-task')
        submit=Mock(return_value=handle)
        dialog=StyleDialog(SimpleNamespace(submit_background_task=submit))
        self.addCleanup(dialog.close)
        with tempfile.TemporaryDirectory() as d:
            source=Path(d)/'source.mp4'
            source.write_bytes(b'fixture')
            dialog.add_urls([str(source)])
            dialog.start()
            self.assertIs(dialog.worker,handle,dialog.status.text())
            self.assertFalse(dialog.run.isEnabled())
            handle.completed.emit({'paths':['fixture.mp4']})
            handle.finished.emit()
            self.assertIsNone(dialog.worker)
            self.assertTrue(dialog.run.isEnabled())
            self.assertIn('1 个视频',dialog.status.text())
            submit.assert_called_once()

if __name__=='__main__': unittest.main()
