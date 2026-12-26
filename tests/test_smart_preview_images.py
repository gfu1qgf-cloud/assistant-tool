"""File URL drag payload, actual thumbnail choices, directory lifecycle and UI."""
import hashlib
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from qt_compat import QtCore, QtGui, QtMultimedia, QtTest, QtWidgets
from model.MediaPlayback import QtMediaReviewSurface
from app_plugins.builtin.smart_video_editor.preview_images import PreviewImages
from app_plugins.builtin.smart_video_editor.timeline_review import SmartVideoTimelineReview


class PreviewImageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.one, self.two = self.root / "目录一", self.root / "目录二"
        self.one.mkdir(); self.two.mkdir()
        self.image(self.one / "图10.png", "blue")
        self.image(self.one / "图2.png", "red")
        self.image(self.two / "另一张.JPG", "green")
        self.host = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(self.host)
        self.player = QtMediaReviewSurface(preload_enabled=False)
        self.strip = PreviewImages(self.player)
        layout.addWidget(self.strip)
        layout.addWidget(self.player)
        self.host.resize(540, 520)
        self.host.show()
        self.strip.set_source(self.one / "video.mp4")
        self.app.processEvents()

    def image(self, path, color):
        image = QtGui.QImage(180, 120, QtGui.QImage.Format.Format_RGB32)
        image.fill(QtGui.QColor(color))
        self.assertTrue(image.save(str(path)))

    def tearDown(self):
        self.strip.clear()
        self.player.release()
        self.host.close()
        self.host.deleteLater()
        QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
        self.app.processEvents()
        self.temporary.cleanup()

    def wait(self, predicate, timeout=2):
        deadline = time.monotonic() + timeout
        while not predicate() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(.005)
        self.assertTrue(predicate())

    def move(self, widget, dx=40, dy=0, *, button=QtCore.Qt.MouseButton.LeftButton):
        point = QtCore.QPointF(30+dx, 30+dy)
        event = QtGui.QMouseEvent(QtCore.QEvent.Type.MouseMove, point,
                                 QtCore.QPointF(widget.mapToGlobal(point.toPoint())),
                                 QtCore.Qt.MouseButton.NoButton, button,
                                 QtCore.Qt.KeyboardModifier.NoModifier)
        QtCore.QCoreApplication.sendEvent(widget, event)

    def drag_gesture(self, widget):
        QtTest.QTest.mousePress(widget, QtCore.Qt.MouseButton.LeftButton, pos=QtCore.QPoint(30, 30))
        self.move(widget)
        self.move(widget, 65)
        QtTest.QTest.mouseRelease(widget, QtCore.Qt.MouseButton.LeftButton, pos=QtCore.QPoint(70, 30))

    def test_default_natural_order_only_direct_images_and_real_thumbnail(self):
        (self.one / "nested").mkdir()
        self.image(self.one / "nested" / "ignored.png", "black")
        (self.one / "notes.txt").write_text("not a picture", encoding="utf-8")
        self.strip.refresh()
        self.assertEqual(self.strip.images.count(), 2)
        self.assertEqual(self.strip.selected_path(), self.one / "图2.png")
        self.wait(lambda: not self.strip._pending_icons)
        icon = self.strip.images.item(0).icon().pixmap(64, 48).toImage()
        self.assertGreater(icon.pixelColor(icon.width()//2, icon.height()//2).red(), 220)
        self.assertTrue(self.strip.isVisible())

    def test_selected_original_file_url_and_copy_only_payload(self):
        self.strip.images.setCurrentRow(1)
        path = self.one / "图10.png"
        before = hashlib.sha256(path.read_bytes()).hexdigest()
        with patch("app_plugins.builtin.smart_video_editor.preview_images.QtGui.QDrag") as drag:
            self.drag_gesture(self.player.backend.placeholder)
            drag.assert_called_once()
            mime = drag.return_value.setMimeData.call_args.args[0]
            self.assertEqual([Path(url.toLocalFile()) for url in mime.urls()], [path])
            self.assertTrue(mime.hasUrls())
            self.assertFalse(mime.hasImage())
            drag.return_value.exec.assert_called_once_with(QtCore.Qt.DropAction.CopyAction,
                                                           QtCore.Qt.DropAction.CopyAction)
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), before)

    def test_drag_also_works_on_real_video_frame_view(self):
        view = self.player.backend.video_widgets[0]
        image = QtGui.QImage(160, 90, QtGui.QImage.Format.Format_RGB32)
        image.fill(QtGui.QColor("green"))
        view.set_frame(QtMultimedia.QVideoFrame(image))
        self.player.backend.stack.setCurrentWidget(view)
        self.app.processEvents()
        with patch.object(self.strip, "_start_drag") as drag:
            self.drag_gesture(view)
            drag.assert_called_once_with(self.one / "图2.png")

    def test_click_small_motion_and_right_button_do_not_drag(self):
        view = self.player.backend.placeholder
        with patch.object(self.strip, "_start_drag") as drag:
            QtTest.QTest.mouseClick(view, QtCore.Qt.MouseButton.LeftButton, pos=QtCore.QPoint(30, 30))
            QtTest.QTest.mousePress(view, QtCore.Qt.MouseButton.LeftButton, pos=QtCore.QPoint(30, 30))
            self.move(view, 1)
            QtTest.QTest.mouseRelease(view, QtCore.Qt.MouseButton.LeftButton, pos=QtCore.QPoint(31, 30))
            QtTest.QTest.mousePress(view, QtCore.Qt.MouseButton.RightButton, pos=QtCore.QPoint(30, 30))
            self.move(view, button=QtCore.Qt.MouseButton.RightButton)
            QtTest.QTest.mouseRelease(view, QtCore.Qt.MouseButton.RightButton)
            drag.assert_not_called()

    def test_same_folder_keeps_selection_without_rescanning(self):
        self.strip.images.setCurrentRow(1)
        with patch.object(self.strip, "refresh") as refresh:
            self.strip.set_source(self.one / "other-video.mp4")
            refresh.assert_not_called()
        self.assertEqual(self.strip.selected_path(), self.one / "图10.png")

    def test_folder_switch_cancels_old_gesture_and_remembers_each_selection(self):
        self.strip.images.setCurrentRow(1)
        view = self.player.backend.placeholder
        QtTest.QTest.mousePress(view, QtCore.Qt.MouseButton.LeftButton, pos=QtCore.QPoint(30, 30))
        with patch.object(self.strip, "_start_drag") as drag:
            self.strip.set_source(self.two / "next.mp4")
            self.move(view)
            drag.assert_not_called()
        self.assertEqual(self.strip.selected_path(), self.two / "另一张.JPG")
        self.strip.set_source(self.one / "video.mp4")
        self.assertEqual(self.strip.selected_path(), self.one / "图10.png")

    def test_watcher_add_remove_and_refresh_preserve_valid_selection(self):
        self.strip.images.setCurrentRow(1)
        self.image(self.one / "新增.png", "yellow")
        self.wait(lambda: self.strip.images.count() == 3)
        self.assertEqual(self.strip.selected_path(), self.one / "图10.png")
        (self.one / "图10.png").unlink()
        self.wait(lambda: self.strip.images.count() == 2)
        self.assertEqual(self.strip.selected_path(), self.one / "图2.png")

    def test_deleted_selected_file_cannot_be_dragged_before_refresh(self):
        path = self.strip.selected_path()
        path.unlink()
        with patch("app_plugins.builtin.smart_video_editor.preview_images.QtGui.QDrag") as drag:
            self.strip._start_drag(path)
            self.drag_gesture(self.player.backend.placeholder)
            drag.assert_not_called()

    def test_empty_unavailable_directory_hides_and_clears_previous_image(self):
        for directory in (self.root, self.root / "missing"):
            self.strip.set_source(directory / "video.mp4")
            self.assertTrue(self.strip.isHidden())
            self.assertIsNone(self.strip.selected_path())
        self.strip.set_source(self.one / "video.mp4")
        self.strip.clear()
        self.assertEqual(self.strip.watcher.directories(), [])
        self.assertFalse(self.strip._icon_timer.isActive())
        self.assertFalse(self.strip._refresh_timer.isActive())
        self.assertIsNone(self.strip.selected_path())

    def test_unreadable_thumbnail_keeps_original_file_selectable(self):
        path = self.one / "broken.heic"
        path.write_bytes(b"unsupported or broken image")
        self.strip.refresh()
        self.wait(lambda: not self.strip._pending_icons)
        self.strip.images.setCurrentRow(0)
        self.assertEqual(self.strip.selected_path(), path)
        self.assertFalse(self.strip.images.currentItem().icon().isNull())

    def test_full_review_tracks_preview_source_and_retains_transport(self):
        from test_smart_playback_controls import bundle
        with patch("app_plugins.builtin.smart_video_editor.timeline_review.FfplayReviewSurface.prepare"), \
             patch("app_plugins.builtin.smart_video_editor.timeline_review.FfplayReviewSurface.play"), \
             patch("app_plugins.builtin.smart_video_editor.timeline_review.WaveformLoader.load_task"), \
             patch("app_plugins.builtin.smart_video_editor.timeline_review._media_shape", return_value=(160, 284, 10)):
            review = SmartVideoTimelineReview(bundle(self.one / "first.mp4", self.two / "second.mp4"))
            try:
                review.resize(1366, 850)
                review.show()
                self.app.processEvents()
                review._seek_output(0)
                review.preview_images.images.setCurrentRow(1)
                review._seek_output(7)
                self.assertEqual(review.preview_images.selected_path(), self.two / "另一张.JPG")
                review._seek_output(4)
                self.assertEqual(review.preview_images.selected_path(), self.one / "图10.png")
                self.assertTrue(review.playback_controls.isVisible())
                self.assertLess(review.preview_images.geometry().bottom(), review.player.geometry().top())
                self.assertLess(review.player.geometry().bottom(), review.playback_controls.geometry().top())
                self.assertGreater(review.player.height(), 120)
                screenshot = os.environ.get("LZX_IMAGE_DRAG_SCREENSHOT")
                if screenshot:
                    self.wait(lambda: not review.preview_images._pending_icons)
                    self.app.processEvents()
                    self.assertTrue(review.grab().save(screenshot))
                review._play_next_range()
                self.assertEqual(review.preview_images.selected_path(), self.two / "另一张.JPG")
                review._load_task(-1)
                self.assertTrue(review.preview_images.isHidden())
                self.assertIsNone(review.preview_images.selected_path())
            finally:
                review.close_player()
                review.close()
                review.deleteLater()
