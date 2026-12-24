import unittest

from model.ComboBoxWheelGuard import ComboBoxWheelGuard
from qt_compat import QtCore, QtGui, QtTest, QtWidgets, delete_qobject


class ComboBoxWheelGuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.guard = ComboBoxWheelGuard(self.app)
        self.app.installEventFilter(self.guard)
        self.addCleanup(delete_qobject, self.guard)
        self.addCleanup(self.app.removeEventFilter, self.guard)
        self.area = QtWidgets.QScrollArea()
        self.addCleanup(delete_qobject, self.area)
        self.content = QtWidgets.QWidget()
        self.content.resize(220, 900)
        self.area.setWidget(self.content)
        self.area.resize(260, 180)
        self.area.show()
        self.app.processEvents()

    def combo(self, cls=QtWidgets.QComboBox, *, parent=None):
        combo = cls(parent or self.content)
        combo.addItems([f'Option {i}' for i in range(40)])
        combo.resize(160, 24)
        combo.setCurrentIndex(1)
        combo.show()
        return combo

    def wheel(self, widget, *, pixels=0, angle=-120):
        point = widget.rect().center()
        event = QtGui.QWheelEvent(
            QtCore.QPointF(point), QtCore.QPointF(widget.mapToGlobal(point)),
            QtCore.QPoint(0, pixels), QtCore.QPoint(0, angle), QtCore.Qt.MouseButton.NoButton,
            QtCore.Qt.KeyboardModifier.NoModifier, QtCore.Qt.ScrollPhase.NoScrollPhase, False,
        )
        self.app.sendEvent(widget, event)

    def test_hover_and_focused_combo_preserve_value_and_scroll_page(self):
        combo = self.combo()
        changes = []
        combo.currentIndexChanged.connect(changes.append)
        for focused in (False, True):
            self.area.verticalScrollBar().setValue(0)
            combo.setFocus() if focused else combo.clearFocus()
            self.wheel(combo)
            self.assertEqual(combo.currentIndex(), 1)
            self.assertGreater(self.area.verticalScrollBar().value(), 0)
        self.assertEqual(changes, [])
        QtTest.QTest.keyClick(combo, QtCore.Qt.Key.Key_Down)
        self.assertEqual(combo.currentIndex(), 2)

    def test_wheel_is_caught_on_editable_child_before_local_handler(self):
        combo = self.combo()
        combo.setEditable(True)
        seen = []

        class Editor(QtWidgets.QLineEdit):
            def wheelEvent(self, event):
                seen.append(True)
                combo.setCurrentIndex(3)
                event.accept()

        combo.setLineEdit(Editor())
        combo.setCurrentIndex(1)
        self.wheel(combo.lineEdit(), angle=0, pixels=-38)
        self.assertEqual(seen, [])
        self.assertEqual(combo.currentIndex(), 1)
        self.assertGreater(self.area.verticalScrollBar().value(), 0)

    def test_expanded_list_scrolls_without_committing_an_option(self):
        combo = self.combo()
        combo.setStyleSheet('QComboBox { combobox-popup: 0; }')
        combo.setMaxVisibleItems(5)
        combo.showPopup()
        try:
            self.app.processEvents()
            view = combo.view()
            scroll = view.verticalScrollBar()
            self.assertGreater(scroll.maximum(), 0)
            scroll.setValue(0)
            self.wheel(view.viewport())
            self.assertGreater(scroll.value(), 0)
            self.assertEqual(combo.currentIndex(), 1)
            self.assertEqual(self.area.verticalScrollBar().value(), 0)
            chosen = view.indexAt(view.viewport().rect().center())
            self.assertTrue(chosen.isValid())
            QtTest.QTest.mouseClick(view.viewport(), QtCore.Qt.MouseButton.LeftButton,
                                    pos=view.visualRect(chosen).center())
            self.assertEqual(combo.currentIndex(), chosen.row())
        finally:
            combo.hidePopup()

    def test_nested_non_scrolling_table_does_not_swallow_page_scroll(self):
        table = QtWidgets.QTableWidget(1, 1, self.content)
        table.resize(220, 100)
        table.show()
        combo = self.combo(parent=table)
        table.setCellWidget(0, 0, combo)
        self.app.processEvents()
        self.assertEqual(table.verticalScrollBar().maximum(), 0)
        self.wheel(combo)
        self.assertGreater(self.area.verticalScrollBar().value(), 0)
        self.assertEqual(combo.currentIndex(), 1)

    def test_standalone_modal_and_font_combo_are_covered(self):
        modal = QtWidgets.QDialog()
        self.addCleanup(delete_qobject, modal)
        font = QtWidgets.QFontComboBox(modal)
        modal.show()
        before = font.currentIndex()
        self.wheel(font, angle=120)
        self.wheel(font.lineEdit())
        self.assertEqual(font.currentIndex(), before)

    def test_numbers_dates_and_times_do_not_change_even_with_editor_focus(self):
        for cls in (QtWidgets.QSpinBox, QtWidgets.QDoubleSpinBox, QtWidgets.QDateEdit,
                    QtWidgets.QTimeEdit, QtWidgets.QDateTimeEdit):
            with self.subTest(control=cls.__name__):
                control = cls(self.content)
                control.show()
                if isinstance(control, QtWidgets.QDateTimeEdit):
                    control.setDateTime(QtCore.QDateTime(QtCore.QDate(2026, 7, 11), QtCore.QTime(12, 30)))
                    value = control.dateTime
                else:
                    control.setValue(20)
                    value = control.value
                editor = control.findChild(QtWidgets.QLineEdit)
                before = value()
                for target, options in ((control, {}), (editor, {'pixels': -37, 'angle': 0})):
                    self.area.verticalScrollBar().setValue(0)
                    control.setFocus()
                    self.wheel(target, **options)
                    self.assertEqual(value(), before)
                    self.assertGreater(self.area.verticalScrollBar().value(), 0)
                QtTest.QTest.keyClick(control, QtCore.Qt.Key.Key_Up)
                self.assertNotEqual(value(), before)
                control.hide()

    def test_slider_dial_and_tab_bar_do_not_adjust_but_can_be_operated(self):
        slider = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal, self.content)
        dial = QtWidgets.QDial(self.content)
        for control in (slider, dial):
            control.setValue(40)
            control.show()
            control.setFocus()
            self.wheel(control)
            self.assertEqual(control.value(), 40)
            QtTest.QTest.keyClick(control, QtCore.Qt.Key.Key_Right)
            self.assertEqual(control.value(), 41)
            control.hide()
        tabs = QtWidgets.QTabBar(self.content)
        tabs.addTab('First')
        tabs.addTab('Second')
        tabs.show()
        self.wheel(tabs)
        self.assertEqual(tabs.currentIndex(), 0)
        QtTest.QTest.mouseClick(tabs, QtCore.Qt.MouseButton.LeftButton, pos=tabs.tabRect(1).center())
        self.assertEqual(tabs.currentIndex(), 1)

    def test_scrollbar_and_custom_canvas_receive_their_wheel_events(self):
        bar = self.area.verticalScrollBar()
        bar.setValue(0)
        self.wheel(bar)
        self.assertGreater(bar.value(), 0)
        calls = []

        class Canvas(QtWidgets.QWidget):
            def wheelEvent(self, event):
                calls.append(event.angleDelta().y())
                event.accept()

        self.wheel(Canvas(self.content))
        self.assertEqual(calls, [-120])

    def test_batch_plugin_reuses_main_application_filter(self):
        from app_plugins.builtin.batch_text_video.numeric_wheel import protect_numeric_wheels

        self.app.combo_box_wheel_guard = self.guard
        try:
            self.assertIs(protect_numeric_wheels(self.content), self.guard)
        finally:
            del self.app.combo_box_wheel_guard
