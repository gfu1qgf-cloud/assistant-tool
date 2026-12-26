"""Exercise actual Qt click events without opening the user's apps."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from qt_compat import QtCore, QtGui, QtTest, QtWidgets
from app_plugins.builtin.quick_workbench import galaxy_favorites as favorites, galaxy_ui


class GalaxyClickTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.store = favorites.GalaxyFavoritesStore()
        self.item, _ = self.store.add_target("https://example.invalid", name="收藏星球")
        self.overlay = galaxy_ui.GalaxyOverlay(SimpleNamespace(settings={}, favorites_store=lambda: self.store))
        self.overlay.resize(1280, 800)
        self.overlay._compute_layout()
        self.overlay._origin_local = self.overlay._center
        self.overlay._anim_mode = "open"
        self.overlay._open_progress = 1.0
        self.overlay.show()
        self.addCleanup(self.overlay.deleteLater)
        self.addCleanup(self.overlay._finish_close)

    def _drift(self, source, target="https://example.invalid", args=""):
        attr = {"desktop": "_desktop_items", "taskbar": "_taskbar_items", "chrome": "_chrome_items"}[source]
        setattr(self.overlay, attr, [favorites.DriftingItem("快捷方式", target, "app", source, args=args)])
        self.overlay._rebuild_nodes()
        return next(node["pos"] for node in self.overlay._drift_nodes if node["panel"] == source)

    def _click(self, position, *, shift=False):
        QtTest.QTest.mouseClick(
            self.overlay, QtCore.Qt.MouseButton.LeftButton,
            QtCore.Qt.KeyboardModifier.ShiftModifier if shift else QtCore.Qt.KeyboardModifier.NoModifier,
            position.toPoint(),
        )

    def test_click_uses_the_visible_animated_favorite_position(self):
        self.overlay._origin_local = QtCore.QPointF(850, 500)
        self.overlay._anim_mode = "opening"
        self.overlay._open_progress = 0.2
        self.overlay._rebuild_nodes()
        prog = galaxy_ui._ease_out_cubic(self.overlay._open_progress)
        unscaled = self.overlay._fav_nodes[0]["pos"] - self.overlay._center
        drawn = self.overlay._current_core_center() + unscaled * (0.20 + 0.80 * prog)
        with patch.object(galaxy_ui, "launch_detached_ex", return_value=(True, "")) as launch:
            self._click(drawn)
        launch.assert_called_once_with(self.item.target, self.item.args)
        self.assertFalse(self.overlay.isVisible())

    def test_each_drifting_panel_invokes_launcher_and_passes_profile_arguments(self):
        for panel, args in (("desktop", ""), ("taskbar", ""), ("chrome", '--profile-directory="Profile 3"')):
            with self.subTest(panel=panel):
                pos = self._drift(panel, target=r"C:\Apps\example.exe", args=args)
                with patch.object(galaxy_ui, "launch_detached_ex", return_value=(True, "")) as launch:
                    self._click(pos, shift=True)
                launch.assert_called_once_with(r"C:\Apps\example.exe", args)
                self.assertTrue(self.overlay.isVisible())

    def test_release_on_a_different_star_without_drag_does_not_launch_either(self):
        self.store.add_target("https://other.invalid", slot=4)
        self.overlay._rebuild_nodes()
        first, second = [node["pos"].toPoint() for node in self.overlay._fav_nodes]
        with patch.object(galaxy_ui, "launch_detached_ex") as launch:
            QtTest.QTest.mousePress(self.overlay, QtCore.Qt.MouseButton.LeftButton, pos=first)
            QtTest.QTest.mouseRelease(self.overlay, QtCore.Qt.MouseButton.LeftButton, pos=second)
        launch.assert_not_called()
        self.assertTrue(self.overlay.isVisible())

    def test_launch_failure_keeps_overlay_and_timers_active_and_shows_reason(self):
        self.overlay._rebuild_nodes()
        self.overlay._tick_timer.start()
        self.overlay._proc_timer.start()
        with patch.object(galaxy_ui, "launch_detached_ex", return_value=(False, "找不到文件关联")):
            self._click(self.overlay._fav_nodes[0]["pos"])
        self.assertTrue(self.overlay.isVisible())
        self.assertTrue(self.overlay._tick_timer.isActive())
        self.assertTrue(self.overlay._proc_timer.isActive())
        self.assertIn("找不到文件关联", self.overlay._toast_text)

    def test_context_menu_launch_uses_the_same_failure_feedback(self):
        pos = self._drift("taskbar").toPoint()
        event = QtGui.QContextMenuEvent(
            QtGui.QContextMenuEvent.Reason.Mouse, pos, self.overlay.mapToGlobal(pos)
        )
        class ChooseLaunchMenu(QtWidgets.QMenu):
            def exec(self, *_args):
                self.actions()[0].trigger()

        with (patch.object(QtWidgets, "QMenu", ChooseLaunchMenu),
              patch.object(favorites, "launch_detached_ex", return_value=(False, "快捷方式目标已移动")),
              patch.object(galaxy_ui, "launch_detached_ex", return_value=(False, "快捷方式目标已移动")) as launch):
            self.overlay.contextMenuEvent(event)
        launch.assert_called_once_with("https://example.invalid", "")
        self.assertTrue(self.overlay.isVisible())
        self.assertIn("快捷方式目标已移动", self.overlay._toast_text)

    def test_windows_program_is_actually_launched_by_click(self):
        if os.name != "nt":
            self.skipTest("Windows launcher integration")
        with tempfile.TemporaryDirectory() as temp:
            marker = Path(temp) / "已启动 Profile 3.txt"
            code = ("import sys; from pathlib import Path; p = Path(sys.argv[1]); "
                    "q = p.with_suffix('.tmp'); q.write_text('opened', encoding='utf-8'); q.replace(p)")
            args = subprocess.list2cmdline(["-c", code, str(marker)])
            # Retain the real handle so the test can wait for orderly cleanup.
            real_popen = subprocess.Popen
            children = []

            def start(*args, **kwargs):
                child = real_popen(*args, **kwargs)
                children.append(child)
                return child

            with patch.object(subprocess, "Popen", side_effect=start):
                self._click(self._drift("desktop", sys.executable, args))
            self.assertEqual(len(children), 1, self.overlay._toast_text)
            with children[0] as child:
                self.assertEqual(child.wait(timeout=8), 0)
            self.assertTrue(marker.is_file(), self.overlay._toast_text)
            self.assertEqual(marker.read_text(encoding="utf-8"), "opened")
            self.assertFalse(self.overlay.isVisible())


@unittest.skipUnless(os.name == "nt", "Windows launcher")
class WindowsLauncherTests(unittest.TestCase):
    def test_chrome_profile_is_one_argument(self):
        self.assertEqual(
            favorites._split_windows_args('--profile-directory="Profile 3" --new-window'),
            ["--profile-directory=Profile 3", "--new-window"],
        )

    def test_no_associated_app_reports_failure_instead_of_opening_explorer(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "local.custom-extension"
            path.touch()
            with (patch.object(os, "startfile", side_effect=OSError("无关联应用")) as opener,
                  patch.object(subprocess, "Popen") as popen):
                self.assertEqual(favorites.launch_detached_ex(path), (False, "无关联应用"))
            opener.assert_called_once_with(str(path), "open", cwd=str(path.parent))
            popen.assert_not_called()
