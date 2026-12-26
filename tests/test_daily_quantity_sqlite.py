"""Exercise the real SQLite migration, indexes and offline write paths."""
import json
from pathlib import Path
import sqlite3
import tempfile
from unittest import TestCase
from unittest.mock import patch

from model import DailyQuantityStats as stats
from model.AppDataStorage import ApplicationStorage
from model.DailyQuantityCopy import update_cached_counts
from model.DailyQuantityStore import DailyQuantityStore, QuantityStoreError


DAY = "2026-09-26"
OTHER_DAY = "2026-09-27"


class DailyQuantitySqliteTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "DailyQuantityStats.sqlite3"
        self.legacy = self.path.with_suffix(".json")
        self.config = {"daily_quantity_sheet_url": "synthetic", "task_submission_creator": "本人"}
        self.key = stats._scope_key(self.config, self.root)
        self.other_key = stats._scope_key(dict(self.config, daily_quantity_sheet_url="unrelated"), self.root)
        self.preview = update_cached_counts(None, DAY, [], [], normalize=str)
        self.cell = json.dumps(["统计", DAY, "01", "甲", "本人"])
        self.future_cell = json.dumps(["统计", "2999-12-31", "01", "甲", "本人"])
        self.seed = {
            self.key: {
                "external_videos": [
                    {"id": "a", "drive_file_id": "a", "file_name": "a.mp4", "batch_date": DAY,
                     "batch_slot": "03", "sheet": "统计", "category": "甲", "included": True},
                    {"id": "b", "drive_file_id": "b", "file_name": "b.mp4", "batch_date": OTHER_DAY,
                     "batch_slot": "02", "sheet": "统计", "category": "甲", "included": False,
                     "quantity_ignored": True},
                ],
                "local_previews": {"本人": {DAY: self.preview}, "空制作人": {}},
                "review_overrides": {"a": True},
                "manual_review": {"a": "passed"},
                "cells": {self.cell: {"written": 7}, self.future_cell: {"written": 1}, "broken id": {"written": 0}},
                "daily_scans": {DAY: {"folder_id": "synthetic"}},
                "last_manual_refresh": {"latest_date": DAY},
                "future_extension": {"arbitrary": [1, None, "资料"]},
            },
            self.other_key: {"external_videos": [], "local_previews": {}, "cells": {}, "extension": False},
        }
        self.legacy.write_text(json.dumps(self.seed, ensure_ascii=False), encoding="utf-8")
        self.original = self.legacy.read_bytes()
        self.store = DailyQuantityStore(self.path)

    def test_a_complete_migration_preserves_original_bytes_and_separates_scope(self):
        self.assertEqual(self.store.load(), self.seed)
        self.assertEqual(self.legacy.read_bytes(), self.original)
        with self.store.snapshot() as db:
            self.assertEqual(db.execute("PRAGMA quick_check").fetchone(), ("ok",))
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(), ("wal",))
            plan = db.execute("""EXPLAIN QUERY PLAN SELECT payload FROM dq_videos INDEXED BY dq_video_day
                                  WHERE scope=? AND day=? ORDER BY ordinal""", (self.key, DAY)).fetchall()
            self.assertIn("dq_video_day", str(plan))
        scoped = self.store.load(self.key)
        scoped[self.key]["manual_review"]["a"] = "needs_changes"
        self.store.save(scoped)
        self.assertEqual(self.store.load(self.other_key)[self.other_key], self.seed[self.other_key])
        self.assertEqual(self.store.load(self.key)[self.key]["manual_review"]["a"], "needs_changes")
        self.assertEqual(self.legacy.read_bytes(), self.original)

    def test_only_requested_day_loaded_and_progress_matches_legacy(self):
        self.store.load()
        with patch.object(stats, "_review_index", return_value={}):
            snapshot = stats.daily_quantity_panel_snapshot(self.config, self.root, DAY,
                       {"videos", "progress"}, self.path)
        self.assertEqual([item["id"] for item in snapshot["videos"]], ["a"])
        self.assertEqual(snapshot["progress"], stats.daily_quantity_sync_progress(self.config, self.root, self.legacy))
        self.assertEqual(snapshot["progress"]["dates"], [{"date": DAY, "cells": 1}])
        self.assertFalse(stats.cached_daily_quantity_preview(self.config, self.root, DAY, self.path)["cache_miss"])
        other = dict(self.config, task_submission_creator="别人")
        self.assertTrue(stats.cached_daily_quantity_preview(other, self.root, DAY, self.path)["cache_miss"])

    def test_older_day_string_still_invalidates_preview_of_revision(self):
        self.seed[self.key]["external_videos"][0].update(possible_revision=True, batch_date=DAY+"T00:00:00")
        self.legacy.write_text(json.dumps(self.seed), encoding="utf-8")
        self.assertTrue(stats.cached_daily_quantity_preview(self.config, self.root, DAY, self.path)["cache_stale"])

    def test_corrupt_legacy_never_marks_initialized_and_can_retry(self):
        self.legacy.write_bytes(b"not json")
        with self.assertRaisesRegex(QuantityStoreError, "旧每日数量"):
            self.store.load()
        self.assertEqual(self.legacy.read_bytes(), b"not json")
        conn = sqlite3.connect(self.path)
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone(), (0,))
            self.assertEqual(conn.execute("SELECT name FROM sqlite_master").fetchall(), [])
        finally:
            conn.close()
        self.legacy.write_bytes(self.original)
        self.assertEqual(self.store.load(), self.seed)

    def test_interrupted_import_rolls_back_and_unknown_schema_is_not_overwritten(self):
        write = self.store._write_scope
        def interrupt(db, key, state, version):
            write(db, key, state, version)
            raise OSError("simulated power loss")
        with patch.object(self.store, "_write_scope", side_effect=interrupt):
            with self.assertRaises(OSError):
                self.store.load()
        self.assertEqual(self.legacy.read_bytes(), self.original)
        self.assertEqual(DailyQuantityStore(self.path).load(), self.seed)
        conn = sqlite3.connect(self.path)
        try:
            conn.execute("PRAGMA user_version=99")
        finally:
            conn.close()
        with self.assertRaisesRegex(QuantityStoreError, "版本不兼容"):
            self.store.load()

    def test_migration_refuses_changed_legacy_at_commit(self):
        original = self.store._write_scope
        def concurrent_legacy_write(*args):
            original(*args)
            self.legacy.write_bytes(self.original + b"\n")
        with patch.object(self.store, "_write_scope", side_effect=concurrent_legacy_write), \
                self.assertRaisesRegex(QuantityStoreError, "旧记录发生变化"):
            self.store.load()
        self.assertEqual(self.legacy.read_bytes(), self.original + b"\n")
        self.assertEqual(DailyQuantityStore(self.path).load(), self.seed)

    def test_guarded_storage_resolves_database_under_the_same_data_root(self):
        checks = []
        class Guard:
            def check(self, path, *, write=False):
                path = Path(path)
                checks.append(path)
                if not path.is_relative_to(data):
                    raise OSError("outside verified storage")

        data = self.root / "protected-data"
        data.mkdir()
        mapped = data / self.path.name
        (data / self.legacy.name).write_bytes(self.original)
        host = ApplicationStorage(data, guard=Guard(), redirects=[
            (self.path, mapped), (self.legacy, data / self.legacy.name),
        ])
        with patch("model.DailyQuantityStore.data_file", host.file_at):
            self.assertEqual(DailyQuantityStore(self.path).load(), self.seed)
        self.assertTrue(mapped.is_file())
        self.assertFalse(self.path.exists())
        self.assertIn(mapped, checks)

    def test_concurrent_snapshot_sees_old_commit_and_rejects_stale_write(self):
        stale = self.store.load(self.key)
        with self.store.snapshot() as reader:
            self.assertEqual(self.store.version(reader, self.key), 1)
            with self.store._connection(read_only=False) as writer:
                writer.execute("BEGIN IMMEDIATE")
                writer.execute("UPDATE dq_scope SET revision=revision+1 WHERE scope=?", (self.key,))
                self.assertEqual(self.store.version(reader, self.key), 1)
                writer.commit()
            self.assertEqual(self.store.version(reader, self.key), 1)
        stale[self.key]["manual_review"].clear()
        with self.assertRaisesRegex(QuantityStoreError, "另一个窗口"):
            self.store.save(stale)
        self.assertEqual(self.store.load(self.key)[self.key], self.seed[self.key])

    def test_offline_refresh_replaces_only_requested_creator_day(self):
        # Verify a second cached day does not make Refresh rewrite or delete the first.
        self.store.load()
        with patch.object(stats, "load_sheets_service", side_effect=AssertionError("must not contact Google")), \
                patch.object(stats, "_review_index", return_value={}), \
                patch.object(stats, "_quantity_groups", return_value=({}, [])), \
                patch.object(DailyQuantityStore, "_write_scope", side_effect=AssertionError("full rewrite")):
            result = stats.reconcile_daily_quantity(self.config, self.root, records=[], state_path=self.path,
                       only_dates=[OTHER_DAY], write_cloud=False)
        self.assertTrue(result["offline"])
        self.assertEqual(set(result["preview_days"]), {OTHER_DAY})
        updated = self.store.load(self.key)[self.key]
        old = self.seed[self.key]
        self.assertEqual(updated["local_previews"]["本人"][DAY], self.preview)
        self.assertEqual(set(updated["local_previews"]["本人"]), {DAY, OTHER_DAY})
        self.assertEqual({k: v for k, v in updated.items() if k != "local_previews"},
                         {k: v for k, v in old.items() if k != "local_previews"})
        self.assertEqual(self.legacy.read_bytes(), self.original)

    def test_real_classification_and_manual_review_paths_use_the_sqlite_state(self):
        stats.update_external_video_records(self.config, self.root, [
            {"id": "a", "batch_date": OTHER_DAY, "batch_slot": "02", "included": True,
             "sheet": "统计", "category": "修改后"},
        ], self.path)
        with patch.object(stats, "_review_index", return_value={}), \
                patch.object(stats, "all_video_upload_records", return_value=[]):
            day = stats.external_video_records(self.config, self.root, self.path, day=OTHER_DAY)
            with patch.object(DailyQuantityStore, "_write_scope",
                              side_effect=AssertionError("manual review must not rewrite all videos and cells")):
                stats.set_daily_quantity_manual_review(self.config, self.root, ["a"], "pending", self.path)
        self.assertEqual([item["id"] for item in day], ["a", "b"])
        self.assertEqual(day[0]["category"], "修改后")
        updated = self.store.load(self.key)[self.key]
        self.assertEqual(updated["manual_review"]["a"], "pending")
        self.assertEqual(updated["review_overrides"], {"a": True})
        self.assertTrue(updated["external_videos"][1]["quantity_ignored"])
        self.assertEqual(updated["cells"][self.cell]["written"], 7)
        self.assertEqual(updated["local_previews"]["本人"][DAY], self.preview)
        self.assertIn(OTHER_DAY, updated["local_previews"]["本人"])
        self.assertEqual(self.legacy.read_bytes(), self.original)
