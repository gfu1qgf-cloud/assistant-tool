from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from model import DailyQuantityStats as stats


DAY, EARLIER = "2026-09-26", "2026-09-25"
CONFIG = {"daily_quantity_sheet_url": "fixture", "task_submission_creator": "测试人员"}


def external(file_id, slot="03", **fields):
    return {"id": file_id, "drive_file_id": file_id, "file_name": file_id + ".mp4",
            "batch_date": DAY, "batch_slot": slot, "included": True,
            "sheet": "统计", "category": "视频", **fields}


def counts(view):
    return [sum(row[key] for row in view["daily_counts"]) for key in ("01", "02", "03", "total")]


class AllOverviewTests(unittest.TestCase):
    def test_only_add_pending_and_untracked_without_counting_overwrites_or_duplicates(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        config = {**CONFIG, "daily_quantity_categories_file": str(root / "categories.json")}
        state = root / "quantity.sqlite3"
        scope = {"external_videos": [
            external("normal", "01"), external("passed", "02", review_path=True),
            external("pending", review_path=True), external("untracked", review_path=True),
            external("needs-changes", review_path=True), external("ignored", quantity_ignored=True, review_path=True),
            external("marked-revision", possible_revision=True, review_path=True),
            external("explicit-exclusion", included=False, review_path=True),
            external("not-classified", category="", review_path=True),
            # The shortcut lost its revision flag, but the original Drive ID is in upload history.
            external("overwritten", review_path=True), external("orphan-overwrite", review_path=True),
            external("duplicate", review_path=True, md5="a" * 32, size=100),
            external("earlier-copy", batch_date=EARLIER, md5="a" * 32, size=100),
        ]}
        records = [
            {"source": "upload", "drive_file_id": "overwritten", "batch_date": EARLIER, "drive_action": "uploaded"},
            {"source": "upload", "drive_file_id": "overwritten", "batch_date": DAY, "drive_action": "updated_previous_batch"},
            {"source": "upload", "drive_file_id": "orphan-overwrite", "batch_date": DAY, "drive_action": "updated_previous_batch"},
        ]
        history = {"items": {"google:passed": {"status": "passed"},
                             "google:pending": {"status": "pending"},
                             "google:needs-changes": {"status": "needs_changes"}}}
        key = stats._scope_key(config, root)
        seed = stats._load_state(state, scope=key)
        seed[key] = scope
        stats._save_state(state, seed)
        with patch.object(stats, "read_review_history", return_value=history), \
             patch.object(stats, "all_video_upload_records", return_value=records) as ledger, \
             patch.object(stats, "_save_state", side_effect=AssertionError("view must not save")):
            fill_groups, _ = stats._quantity_groups(config, root, scope, records, read_only=True)
            fill = {"daily_counts": stats._daily_count_rows({g: v for g, v in fill_groups.items() if g[1] == DAY})}
            view = stats.daily_quantity_panel_snapshot(config, root, DAY, {"all_overview"}, state)
            ledger.assert_called_once_with(config, read_only=True)
        self.assertEqual(counts(fill), [1, 1, 0, 2])
        self.assertEqual(counts(view["all_overview"]), [1, 1, 2, 4])
        self.assertEqual(stats._load_state(state)[key], scope)

    def test_upload_ledger_counts_pending_first_delivery_on_its_original_day_only(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        config = {**CONFIG, "daily_quantity_categories_file": str(root / "categories.json")}
        project = root / "1102"
        project.mkdir()
        (project / "任务登记表格.ods").touch()
        task = SimpleNamespace(task_id="171", source_row=2, daily_stat_sheet="统计", daily_stat_category="视频")
        record = {"source": "upload", "local_file": str(project/"171"/"clip.mp4"),
                  "task": {"id": "171"}, "logical_key": "first-video", "drive_file_id": "same-link",
                  "file_name": "original.mp4", "batch_date": EARLIER, "batch_slot": "02",
                  "remote_prefix": "review", "drive_action": "uploaded"}
        old_update = dict(record, batch_date=DAY, batch_slot="03", drive_action="updated_previous_batch")
        orphan = dict(old_update, logical_key="orphan", drive_file_id="orphan")
        new_pending = dict(record, logical_key="new", drive_file_id="new", batch_date=DAY, batch_slot="01")
        with patch.object(stats, "ReadTaskOds2", return_value=([task], {"matched_headers": {
                    "daily_stat_sheet": "统计", "daily_stat_category": "视频"}})), \
             patch.object(stats, "read_review_history", return_value={"items": {}}):
            records = [record, old_update, orphan, new_pending]
            self.assertEqual(stats._quantity_groups(config, root, {}, records, read_only=True)[0], {})
            self.assertEqual(counts(stats._all_delivery_overview(config, root, EARLIER, {}, records)), [0, 1, 0, 1])
            self.assertEqual(counts(stats._all_delivery_overview(config, root, DAY, {}, records)), [1, 0, 0, 1])


if __name__ == "__main__":
    unittest.main()
