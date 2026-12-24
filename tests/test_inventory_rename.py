import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from qt_compat import QtCore, QtTest, QtWidgets
from model.InventoryManager import InventoryStore, MaterialNameConflictError
from PYUI.utility_managers_pyui import InventoryManagerDialog


class MaterialRenameTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.store = InventoryStore(root / "inventory.json", root / "library")
        source = root / "source.txt"
        source.write_text("original", encoding="utf-8")
        self.material = self.store.add_material("Intro", [source])
        self.other = self.store.add_material("广告背景", [source])

    def test_rename_changes_only_catalog_and_linked_person_labels(self):
        person = self.store.add_person("示例人物")
        self.store.import_materials_to_person(person["id"], [self.material["id"]])
        directory = Path(self.material["path"])
        files = {file.name: file.read_bytes() for file in directory.iterdir()}
        new = self.store.rename_material(self.material["id"], "  intro ")
        self.assertEqual(new["name"], "intro")
        for field in ("id", "path", "sources", "created_at"):
            self.assertEqual(new[field], self.material[field])
        [profile] = self.store.list_people()
        [reference] = profile["sources"]
        self.assertEqual((reference["value"], reference["label"], reference["original_path"]),
                         (self.material["id"], "intro", str(directory.resolve())))
        self.assertEqual({file.name: file.read_bytes() for file in directory.iterdir()}, files)

    def test_duplicate_empty_and_same_name_never_overwrite_record(self):
        before = self.store.path.read_bytes()
        with self.assertRaises(MaterialNameConflictError):
            self.store.rename_material(self.material["id"], " 广告背景 ")
        with self.assertRaises(ValueError):
            self.store.rename_material(self.material["id"], " ")
        with self.assertRaises(KeyError):
            self.store.rename_material("missing", "新标题")
        self.store.rename_material(self.material["id"], "Intro")
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_rename_toolbar_and_f2_keep_id_selected_and_preserve_search(self):
        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        dialog = InventoryManagerDialog(self.store)
        try:
            dialog.show()
            dialog.activateWindow()
            dialog.tabs.setCurrentWidget(dialog.material_tab)
            table = dialog.material_table
            self.assertFalse(dialog.material_rename_btn.isEnabled())
            row = next(i for i in range(table.rowCount()) if table.item(i, 0).text() == "Intro")
            table.selectRow(row)
            self.assertTrue(dialog.material_rename_btn.isEnabled())
            with patch.object(QtWidgets.QInputDialog, "getText", return_value=("片头", True)) as prompt, \
                 patch.object(dialog, "_request_directory_stats") as stats:
                dialog.material_rename_btn.click()
                self.assertEqual(prompt.call_args.kwargs["text"], "Intro")
                stats.assert_not_called()
            self.assertEqual(dialog._selected_material()["id"], self.material["id"])
            self.assertEqual(dialog._selected_material()["name"], "片头")
            table.setFocus()
            app.processEvents()
            with patch.object(QtWidgets.QInputDialog, "getText", return_value=("新版片头", True)) as prompt:
                QtTest.QTest.keyClick(table, QtCore.Qt.Key.Key_F2)
                prompt.assert_called_once()
            self.assertEqual(dialog._selected_material()["name"], "新版片头")
            dialog.material_search.edit.setText("广告")
            self.assertFalse(dialog.material_rename_btn.isEnabled())
        finally:
            dialog.close()
