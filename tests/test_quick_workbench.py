import hashlib
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PIL import Image

from app_plugins.builtin.quick_workbench.images import run_image_split, split_image
from app_plugins.builtin.quick_workbench.plugin import CONFIG_KEY, FileOperation, QuickWorkbenchPlugin, QuickWorkbenchSettings
from model.BackgroundTasks import BackgroundTaskManager, BackgroundTaskResultError, TaskRunContext
from qt_compat import QtCore, QtGui, QtTest, QtWidgets


def _digest(path):
    return hashlib.sha256(path.read_bytes()).digest()


class ImageSplitTests(unittest.TestCase):
    def test_exact_odd_width_and_alpha_original_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "原图.png"
            with Image.new("RGBA", (5, 3)) as image:
                for y in range(3):
                    for x in range(5):
                        image.putpixel((x, y), (x * 30, y * 80, 40, x * 40))
                image.save(source)
            original = _digest(source)
            left, right = split_image(source, "horizontal")
            self.assertEqual((left.name, right.name), ("原图_左.png", "原图_右.png"))
            with Image.open(left) as a, Image.open(right) as b, Image.open(source) as whole:
                self.assertEqual(a.size, (2, 3))
                self.assertEqual(b.size, (3, 3))
                self.assertEqual(b.getpixel((0, 2)), whole.getpixel((2, 2)))
                self.assertEqual(a.getpixel((1, 0)), whole.getpixel((1, 0)))
            self.assertEqual(_digest(source), original)

    def test_vertical_rotated_image_and_existing_outputs_are_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "original.jpg"
            with Image.new("RGB", (5, 3), "#AD6823") as image:
                exif = image.getexif()
                exif[274] = 6
                image.save(source, exif=exif)
            occupied = root / "original_上.png"
            occupied.write_bytes(b"keep")
            a, b = split_image(source, "vertical")
            self.assertEqual(a.name, "original_上 (2).png")
            self.assertEqual(b.name, "original_下 (2).png")
            with Image.open(a) as top, Image.open(b) as bottom:
                self.assertEqual(top.size, (3, 2))
                self.assertEqual(bottom.size, (3, 3))
                self.assertIsNone(top.getexif().get(274))
            self.assertEqual(occupied.read_bytes(), b"keep")
            self.assertFalse((root / "original_下.png").exists())

    def test_invalid_or_animated_image_does_not_block_valid_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            good, bad, animated = [root / name for name in ("good.png", "bad.png", "frames.gif")]
            Image.new("RGB", (3, 4)).save(good)
            bad.write_bytes(b"this is not a photo")
            with Image.new("RGB", (3, 4), "red") as first, Image.new("RGB", (3, 4), "blue") as second:
                first.save(animated, save_all=True, append_images=[second])
            snapshots = {file: _digest(file) for file in (good, bad, animated)}
            context = TaskRunContext(threading.Event(), lambda *_: None, lambda *_: None)
            with self.assertRaises(BackgroundTaskResultError) as caught:
                run_image_split({"files": [str(bad), str(good), str(animated)], "axis": "horizontal"}, context)
            result = caught.exception.result
            self.assertEqual(len(result["failures"]), 2)
            self.assertEqual(result["completed"], 1)
            self.assertEqual(len(result["paths"]), 2)
            self.assertTrue(all(_digest(file) == digest for file, digest in snapshots.items()))
            self.assertFalse((root / "frames_左.png").exists())

    def test_failure_publishing_second_image_does_not_leave_half_a_pair(self):
        from app_plugins.builtin.quick_workbench.images import _publish_file
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "original.png"
            Image.new("RGB", (3, 4)).save(source)
            original = _digest(source)
            def fail_second(staged, target):
                if target.name == "original_右.png":
                    raise PermissionError("test: second image blocked")
                return _publish_file(staged, target)
            with patch("app_plugins.builtin.quick_workbench.images._publish_file", side_effect=fail_second):
                with self.assertRaises(PermissionError):
                    split_image(source, "horizontal")
            self.assertEqual(list(root.iterdir()), [source])
            self.assertEqual(_digest(source), original)


class WorkbenchQtTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.source = Path(self.temp.name) / "image.png"
        Image.new("RGB", (6, 3)).save(self.source)
        self.manager = BackgroundTaskManager()
        self.plugin = QuickWorkbenchPlugin()
        self.plugin.register_operation(FileOperation("future", "测试视频动作", "第二种动作", frozenset({".mp4"}),
                                                    lambda *_: None, "运行"))
        self.config = {}
        self.context = SimpleNamespace(
            load_config=lambda: self.config, register_command=Mock(), register_settings_page=Mock(),
            update_command=Mock(), submit_background_task=lambda **kwargs: self.manager.submit(owner="quick_workbench", **kwargs),
            notify=Mock(),
        )
        self.plugin.register(self.context)
        self.plugin.start()
        self.addCleanup(self._close)

    def _close(self):
        if not self.manager.is_settled():
            self.manager.cancel_all()
            self._settle()
        self.plugin.stop()
        self.manager.shutdown()
        self.app.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)

    def _settle(self):
        deadline = QtCore.QDeadlineTimer(5000)
        while not self.manager.is_settled() and not deadline.hasExpired():
            QtTest.QTest.qWait(10)
        self.assertTrue(self.manager.is_settled())

    def _drop(self, url):
        window = self.plugin.window
        mime = QtCore.QMimeData()
        mime.setUrls([url])
        actions = QtCore.Qt.DropAction.CopyAction | QtCore.Qt.DropAction.MoveAction
        point = QtCore.QPoint(25, 25)
        mouse, keys = QtCore.Qt.MouseButton.LeftButton, QtCore.Qt.KeyboardModifier.NoModifier
        enter = QtGui.QDragEnterEvent(point, actions, mime, mouse, keys)
        self.app.sendEvent(window, enter)
        if enter.isAccepted():
            self.assertTrue(window.hot)
            drop = QtGui.QDropEvent(QtCore.QPointF(point), actions, mime, mouse, keys)
            self.app.sendEvent(window, drop)
            return drop.isAccepted(), drop.dropAction()
        return False, None

    def test_registry_filters_dropped_files_and_cut_animation_plays(self):
        self.assertIsNone(self.plugin.window)
        self.plugin.set_visible(True)
        window = self.plugin.window
        self.assertFalse(window.expanded)
        self.assertTrue(window.isWindow())
        self.assertTrue(window.windowFlags() & QtCore.Qt.WindowType.WindowStaysOnTopHint)
        self.assertEqual(self._drop(QtCore.QUrl("https://example.invalid/image.png")), (False, None))
        self.assertEqual(self._drop(QtCore.QUrl.fromLocalFile(str(self.source))),
                         (True, QtCore.Qt.DropAction.CopyAction))
        self.assertTrue(window.expanded)
        self.assertTrue(window.controls["image_split"][0].isVisible())
        self.assertFalse(window.controls["future"][0].isVisible())
        window.controls["image_split"][2].click()
        self.assertTrue(window.cut.isVisible())
        self.assertEqual(window.cut.axis, "horizontal")
        QtTest.QTest.qWait(35)
        self.assertFalse(window.cut.grab().isNull())
        self._settle()
        self.assertTrue((self.source.parent / "image_左.png").is_file())
        self.assertTrue(window.open_output.isVisible())
        video = self.source.with_suffix(".mp4")
        self.assertTrue(self._drop(QtCore.QUrl.fromLocalFile(str(video)))[0])
        self.assertFalse(window.controls["image_split"][0].isVisible())
        self.assertTrue(window.controls["future"][0].isVisible())
        self.assertFalse(window.cut.isVisible())

    def test_hiding_float_does_not_cancel_and_animation_can_be_disabled(self):
        self.config[CONFIG_KEY] = {"show_at_start": False, "animate": False}
        self.plugin.apply_settings(self.config)
        self.plugin.set_visible(True)
        self._drop(QtCore.QUrl.fromLocalFile(str(self.source)))
        window = self.plugin.window
        window.controls["image_split"][1].setCurrentIndex(1)
        window.controls["image_split"][2].click()
        self.assertFalse(window.cut.isVisible())
        self.plugin.set_visible(False)
        self._settle()
        self.assertFalse(window.isVisible())
        self.assertTrue((self.source.parent / "image_上.png").is_file())
        self.context.notify.assert_called_once()

    def test_plugin_settings_restore_visibility_and_animation_preferences(self):
        settings = QuickWorkbenchSettings()
        self.assertFalse(settings.startup.isChecked())
        self.assertTrue(settings.animation.isChecked())
        settings.startup.setChecked(True)
        settings.animation.setChecked(False)
        settings.update_config(self.config)
        self.plugin.start()
        self.assertTrue(self.plugin.window.isVisible())
        self.assertFalse(self.plugin.settings["animate"])
        settings.widget.close()
