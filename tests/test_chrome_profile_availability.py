import json
import os
from pathlib import Path
import tempfile
import unittest
from contextlib import closing
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from qt_compat import QtWidgets
from model.AppDataStorage import ApplicationStorage
from model.ChromeProfileAvailability import ChromeProfileAvailability
from PYUI.chrome_runner_pyui import ChromeRunnerDialog


class ChromeProfileAvailabilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.storage = ApplicationStorage(self.root)
        self.namespace = self.storage.for_plugin("chrome_launcher")
        self.old = self.storage.for_plugin("flow_assistant").file("queue.sqlite3")
        self.policy = ChromeProfileAvailability(self.namespace)

    def old_preferences(self):
        preferences = {
            "account_blocks": {
                "example-account": {"kind": "manual"},
                "profile:Profile 4": {"kind": "manual"},
                "profile:Profile 3": {"kind": "disabled"},
            },
            "account_block_links": {"profile:Profile 2": "example-account",
                                    "browser:fixture": "example-account"},
            "browser_blocks": {"profile:Profile 1": "积分不足"},
        }
        with closing(self.old.connect()) as db, db:
            db.execute("CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT)")
            db.execute("INSERT INTO settings VALUES (?, ?)", ("preferences", json.dumps(preferences)))

    def test_imports_manual_profiles_without_changing_legacy_database(self):
        self.old_preferences()
        original = self.old.path.read_bytes()
        self.assertEqual(self.policy.disabled(), {"Profile 2", "Profile 4"})
        self.assertEqual(self.old.path.read_bytes(), original)
        self.assertNotIn("example-account", self.policy.file.path.read_text(encoding="utf-8"))
        self.policy.set_enabled(["Profile 2"], True)
        self.assertEqual(ChromeProfileAvailability(self.namespace).disabled(), {"Profile 4"})
        self.assertEqual(self.old.path.read_bytes(), original)

    def test_source_can_become_available_later_without_overwriting_explicit_choices(self):
        self.assertEqual(self.policy.disabled(), set())
        self.policy.set_enabled(["Profile 2"], True)
        self.old_preferences()
        self.assertEqual(self.policy.disabled(), {"Profile 4"})

    def test_broken_old_database_does_not_mark_migration_finished(self):
        self.old.write_bytes(b"invalid database")
        import sqlite3
        with self.assertRaises(sqlite3.DatabaseError):
            self.policy.disabled()
        self.assertFalse(self.policy.file.exists())

    def test_real_iterator_skips_migrated_profile_in_both_directions(self):
        self.old_preferences()
        config = self.root / 'legacy-config.json'
        config.write_text(json.dumps({"chrome_profile_iterator": {
            "selected_profile_directories": ["Profile 1", "Profile 2", "Profile 3"],
            "next_profile_directory": "Profile 2", "last_profile_directory": "Profile 3",
        }}), encoding="utf-8")
        with patch.object(ChromeRunnerDialog, "load_profiles"), \
             patch.object(ChromeRunnerDialog, "find_chrome_path", return_value=None):
            dialog = ChromeRunnerDialog(config_path=str(config), language_storage=self.namespace)
        self.addCleanup(dialog.deleteLater)
        dialog.profiles = [{"directory": f"Profile {n}", "name": str(n)} for n in (1, 2, 3)]
        dialog.restore_iterator_position()
        with patch.object(dialog, "launch_profile", return_value=(True, None)) as launch:
            self.assertEqual(dialog.launch_previous_profile()["directory"], "Profile 1")
            self.assertEqual(dialog.launch_next_profile()["directory"], "Profile 3")
            self.assertEqual([entry.args[0]["directory"] for entry in launch.call_args_list],
                             ["Profile 1", "Profile 3"])
