import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "minimal")

from qt_compat import QtCore, QtTest, QtWidgets
import app_paths
from model.TableRuleSamples import (clipboard_html, load_sample, prefer_clipboard_values,
                                    read_clipboard_table, save_sample, shift_merges)
from model.TableRuleTrial import GOOGLE_SAMPLE
from PYUI.review_sheet_lex import ReviewSheetLexDialog
from PYUI.table_rule_test_grid import pack_tsv


HTML = ('<google-sheets-html-origin><table><colgroup><col><col><col></colgroup><tbody>'
        '<tr><td colspan="2">节目 &amp; 标题</td><td rowspan="2">第一行<br>第二行</td></tr>'
        '<tr><td>编号</td><td>姓名</td></tr></tbody></table></google-sheets-html-origin>')
CELLS = [["节目 & 标题", "", "第一行\n第二行"], ["编号", "姓名", ""]]
MERGES = [(0, 0, 1, 2), (0, 2, 2, 1)]


class StoredSamplesTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        patcher = patch.object(app_paths, "DATA_ROOT", self.root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_review_and_task_have_two_distinct_shared_sample_files(self):
        self.assertIsNone(load_sample("review_write"))
        save_sample("review_read", CELLS, MERGES)
        self.assertEqual(load_sample("review_write"), (CELLS, MERGES))
        self.assertIsNone(load_sample("task_read"))
        save_sample("task_write", [["任务编号"], ["18"]], [])
        self.assertEqual(load_sample("task_read"), ([["任务编号"], ["18"]], []))
        self.assertEqual(load_sample("review_read"), (CELLS, MERGES))
        with self.assertRaisesRegex(ValueError, "被覆盖"):
            save_sample("review_write", [["表头", "不能隐藏该值"]], MERGES)
        self.assertEqual(load_sample("review_read"), (CELLS, MERGES))

    def test_google_style_html_merges_roundtrip_and_plain_text(self):
        self.assertEqual(read_clipboard_table(HTML), (CELLS, MERGES))
        self.assertEqual(read_clipboard_table(clipboard_html(CELLS, MERGES)), (CELLS, MERGES))
        values = [["保留 TSV 的原文字", "", "第一行\n第二行"], CELLS[1]]
        self.assertEqual(prefer_clipboard_values((CELLS, MERGES), values), (values, MERGES))
        self.assertEqual(prefer_clipboard_values((CELLS, MERGES), [["纯文本布局不同"]]), (CELLS, MERGES))
        self.assertEqual(shift_merges(MERGES, 0, 1, 1), [(0, 0, 1, 2), (0, 2, 3, 1)])
        self.assertEqual(shift_merges(MERGES, 0, 0, -1), [])


class SampleDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        patches = (
            patch.object(app_paths, "DATA_ROOT", Path(directory.name)),
            patch.object(ReviewSheetLexDialog, "attach_lex_editor"),
            patch("model.GoogleSheetsHelper.load_sheets_service", side_effect=AssertionError("No Google")),
            patch("model.TaskSubmissionHelper.load_sheets_service", side_effect=AssertionError("No Google")),
        )
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def dialog(self, kind):
        dialog = ReviewSheetLexDialog(None, kind)
        dialog.show()
        dialog.activateWindow()
        self.app.processEvents()
        self.addCleanup(dialog.close)
        return dialog

    @staticmethod
    def wait_for_trial(dialog):
        deadline = time.monotonic() + 12
        while dialog.trial is not None and time.monotonic() < deadline:
            QtTest.QTest.qWait(20)
        if dialog.trial is not None:
            raise AssertionError("F5 did not complete")

    def test_ctrl_v_preserves_merges_then_reopens_in_other_editor(self):
        reader = self.dialog("review_read")
        reader.sample.set_values([])
        reader.sample.setCurrentCell(0, 0)
        clipboard = QtWidgets.QApplication.clipboard()
        self.addCleanup(clipboard.clear)
        mime = QtCore.QMimeData()
        mime.setText(pack_tsv(CELLS))
        mime.setHtml(HTML)
        clipboard.setMimeData(mime)
        QtTest.QTest.keyClick(reader.sample, QtCore.Qt.Key.Key_V, QtCore.Qt.KeyboardModifier.ControlModifier)
        self.assertIn("保留 2 个合并", reader.sample_status.text())
        self.assertEqual(reader.sample.columnSpan(0, 0), 2)
        self.assertEqual(reader.sample.rowSpan(0, 2), 2)
        reader.sample.setCurrentCell(0, 0)
        with self.assertRaisesRegex(ValueError, "部分重叠"):
            reader.sample.paste_data([["不覆盖"]])
        reader.save_sample.click()
        writer = self.dialog("review_write")
        self.assertEqual(writer.sample.merges, MERGES)
        self.assertEqual(writer.sample.cell(0, 0), CELLS[0][0])
        self.assertEqual(writer.sample.rowSpan(0, 2), 2)
        writer.sample.set_values([])
        writer.sample.setCurrentCell(0, 0)
        clipboard.setText(pack_tsv(CELLS))
        writer.sample.paste_cells()
        self.assertEqual(writer.sample.merges, [])
        self.assertIn("未提供", writer.sample_status.text())
        self.assertEqual(load_sample("review_write")[1], MERGES)

    def test_two_f5_runs_are_detached_and_do_not_save(self):
        dialog = self.dialog("review_write")
        values = [["提交日期", "提交人员", "成品链接"],
                  ["2026-12-04", "其他人", "旧记录", "侧边说明"]]
        # The existing merged note shifts with the old row when F5 inserts a new one.
        merges = [(1, 3, 1, 2)]
        dialog.sample.set_values(values, merges=merges)
        dialog.save_sample.click()
        before = load_sample("review_read")
        seen = None
        for _ in range(2):
            QtTest.QTest.keyClick(dialog, QtCore.Qt.Key.Key_F5)
            self.wait_for_trial(dialog)
            self.assertTrue(dialog.preview_available, dialog.output.toPlainText())
            self.assertFalse(dialog.save_sample.isEnabled())
            self.assertFalse(dialog.preview.editTriggers())
            self.assertEqual(dialog.preview.columnSpan(2, 3), 2)
            self.assertEqual(dialog.sample.values(), values)
            self.assertEqual(dialog.sample.merges, merges)
            self.assertEqual(load_sample("review_read"), before)
            if seen is not None:
                self.assertEqual(dialog.preview.values(), seen)
            seen = dialog.preview.values()
        dialog.undo_preview.click()
        self.assertIs(dialog.grid_stack.currentWidget(), dialog.sample)
        self.assertTrue(dialog.save_sample.isEnabled())
        self.assertEqual(dialog.sample.columnSpan(1, 3), 2)

    def test_write_inside_non_anchor_of_merge_is_reported(self):
        dialog = self.dialog("review_write")
        dialog.sample.set_values([["提交日期", "提交人员", "成品链接"], []], merges=[(1, 0, 1, 2)])
        dialog.start_trial()
        self.wait_for_trial(dialog)
        self.assertFalse(dialog.preview_available)
        self.assertIn("非左上角", dialog.output.toPlainText())
        self.assertIsNone(load_sample("review_write"))

    def test_task_editors_share_the_saved_sample_actual_f5_writes_only_preview(self):
        read = self.dialog("task_read")
        read.sample.set_values(GOOGLE_SAMPLE)
        read.save_sample.click()
        saved = load_sample("task_read")
        write = self.dialog("task_write")
        self.assertEqual(write.sample.values(), saved[0])
        write.start_trial()
        self.wait_for_trial(write)
        self.assertTrue(write.preview_available, write.output.toPlainText())
        self.assertNotEqual(write.preview.values(), saved[0])
        self.assertEqual(load_sample("task_write"), saved)
        read.source_combo.setCurrentIndex(1)
        self.assertEqual(read.sample.values(), saved[0])


if __name__ == "__main__":
    unittest.main()
