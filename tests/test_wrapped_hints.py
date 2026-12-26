"""Regression tests for clipped help in narrow Qt panels."""

import os
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from qt_compat import QtGui, QtWidgets, delete_qobject
from PYUI.settings_navigation import SettingsNavigation
from PYUI.wrapped_hint import WrappedHint
from app_plugins.builtin.smart_video_editor.ui import SmartVideoReviewDialog


class WrappedHintsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def layout_events(self):
        for _ in range(8):
            self.app.processEvents()

    def assert_fits(self, hint):
        self.assertTrue(hint.isVisible())
        self.assertGreaterEqual(hint.height(), hint.heightForWidth(hint.width()), hint.text())

    def test_wrapped_hint_grows_for_text_and_font_and_shrinks_again(self):
        scroll = QtWidgets.QScrollArea()
        self.addCleanup(delete_qobject, scroll)
        scroll.setWidgetResizable(True)
        body = QtWidgets.QWidget()
        outer = QtWidgets.QVBoxLayout(body)
        group = QtWidgets.QGroupBox("设置", body)
        form = QtWidgets.QFormLayout(group)
        hint = WrappedHint("简短提示。", group)
        form.addRow(hint)
        outer.addWidget(group)
        outer.addStretch(1)
        scroll.setWidget(body)
        scroll.resize(280, 120)
        scroll.show()
        self.layout_events()
        original = hint.height()

        hint.setText("更长的提示需要在窄栏中自动换行。" * 12)
        self.layout_events()
        self.assert_fits(hint)
        self.assertGreater(hint.height(), original)
        self.assertGreater(scroll.verticalScrollBar().maximum(), 0)
        self.assertEqual(scroll.horizontalScrollBar().maximum(), 0)

        old_height = hint.height()
        hint.setFont(QtGui.QFont("Microsoft YaHei UI", 16))
        self.layout_events()
        self.assert_fits(hint)
        self.assertGreater(hint.height(), old_height)
        old_height = hint.height()
        scroll.resize(460, 120)
        self.layout_events()
        self.assert_fits(hint)
        self.assertLess(hint.height(), old_height)

        hint.clear()
        self.layout_events()
        self.assertLess(hint.height(), old_height)
        self.assertEqual(scroll.verticalScrollBar().maximum(), 0)

    def test_applied_breath_preset_and_settings_fit_in_narrow_inspector(self):
        key = "app_plugins.builtin.smart_video_editor.timeline_review"
        self.addCleanup(self.app.setFont, self.app.font())
        for points in (9, 12):
            with self.subTest(font_points=points), patch(key + ".FfplayReviewSurface.prepare"), patch(
                key + ".WaveformLoader.load_task"
            ):
                self.app.setFont(QtGui.QFont("Microsoft YaHei UI", points))
                dialog = SmartVideoReviewDialog({"tasks": [], "settings": {}, "summary": {}})
                review = dialog.timeline_review
                try:
                    dialog.resize(1300, 760)
                    review.inspector_tabs.setMaximumWidth(320)
                    dialog.show()
                    review.inspector_tabs.setCurrentIndex(1)
                    self.layout_events()
                    picker = review.breath_preset_picker
                    self.assertEqual(picker.description.font().pointSize(), points)
                    for preset_index in range(1, picker.choice.count()):
                        picker.choice.setCurrentIndex(preset_index)
                        self.layout_events()
                        self.assert_fits(picker.description)
                        picker.apply_button.click()
                        self.layout_events()
                        self.assertTrue(picker.description.text().startswith("已应用："))
                        self.assert_fits(picker.description)
                        self.assert_fits(review.breath_mode_hint)
                        self.assert_fits(review.breath_status_label)
                    review.inspector_tabs.setCurrentIndex(2)
                    self.layout_events()
                    self.assert_fits(review.subtitle_settings_status)
                finally:
                    review.close_player()
                    dialog.close()
                    delete_qobject(dialog)
                    self.layout_events()

    def test_settings_title_wraps_on_page_change(self):
        pages = QtWidgets.QTabWidget()
        pages.addTab(QtWidgets.QWidget(), "常规")
        pages.addTab(QtWidgets.QWidget(), "需要显示完整名称的程序设置页面" * 3)
        nav = SettingsNavigation(pages)
        self.addCleanup(delete_qobject, nav)
        nav.setFont(QtGui.QFont("Microsoft YaHei UI", 14))
        nav.resize(500, 360)
        nav.show()
        self.layout_events()
        initial_height = nav.heading.height()
        pages.setCurrentIndex(1)
        self.layout_events()
        self.assert_fits(nav.heading)
        self.assertGreater(nav.heading.height(), initial_height)
        pages.setCurrentIndex(0)
        self.layout_events()
        self.assertEqual(nav.heading.height(), initial_height)


if __name__ == "__main__":
    unittest.main()
