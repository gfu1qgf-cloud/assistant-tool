from pathlib import Path
import unittest
from unittest.mock import patch

from qt_compat import QtCore, QtGui
from tests import test_ai_model_client as base
from tests import test_ai_openrouter_video as video_cases


class FrameDropTests(unittest.TestCase):
    setUpClass = base.UITests.__dict__['setUpClass']
    setUp = base.UITests.setUp
    tearDown = base.UITests.tearDown
    wait = base.UITests.wait

    def open_video(self):
        video = self.dialog.open_video()
        video.fill_models(video_cases.catalog())
        return video

    def drop(self, button, mime):
        enter = QtGui.QDragEnterEvent(QtCore.QPoint(8, 8), QtCore.Qt.DropAction.CopyAction,
                                     mime, QtCore.Qt.MouseButton.LeftButton, QtCore.Qt.KeyboardModifier.NoModifier)
        button.dragEnterEvent(enter)
        event = QtGui.QDropEvent(QtCore.QPointF(8, 8), QtCore.Qt.DropAction.CopyAction,
                                mime, QtCore.Qt.MouseButton.LeftButton, QtCore.Qt.KeyboardModifier.NoModifier)
        button.dropEvent(event)
        self.assertEqual(enter.isAccepted(), event.isAccepted())
        return event.isAccepted()

    def test_local_image_and_dragged_pixels_fill_their_own_frames(self):
        video = self.open_video()
        image_path = Path(self.temp.name) / 'opening.png'
        image_path.write_bytes(video_cases.png())
        file_mime = QtCore.QMimeData()
        file_mime.setUrls([QtCore.QUrl.fromLocalFile(str(image_path))])
        first = video.frame_buttons['first_frame'][0]
        last = video.frame_buttons['last_frame'][0]
        with patch('app_plugins.builtin.ai_model_client.video_service.requests.request') as request:
            self.assertTrue(self.drop(first, file_mime))
            self.wait(lambda: video.handle is None)
            pixels = QtGui.QImage(20, 30, QtGui.QImage.Format.Format_RGB32)
            pixels.fill(QtGui.QColor('blue'))
            pixel_mime = QtCore.QMimeData()
            pixel_mime.setImageData(pixels)
            self.assertTrue(self.drop(last, pixel_mime))
            self.wait(lambda: video.handle is None)
            request.assert_not_called()
        self.assertEqual(video.frames['first_frame']['name'], 'opening.png')
        self.assertEqual(video.frames['last_frame']['height'], 30)
        self.assertFalse(first.icon().isNull())
        self.assertFalse(last.icon().isNull())
        video.remove_frame('last_frame')
        self.assertIn('first_frame', video.frames)
        self.assertTrue(last.icon().isNull())

    def test_invalid_replacement_leaves_previous_frame(self):
        video = self.open_video()
        video.attach_frame('first_frame', video_cases.png(), 'original.png')
        self.wait(lambda: video.handle is None)
        image_path = Path(self.temp.name) / 'invalid.png'
        image_path.write_bytes(b'invalid image')
        mime = QtCore.QMimeData()
        mime.setUrls([QtCore.QUrl.fromLocalFile(str(image_path))])
        self.assertTrue(self.drop(video.frame_buttons['first_frame'][0], mime))
        self.wait(lambda: video.handle is None)
        self.assertEqual(video.frames['first_frame']['name'], 'original.png')

    def test_remote_url_and_unsupported_frame_are_not_accepted(self):
        video = self.open_video()
        button = video.frame_buttons['last_frame'][0]
        remote = QtCore.QMimeData()
        remote.setUrls([QtCore.QUrl('https://example.com/frame.png')])
        self.assertFalse(self.drop(button, remote))
        models = video_cases.catalog()
        models[0]['frames'] = ['first_frame']
        video.fill_models(models)
        local = QtCore.QMimeData()
        local.setUrls([QtCore.QUrl.fromLocalFile(str(Path(self.temp.name) / 'frame.png'))])
        self.assertFalse(self.drop(button, local))
        self.assertIsNone(video.handle)
