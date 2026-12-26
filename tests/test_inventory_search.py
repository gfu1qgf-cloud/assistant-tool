import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from qt_compat import QtCore, QtTest, QtWidgets
from model.InventoryManager import InventoryStore
from PYUI.utility_managers_pyui import InventoryManagerDialog


class InventorySearchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        self.store = InventoryStore(root / "inventory.json", root / "materials")
        self.paper = self.store.add_item("A4 打印纸", 15, 0)
        self.ink = self.store.add_item("A4 墨盒", 0, 5)
        self.store.add_item("胶带", 10, 0)
        self.dialog = InventoryManagerDialog(self.store)
        self.addCleanup(self.dialog.close)

    def visible_names(self, table=None):
        table = self.dialog.table if table is None else table
        return [table.item(row, 0).text() for row in range(table.rowCount()) if not table.isRowHidden(row)]

    def select_item(self, name, table=None):
        table = self.dialog.table if table is None else table
        row = next(row for row in range(table.rowCount()) if table.item(row, 0).text() == name)
        table.selectRow(row)

    def test_live_search_and_clear_never_reload_inventory(self):
        search = self.dialog.inventory_search.edit
        with patch.object(self.store, "summary", side_effect=AssertionError("Search must not reload inventory")):
            QtTest.QTest.keyClicks(search, "a4")
            self.assertCountEqual(self.visible_names(), ["A4 打印纸", "A4 墨盒"])
            self.assertIn("2 / 3", self.dialog.inventory_search.count.text())
            search.setText("  a4  高危报警 ")
            self.assertEqual(self.visible_names(), ["A4 墨盒"])
            search.setText("找不到的库存")
            self.assertEqual(self.visible_names(), [])
            self.assertIn("没找到", self.dialog.inventory_search.count.text())
            search.clear()
            self.assertCountEqual(self.visible_names(), ["A4 打印纸", "A4 墨盒", "胶带"])
            self.assertEqual(self.dialog.inventory_search.count.text(), "共 3 项")

    def test_hidden_selection_is_cleared_and_never_an_action_target(self):
        self.select_item("A4 打印纸")
        self.assertTrue(self.dialog.delete_button.isEnabled())
        self.dialog.inventory_search.edit.setText("墨盒")
        self.assertIsNone(self.dialog._current_inventory_item())
        self.assertFalse(self.dialog.delete_button.isEnabled())
        self.assertFalse(self.dialog.edit_button.isEnabled())
        self.assertFalse(self.dialog.stock_button.isEnabled())
        self.select_item("A4 墨盒")
        self.assertTrue(self.dialog.stock_button.isEnabled())
        with patch.object(QtWidgets.QInputDialog, "getDouble", return_value=(2, True)), \
             patch.object(self.store, "add_stock", wraps=self.store.add_stock) as add_stock:
            self.dialog.stock_button.click()
            add_stock.assert_called_once_with(self.ink["id"], 2)
        self.assertEqual(self.visible_names(), ["A4 墨盒"])
        self.assertEqual(self.dialog._selected_id_without_message(), self.ink["id"])

    def test_filter_is_reapplied_after_sorting_and_refresh(self):
        self.dialog.inventory_search.edit.setText("a4")
        table = self.dialog.table
        table.sortItems(0, QtCore.Qt.SortOrder.AscendingOrder)
        self.app.processEvents()
        ascending = self.visible_names()
        self.assertCountEqual(ascending, ["A4 打印纸", "A4 墨盒"])
        table.sortItems(0, QtCore.Qt.SortOrder.DescendingOrder)
        self.app.processEvents()
        self.assertEqual(self.visible_names(), list(reversed(ascending)))
        self.store.add_item("A4 文件袋", 10, 0)
        self.store.update_item(self.paper["id"], "A3 打印纸", 15, 0)
        self.dialog.refresh()
        self.assertCountEqual(self.visible_names(), ["A4 文件袋", "A4 墨盒"])
        self.assertIn("2 / 4", self.dialog.inventory_search.count.text())

    def test_find_shortcut_focuses_search_in_the_current_tab(self):
        dialog = self.dialog
        dialog.show()
        dialog.activateWindow()
        for page, table, bar in (
            (dialog.inventory_tab, dialog.table, dialog.inventory_search),
            (dialog.material_tab, dialog.material_table, dialog.material_search),
            (dialog.person_tab, dialog.people_table, dialog.people_search),
        ):
            dialog.tabs.setCurrentWidget(page)
            bar.edit.setText("关键字")
            table.setFocus()
            self.app.processEvents()
            QtTest.QTest.keyClick(table, QtCore.Qt.Key.Key_F, QtCore.Qt.KeyboardModifier.ControlModifier)
            self.assertTrue(bar.edit.hasFocus())
            self.assertEqual(bar.edit.selectedText(), "关键字")

    def test_material_search_matches_original_source_and_does_not_scan(self):
        root = Path(self.directory.name)
        source = root / "original-PEARL.mov"
        source.write_bytes(b"fixture")
        self.store.add_material("片头素材", [source])
        other = root / "background.wav"
        other.write_bytes(b"fixture")
        self.store.add_material("片尾音乐", [other])
        dialog = self.dialog
        dialog.refresh_materials()
        search, table = dialog.material_search, dialog.material_table
        self.select_item("片尾音乐", table)
        with patch.object(self.store, "list_materials", side_effect=AssertionError("Search must not reload")), \
             patch.object(dialog, "_directory_stats", side_effect=AssertionError("Search must not scan")):
            search.edit.setText("片头 pearl")
            self.assertEqual(self.visible_names(table), ["片头素材"])
            self.assertIn("1 / 2", search.count.text())
            self.assertIsNone(dialog._selected_material(show_message=False))
            self.select_item("片头素材", table)
            self.assertEqual(dialog._selected_material()["name"], "片头素材")
            search.edit.clear()
            self.assertCountEqual(self.visible_names(table), ["片头素材", "片尾音乐"])

    def test_people_search_matches_bound_sheet_and_survives_catalog_refresh(self):
        link = "https://docs.google.com/spreadsheets/d/demo_person_sheet_1234567890abcdef/edit?gid=42"
        self.store.add_person("灯光替身", google_sheet_links=[link])
        self.store.add_person("灯光主角")
        dialog = self.dialog
        dialog.refresh_people()
        search, table = dialog.people_search, dialog.people_table
        self.select_item("灯光主角", table)
        with patch.object(self.store, "list_people", side_effect=AssertionError("Search must not reload")), \
             patch.object(dialog, "_directory_stats", side_effect=AssertionError("Search must not scan")):
            search.edit.setText("灯光 gid=42")
            self.assertEqual(self.visible_names(table), ["灯光替身"])
            self.assertIsNone(dialog._selected_person(show_message=False))
            table.sortItems(0, QtCore.Qt.SortOrder.AscendingOrder)
            self.app.processEvents()
            self.assertEqual(self.visible_names(table), ["灯光替身"])
        self.store.add_person("新替身", google_sheet_links=[link])
        dialog.refresh_people()
        self.assertEqual(self.visible_names(table), ["灯光替身"])
        search.edit.setText("gid=42")
        self.assertCountEqual(self.visible_names(table), ["灯光替身", "新替身"])


if __name__ == "__main__":
    unittest.main()
