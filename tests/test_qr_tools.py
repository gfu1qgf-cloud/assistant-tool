import time
import unittest
from unittest.mock import Mock, patch

from PIL import ImageOps

from app_plugins.builtin.qr_tools import core


class QRCodecTests(unittest.TestCase):
    def test_generate_png_svg_and_decode_unicode(self):
        text='收货编号 001 · 中文二维码'
        result=core.generate(text,ecc='H',version=5,mode='BYTE',scale=7,border=6,
                             foreground='#242435',background='#fdfaff')
        self.assertEqual((result['version'],result['modules'],result['pixels']), (5,37,343))
        self.assertEqual(core.recognize(core.load_image(result['png'])),[text])
        self.assertIn(b'#242435',result['svg'])
        self.assertIn(b'viewBox="0 0 49 49"',result['svg'])
        self.assertNotIn(text.encode(),result['svg'])

    def test_inversion_no_quiet_zone_and_validation(self):
        result=core.generate('000123',mode='NUMERIC',border=0)
        image=ImageOps.invert(core.load_image(result['png']))
        # A dark-background QR with a full quiet zone is decoded via inversion.
        image=ImageOps.expand(image,border=32,fill='black')
        self.assertEqual(core.recognize(image),['000123'])
        plain=core.load_image(result['png'])
        self.assertEqual(core.recognize(plain),['000123'])
        with self.assertRaisesRegex(ValueError,'不支持'):
            core.generate('中文 123',mode='NUMERIC')
        with self.assertRaisesRegex(ValueError,'同色'):
            core.generate('hello',foreground='#ffffff')

    def test_ai_localization_is_single_request_and_data_comes_from_local_detector(self):
        out=core.generate('本地扫码用例',version=4,border=4,scale=8)
        n=out['pixels']-1
        lo,hi=32/n,(n-32)/n
        ai=Mock()
        ai.execute.return_value=({'text':f'{{"corners":[[{lo},{lo}],[{hi},{lo}],[{hi},{hi}],[{lo},{hi}]]}}'},False)
        real_recognize=core.recognize
        with patch.object(core,'recognize',side_effect=[[], ['本地扫码用例']]) as scan:
            result=core.run_scan({'image':out['png'],'binding':'fake','provider':'openai','model':'fake'},
                                 Mock(),ai=ai)
        self.assertTrue(result['assisted'])
        self.assertEqual(real_recognize(core.load_image(result['repair'])),['本地扫码用例'])
        self.assertEqual(scan.call_count,2)
        ai.execute.assert_called_once()
        self.assertEqual(ai.execute.call_args.kwargs,dict(cache=False,request_limit=1,retries=0))
        ai.execute.reset_mock()
        self.assertFalse(core.run_scan({'image':out['png']},Mock(),ai=ai)['assisted'])
        ai.execute.assert_not_called()

    def test_a_guess_is_never_accepted(self):
        out=core.generate('校验')
        ai=Mock()
        ai.execute.return_value=({'text':'{"text":"guessed payload"}'},False)
        with patch.object(core,'recognize',return_value=[]), self.assertRaisesRegex(ValueError,'未按要求'):
            core.run_scan({'image':out['png'],'binding':'fake','provider':'openai','model':'fake'},Mock(),ai=ai)


class QRDialogTests(unittest.TestCase):
    def test_real_qt_worker_round_trip_and_session_clear(self):
        from qt_compat import QtWidgets
        from model.BackgroundTasks import BackgroundTaskManager
        from app_plugins.builtin.qr_tools.ui import QRDialog
        app=QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        manager=BackgroundTaskManager()
        host=Mock()
        host.submit_background_task.side_effect=lambda **kwargs:manager.submit(owner='qr_tools',**kwargs)
        dialog=QRDialog(host)
        dialog.show()

        def wait():
            deadline=time.monotonic()+8
            while dialog.current is not None and time.monotonic()<deadline:
                app.processEvents()
                time.sleep(.025)
            self.assertIsNone(dialog.current,dialog.status.text())

        try:
            dialog.text.setPlainText('本地 https://example.invalid/demo')
            dialog.make_code()
            wait()
            self.assertIsNotNone(dialog.artifact,dialog.status.text())
            dialog.scan(dialog.artifact['png'])
            wait()
            self.assertEqual(dialog.value.toPlainText(),'本地 https://example.invalid/demo')
            self.assertFalse(dialog.ai.isEnabled())
            dialog.reject()
            self.assertIsNone(dialog.source)
            self.assertIsNone(dialog.artifact)
            self.assertEqual(dialog.value.toPlainText(),'')
        finally:
            dialog.close()
            manager.shutdown()
