from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from qt_compat import QtCore, QtGui, QtWidgets, QtTest
from model import ReviewSheetDrafts as drafts
from model import TaskResultOrganizer as organizer
from app_plugins.builtin.task_delivery_review_drafts import ReviewDraftDialog


NOW = date(2026, 11, 22)
CONFIG = {"review_sheet_submitter": "提交人"}


def upload(file_id, **fields):
    return {"id": file_id, "name": f"{file_id}.mp4", "review_routed": True, **fields}


class ReviewSheetDraftTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "drafts.json"
        self.addCleanup(patch.stopall)
        patch.object(drafts, "STATE_FILE", self.path).start()
        self.history = {"items": {}}
        patch.object(drafts, "read_review_history", return_value=self.history).start()

    def test_old_config_goes_to_local_three_column_queue_without_network(self):
        summary = {}
        config = {**CONFIG, "review_sheet_enabled": True, "review_sheet_url": "fake"}
        with patch.object(organizer, "write_review_video_links", side_effect=AssertionError("no Sheets")) as online:
            organizer.save_review_delivery_rows(config, [upload("a"), upload("ordinary", review_routed=False),
                                                upload("skip", final_review_decision="normal_upload")], summary)
        online.assert_not_called()
        self.assertEqual(summary, {"review_draft_count": 1})
        [row] = drafts.review_drafts()
        self.assertEqual(drafts.review_drafts_tsv([row]).split("\t"),
                         [date.today().isoformat(), "提交人",
                          '=HYPERLINK("https://drive.google.com/file/d/a/view","a.mp4")'])

    def test_online_requires_explicit_new_flag(self):
        with patch.object(organizer, "write_review_video_links", return_value=2) as online:
            summary = {}
            organizer.save_review_delivery_rows({**CONFIG, "review_sheet_auto_write": True,
                "review_sheet_url": "fake", "review_sheet_enabled": False}, [upload("a")], summary)
        online.assert_called_once()
        self.assertTrue(online.call_args.args[0]["review_sheet_enabled"])
        self.assertEqual(summary, {"review_sheet_count": 2})
        self.assertFalse(self.path.exists())

    def test_retention_keeps_pasted_and_unpasted_through_future_batches(self):
        now = NOW - timedelta(days=45)
        drafts.stage_review_drafts(CONFIG, [upload("old-1"), upload("old-2")], today=now)
        first_id = drafts.review_drafts()[0]["id"]
        with patch.object(drafts, "record_review_submissions") as track:
            self.assertEqual(drafts.mark_review_drafts_pasted({first_id}), 1)
            self.assertEqual(drafts.mark_review_drafts_pasted({first_id}), 0)
            track.assert_called_once()
        drafts.stage_review_drafts(CONFIG, [upload("new")], today=NOW)
        rows = drafts.review_drafts()
        self.assertEqual([row["date"] for row in rows], [now.isoformat(), now.isoformat(), NOW.isoformat()])
        self.assertEqual([row["pasted"] for row in rows], [True, False, False])

    def test_revision_retries_do_not_duplicate_and_no_draft_is_deleted(self):
        before = upload("a", modifiedTime="2026-11-20T10:00:00Z")
        after = upload("a", modifiedTime="2026-11-22T12:00:00Z", action="updated_file", review_routed=False)
        self.assertEqual(drafts.stage_review_drafts(CONFIG, [before], today=NOW - timedelta(days=2)), 1)
        self.assertEqual(drafts.stage_review_drafts(CONFIG, [before, after], today=NOW), 1)
        self.assertEqual(drafts.stage_review_drafts(CONFIG, [before, after], today=NOW), 0)
        old, current = drafts.review_drafts()
        self.assertTrue(old["superseded"])
        self.assertFalse(current.get("superseded"))
        self.assertFalse(current["pasted"])

    def test_recovers_only_recent_review_uploads_not_confirmed_or_replaced(self):
        known_revision = "2026-11-21T10:00:00Z"
        self.history["items"]["google:known"] = {"review_revision": "time:" + known_revision, "status": "passed"}
        entry = {"source": "upload", "recorded_at": known_revision, "drive_modified_at": known_revision,
                 "remote_prefix": "review/person", "file_name": "file.mp4"}
        ledger = {"records": [
            dict(entry, drive_file_id="yesterday"), dict(entry, drive_file_id="known"),
            dict(entry, drive_file_id="old", recorded_at="2026-09-01T14:00:00Z"),
            dict(entry, drive_file_id="ordinary", remote_prefix="person"),
            dict(entry, drive_file_id="replaced", replacement={"state": "replaced"}),
        ]}
        with patch("model.VideoUploadHistory.load_video_upload_history", return_value=ledger):
            self.assertEqual(drafts.recover_recent_review_drafts(CONFIG, today=NOW), 1)
            self.assertEqual(drafts.recover_recent_review_drafts(CONFIG, today=NOW), 0)
        [row] = drafts.review_drafts()
        self.assertEqual((row["key"], row["date"]), ("google:yesterday", "2026-11-21"))

    def test_corrupt_state_blocks_save_instead_of_overwriting(self):
        self.path.write_bytes(b'{"version":1, "rows":{"bad":{}}}')
        before = self.path.read_bytes()
        with self.assertRaises(ValueError):
            drafts.stage_review_drafts(CONFIG, [upload("a")], today=NOW)
        self.assertEqual(self.path.read_bytes(), before)

    def test_qt_keyboard_and_buttons_paste_exact_rows_and_keep_yesterday_available(self):
        self.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        yesterday = date.today() - timedelta(days=1)
        drafts.stage_review_drafts(CONFIG, [upload("a"), upload("b")], today=yesterday)
        drafts.stage_review_drafts(CONFIG, [upload("c")])
        dialog = ReviewDraftDialog(lambda: CONFIG)
        try:
            self.assertEqual(dialog.day.currentData(), date.today().isoformat())
            self.assertEqual(dialog.table.rowCount(), 1)
            dialog.day.setCurrentIndex(dialog.day.findData(yesterday.isoformat()))
            self.assertEqual([dialog.table.horizontalHeaderItem(i).text() for i in range(3)], list(drafts.HEADERS))
            self.assertEqual(dialog.table.item(0, 2).text(), "a.mp4")
            with patch.object(QtGui.QDesktopServices, "openUrl") as open_url:
                dialog.table.cellDoubleClicked.emit(0, 1)
                open_url.assert_not_called()
                dialog.table.cellDoubleClicked.emit(0, 2)
                open_url.assert_called_once_with(QtCore.QUrl("https://drive.google.com/file/d/a/view"))
            with patch("app_plugins.builtin.task_delivery_review_drafts.set_internal_clipboard_text") as clipboard:
                dialog.copy_all_button.click()
                expected = [f'{yesterday}\t提交人\t=HYPERLINK("https://drive.google.com/file/d/{key}/view","{key}.mp4")'
                            for key in ("a", "b")]
                clipboard.assert_called_with("\n".join(expected))
                dialog.table.selectRow(1)
                QtTest.QTest.keyClick(dialog.table, QtCore.Qt.Key.Key_C, QtCore.Qt.KeyboardModifier.ControlModifier)
                clipboard.assert_called_with(expected[1])
            self.assertFalse(any(row["pasted"] for row in drafts.review_drafts()))
            with patch.object(drafts, "record_review_submissions"):
                dialog.pasted_button.click()
            self.assertEqual(dialog.table.rowCount(), 1)
            dialog.show_pasted.setChecked(True)
            self.assertEqual(dialog.table.rowCount(), 2)
        finally:
            dialog.close()

    def test_new_video_revision_scrolls_to_top_but_does_not_change_clipboard_format(self):
        self.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        today = date.today()
        yesterday = today - timedelta(days=1)
        record = upload("same-link", name="同一成品.mp4", modifiedTime=f"{yesterday}T10:00:00Z")
        drafts.stage_review_drafts(CONFIG, [record], today=yesterday)
        drafts.stage_review_drafts(CONFIG, [upload(f"initial-{i:02}") for i in range(19)], today=today)
        dialog = ReviewDraftDialog(lambda: CONFIG)
        try:
            dialog.show()
            self.app.processEvents()
            dialog.table.scrollToBottom()
            self.assertGreater(dialog.table.verticalScrollBar().value(), 0)
            drafts.stage_review_drafts(CONFIG, [{**record, "modifiedTime": f"{today}T18:56:00Z",
                                                "action": "updated_previous_batch"}], today=today)
            before = self.path.read_bytes()
            dialog.refresh()
            self.assertEqual(dialog.table.rowCount(), 20)
            self.assertEqual(dialog.table.item(0, 2).text(), "【更新版】同一成品.mp4")
            self.assertTrue(dialog.table.item(0, 2).font().bold())
            self.assertEqual(dialog.table.verticalScrollBar().value(), 0)
            self.assertEqual(self.path.read_bytes(), before)
            with patch("app_plugins.builtin.task_delivery_review_drafts.set_internal_clipboard_text") as clipboard:
                dialog.copy_all_button.click()
            copied = clipboard.call_args.args[0].splitlines()
            self.assertTrue(copied[0].endswith('"initial-00.mp4")'))
            self.assertTrue(copied[-1].startswith(f"{today}\t提交人\t=HYPERLINK("))
            self.assertTrue(copied[-1].endswith(f'"【更新版:time:{today}T18:56:00Z】同一成品.mp4")'))
        finally:
            dialog.close()

    def test_drive_updated_action_marks_update_prefix_even_without_prior_history_or_draft(self):
        today = date.today()
        record = upload("only-updated", name="修改后成品.mp4", modifiedTime=f"{today}T12:00:00Z", action="updated")
        self.assertEqual(drafts.stage_review_drafts(CONFIG, [record], today=today), 1)
        [row] = drafts.review_drafts()
        self.assertTrue(row["review_resubmitted"])
        formula = drafts.review_drafts_tsv([row]).split("\t")[2]
        self.assertTrue(formula.endswith(f'"【更新版:time:{today}T12:00:00Z】修改后成品.mp4")'))

    def test_recover_backfills_missing_update_flag_on_existing_draft(self):
        today = date.today()
        stamp = f"{today}T09:30:00Z"
        # Simulate an existing draft saved before drive_action was respected.
        drafts.stage_review_drafts(CONFIG, [upload("existing-upd", name="旧漏标.mp4", modifiedTime=stamp)], today=today)
        self.assertFalse(drafts.review_drafts()[0]["review_resubmitted"])
        ledger = {"records": [{
            "source": "upload",
            "recorded_at": stamp,
            "drive_modified_at": stamp,
            "drive_file_id": "existing-upd",
            "drive_action": "updated_previous_batch",
            "remote_prefix": "review/person",
            "file_name": "旧漏标.mp4",
        }]}
        with patch("model.VideoUploadHistory.load_video_upload_history", return_value=ledger):
            self.assertEqual(drafts.recover_recent_review_drafts(CONFIG, today=today), 0)
        [row] = drafts.review_drafts()
        self.assertTrue(row["review_resubmitted"])

    def test_refresh_keeps_historical_selection_and_shows_today_pending_count(self):
        self.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        today = date.today()
        yesterday = today - timedelta(days=1)
        drafts.stage_review_drafts(CONFIG, [upload("old")], today=yesterday)
        dialog = ReviewDraftDialog(lambda: CONFIG)
        try:
            dialog.day.setCurrentIndex(dialog.day.findData(yesterday.isoformat()))
            drafts.stage_review_drafts(CONFIG, [upload("new")], today=today)
            dialog.refresh()
            self.assertEqual(dialog.day.currentData(), yesterday.isoformat())
            self.assertEqual(dialog.today_button.text(), "回到今天（1 条待填）")
            self.assertFalse(dialog.today_button.isHidden())
            dialog.today_button.click()
            self.assertEqual(dialog.day.currentData(), today.isoformat())
            self.assertTrue(dialog.today_button.isHidden())
            self.assertEqual(dialog.table.item(0, 2).text(), "new.mp4")
        finally:
            dialog.close()

    def test_clipboard_protects_formula_like_people_names(self):
        drafts.stage_review_drafts({"task_submission_creator": "=9\n\t+1"}, [upload("id")], today=NOW)
        tsv = drafts.review_drafts_tsv(drafts.review_drafts())
        self.assertEqual(tsv.split("\t"), [str(NOW), "'=9 +1",
                                           '=HYPERLINK("https://drive.google.com/file/d/id/view","id.mp4")'])

    def test_filename_quotes_and_line_breaks_cannot_change_formula_or_columns(self):
        name = '=项目\t"第一条"\n.mp4'
        drafts.stage_review_drafts(CONFIG, [upload("id", name=name)], today=NOW)
        [row] = drafts.review_drafts()
        row.update(review_resubmitted=True, review_revision="md5:abc")
        tsv = drafts.review_drafts_tsv([row])
        self.assertEqual(len(tsv.splitlines()), 1)
        self.assertEqual(tsv.split("\t"), [str(NOW), "提交人",
            '=HYPERLINK("https://drive.google.com/file/d/id/view","【更新版:md5:abc】=项目 ""第一条"" .mp4")'])
