import errno
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from model import InventoryManager as inventory
from model.InventoryManager import InventoryStore
from model.InventoryBackground import inventory_resources
from model.BackgroundTasks import BackgroundTaskHandle, BackgroundTaskManager
from PYUI.utility_managers_pyui import InventoryManagerDialog
from qt_compat import QtCore, QtTest, QtWidgets
from test_background_plugin_jobs import Context


class PeopleCleanupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = InventoryStore(self.root / "inventory.json", self.root / "library")
        self.person = self.store.add_person("人物", metadata={"角色": "示例"})
        self.material = Path(self.person["material_path"])

    def test_removes_nested_and_unregistered_empties_but_keeps_profiles_and_files(self):
        (self.material / "空批次" / "空子目录" / "最深").mkdir(parents=True)
        (self.store.people_root / "遗留空目录" / "子目录").mkdir(parents=True)
        (self.material / "混合" / "空支").mkdir(parents=True)
        asset = self.material / "混合" / "样片.mp4"
        asset.write_bytes(b"asset")
        hidden_file = self.material / "标记"
        hidden_file.mkdir()
        (hidden_file / ".keep").write_bytes(b"")
        staging = self.store.people_root / ".import-in-progress.tmp"
        staging.mkdir()
        other = self.store.material_root / "常规素材" / "空目录"
        other.mkdir(parents=True)
        before = self.store.path.read_bytes()

        result = self.store.check_people()

        self.assertEqual(result["empty_folders_removed"], 6)
        self.assertEqual(result["empty_folders_skipped"], 0)
        self.assertEqual(result["removed"], [])
        self.assertEqual(result["kept"][0]["id"], self.person["id"])
        self.assertFalse((self.material / "空批次").exists())
        self.assertFalse((self.store.people_root / "遗留空目录").exists())
        self.assertFalse((asset.parent / "空支").exists())
        self.assertEqual(asset.read_bytes(), b"asset")
        for directory in (self.material, self.store.people_root, hidden_file, other, staging):
            self.assertTrue(directory.is_dir())
        self.assertEqual(self.store.path.read_bytes(), before)
        self.assertEqual(self.store.check_people()["empty_folders_removed"], 0)

    def test_skips_a_real_directory_link_and_does_not_walk_the_target(self):
        outside = self.root / "外部"
        (outside / "务必保留的空目录").mkdir(parents=True)
        link = self.material / "链接"
        if os.name == "nt":
            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(outside)],
                           check=True, capture_output=True, timeout=10)
            self.assertTrue(link.is_junction())
        else:
            link.symlink_to(outside, target_is_directory=True)
        other = self.material / "普通空目录"
        other.mkdir()

        self.assertEqual(self.store.check_people()["empty_folders_removed"], 1)
        self.assertTrue(link.is_dir())
        self.assertTrue((outside / "务必保留的空目录").is_dir())
        self.assertFalse(other.exists())

    def test_inaccessible_folder_does_not_block_other_cleanup(self):
        denied, empty = self.material / "无权限", self.material / "空文件夹"
        denied.mkdir()
        empty.mkdir()
        original = os.scandir

        def scandir(path):
            if Path(path) == denied:
                raise PermissionError(errno.EACCES, "test permission denied", str(path))
            return original(path)

        with patch.object(inventory.os, "scandir", side_effect=scandir):
            result = self.store.check_people()
        self.assertEqual(result["empty_folders_removed"], 1)
        self.assertEqual(result["empty_folders_skipped"], 1)
        self.assertTrue(denied.is_dir())
        self.assertFalse(empty.exists())

    def test_does_not_remove_folder_that_received_file_after_enumeration(self):
        target = self.material / "刚收到文件"
        target.mkdir()
        original = inventory.data_directory

        def managed(path):
            if Path(path) == target:
                (target / "新素材.jpg").write_bytes(b"new")
            return original(path)

        with patch.object(inventory, "data_directory", side_effect=managed):
            result = self.store.check_people()
        self.assertEqual(result["empty_folders_removed"], 0)
        self.assertEqual((target / "新素材.jpg").read_bytes(), b"new")

    def test_background_scan_waits_for_inventory_writer_and_updates_visible_count(self):
        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        manager = BackgroundTaskManager(max_parallel=3)
        main = QtWidgets.QWidget()
        dialog = InventoryManagerDialog(self.store, main, context=Context(manager, main))
        empty = self.material / "待清理"
        empty.mkdir()
        release = threading.Event()
        writer = manager.submit(owner="writer", title="导入素材", runner=lambda _p, _c: release.wait(5),
                                payload={}, kind="cpu", resources=inventory_resources(self.store))
        try:
            with patch.object(QtWidgets.QMessageBox, "information", side_effect=AssertionError("background modal")):
                dialog.check_people()
                handle = dialog.material_copy_thread
                self.assertIsInstance(handle, BackgroundTaskHandle)
                self.assertEqual(manager.get(handle.task_id)["status"], "queued")
                self.assertTrue(empty.exists())
                dialog.close()
                release.set()
                for _ in range(250):
                    if manager.is_settled():
                        break
                    QtTest.QTest.qWait(10)
                self.assertEqual(manager.get(writer.task_id)["status"], "succeeded")
                self.assertEqual(manager.get(handle.task_id)["status"], "succeeded")
                self.assertIsNone(dialog.material_copy_thread)
                self.assertFalse(empty.exists())
                self.assertTrue(self.material.is_dir())
                self.assertIn("清理 1 个空文件夹", dialog.person_status_label.text())
        finally:
            release.set()
            for _ in range(200):
                if manager.is_settled():
                    break
                QtTest.QTest.qWait(10)
            manager.shutdown()
            main.deleteLater()
            manager.deleteLater()
            app.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
