import os
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from qt_compat import QtCore, QtWidgets

from app_plugins.builtin.task_delivery_daily_quantity import DailyQuantityDialog
from model.DailyQuantityStats import preview_external_day


class DailyQuantityDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def test_drive_scan_error_stays_visible_even_when_cache_is_missing(self):
        dialog = DailyQuantityDialog()
        try:
            dialog.set_folder_busy(True)
            self.assertFalse(dialog.drive_account_button.isEnabled())
            dialog.set_folder_busy(False)
            dialog.show_drive_scan_failure('请先选择任务交付的网盘账号。')
            day = dialog.folder_day.date().toString('yyyy-MM-dd')
            dialog.show_result({'write_mode': 'cache', 'cache_date': day,
                                'cache_miss': True, 'preview_days': {}})
            self.assertFalse(dialog.drive_scan_notice.isHidden())
            self.assertIn('扫描未完成', dialog.drive_scan_notice.text())
            self.assertIn('网盘账号', dialog.drive_scan_notice.text())
            requests = []
            dialog.drive_account_requested.connect(lambda: requests.append(True))
            dialog.drive_account_button.click()
            self.assertEqual(requests, [True])
        finally:
            dialog.close()

    def test_revision_stays_visible_but_bulk_checkbox_and_overview_exclude_it(self):
        dialog = DailyQuantityDialog()
        day = "2026-11-14"
        base = {"batch_date": day, "batch_slot": "03", "included": True,
                "sheet": "统计", "category": "甲"}
        try:
            dialog.folder_day.setDate(QtCore.QDate.fromString(day, "yyyy-MM-dd"))
            dialog.show_category_options({"统计": ["甲"]})
            dialog.show_external_records([
                dict(base, id="a", drive_file_id="a", file_name="a.mp4", possible_revision=True),
                dict(base, id="b", drive_file_id="b", file_name="b.mp4", included=False),
            ], day=day)
            checkbox = dialog.external_table.item(0, 0)
            self.assertFalse(checkbox.flags() & QtCore.Qt.ItemFlag.ItemIsUserCheckable)
            self.assertIn("疑似旧任务修订版，不计数", dialog.external_table.item(0, 7).text())
            dialog._set_external_inclusion([0, 1], "check")
            self.assertEqual(checkbox.checkState(), QtCore.Qt.CheckState.Unchecked)
            self.assertFalse(dialog.external_edits()[0]["included"])
            self.assertTrue(dialog.external_edits()[1]["included"])
            self.assertEqual(dialog.metric_values["total"].text(), "1")
            self.assertIn("旧任务修订 1", dialog.summary_heading.text())
        finally:
            dialog.close()

    def test_review_status_refresh_keeps_unsaved_classification(self):
        dialog = DailyQuantityDialog()
        try:
            dialog.show_external_records([{
                "id": "review-1", "drive_file_id": "drive-1", "file_name": "a.mp4",
                "batch_date": "2026-09-26", "batch_slot": "02", "included": True,
                "review_path": True, "review_status": "pending",
            }])
            dialog.external_table.cellWidget(0, 4).setCurrentIndex(1)
            with patch("app_plugins.builtin.task_delivery_daily_quantity.read_review_history",
                       return_value={"items": {"google:drive-1": {"status": "passed"}}}):
                dialog.refresh_review_statuses()
            self.assertIn("已通过", dialog.external_table.item(0, 7).text())
            self.assertEqual(dialog.external_edits()[0]["batch_slot"], "01")
        finally:
            dialog.close()

    def test_pending_review_list_is_visible_and_can_request_check(self):
        dialog = DailyQuantityDialog()
        try:
            requests = []
            dialog.review_check_requested.connect(lambda: requests.append(True))
            dialog.show_pending_reviews([{
                "file_name": "a.mp4", "batch_date": "2026-09-26", "batch_slot": "02",
                "status": "needs_changes", "drive_link": "https://drive.google.com/file/d/a/view",
            }])
            self.assertEqual(dialog.review_queue.rowCount(), 1)
            self.assertIn("待审核未计数：1", dialog.review_queue_toggle.text())
            self.assertEqual(dialog.tabs.tabText(dialog.review_tab_index), "待审核 · 1")
            self.assertEqual(dialog.review_queue.item(0, 2).text(), "需修改")
            dialog.review_queue_toggle.click()
            self.assertEqual(dialog.tabs.currentIndex(), dialog.review_tab_index)
            dialog.review_check_button.click()
            self.assertEqual(requests, [True])
        finally:
            dialog.close()

    def test_manual_review_bulk_actions_and_passed_remains_reversible(self):
        dialog = DailyQuantityDialog()
        try:
            requests = []
            dialog.manual_review_requested.connect(lambda ids, state: requests.append((ids, state)))
            dialog.show_pending_reviews([
                {"drive_file_id": "a", "file_name": "a.mp4", "status": "pending"},
                {"drive_file_id": "b", "file_name": "b.mp4", "status": "passed",
                 "manual_review_status": "passed"},
            ])
            self.assertEqual(dialog.tabs.tabText(dialog.review_tab_index), "待审核 · 1")
            self.assertEqual(dialog.review_queue.item(1, 2).text(), "已通过（人工）")
            dialog.review_queue.selectAll()
            self.assertTrue(dialog.manual_review_button.isEnabled())
            menu = dialog._manual_review_menu(QtWidgets.QMenu(dialog), dialog._selected_review_ids())
            menu.actions()[0].trigger()
            menu.actions()[-1].trigger()
            self.assertEqual([(set(ids), status) for ids, status in requests],
                             [({"a", "b"}, "passed"), ({"a", "b"}, None)])
        finally:
            dialog.close()

    def test_cloud_refresh_does_not_override_visible_manual_review(self):
        dialog = DailyQuantityDialog()
        try:
            dialog.show_external_records([{
                "id": "review-1", "drive_file_id": "x", "file_name": "a.mp4",
                "batch_date": "2026-09-26", "batch_slot": "02", "review_path": True,
                "review_status": "needs_changes", "manual_review_status": "needs_changes",
            }])
            state = dialog.external_table.item(0, 7)
            with patch("app_plugins.builtin.task_delivery_daily_quantity.read_review_history",
                       return_value={"items": {"google:x": {"status": "passed"}}}):
                dialog.refresh_review_statuses()
                self.assertIn("人工审核：需修改", state.text())
                dialog.refresh_review_statuses(ids={"x"}, manual_status=None)
                self.assertIn("已通过", state.text())
                self.assertNotIn("人工", state.text())
        finally:
            dialog.close()

    def test_delivery_date_cannot_scroll_or_select_future_year(self):
        from unittest.mock import Mock
        dialog = DailyQuantityDialog()
        try:
            day = dialog.folder_day.date()
            event = Mock()
            dialog.folder_day.wheelEvent(event)
            event.ignore.assert_called_once()
            self.assertEqual(dialog.folder_day.date(), day)
            dialog.folder_day.setDate(QtCore.QDate.currentDate().addYears(1))
            self.assertLessEqual(dialog.folder_day.date(), QtCore.QDate.currentDate())
        finally:
            dialog.close()

    def test_zero_updates_with_warning_never_claims_sheet_is_current(self):
        dialog = DailyQuantityDialog()
        try:
            dialog.show_result({'counted': 81, 'warnings': ['类别匹配到 0 行'], 'updated': [], 'daily_counts': []})
            self.assertIn('不能据此判断', dialog.status.text())
            self.assertNotIn('现有表格已是最新', dialog.details.toPlainText())
            self.assertIn('部分数量可能未写入', dialog.details.toPlainText())
        finally:
            dialog.close()

    def test_sheet_link_is_visible_and_change_button_opens_settings(self):
        dialog = DailyQuantityDialog()
        try:
            requests = []
            dialog.edit_sheet_requested.connect(lambda: requests.append(True))
            dialog.set_sheet_url("https://docs.google.com/spreadsheets/d/test/edit")
            self.assertEqual(
                dialog.sheet_url.text(),
                "https://docs.google.com/spreadsheets/d/test/edit",
            )
            self.assertTrue(dialog.sheet_url.isReadOnly())
            dialog.edit_sheet_button.click()
            self.assertEqual(requests, [True])
            dialog.show_category_options({"旧分页": ["旧类别"]})
            dialog.set_sheet_url("https://docs.google.com/spreadsheets/d/another/edit")
            self.assertEqual(dialog._category_options, {"旧分页": ["旧类别"]})
            dialog.show_category_options({"口播": ["短口播"]})
            self.assertEqual(dialog.bulk_sheet.findData("口播"), 1)
        finally:
            dialog.close()

    def test_summary_shows_selected_day_and_overall_total(self):
        dialog = DailyQuantityDialog()
        try:
            self.assertEqual(dialog.tabs.tabText(0), "当日填写表")
            self.assertEqual(dialog.tabs.tabText(1), "可填数据概览")
            self.assertEqual(dialog.tabs.tabText(dialog.video_tab_index), "视频清单")
            dialog.folder_day.setDate(QtCore.QDate(2026, 9, 26))
            dialog.show_result({
                "counted": 7, "warnings": [], "category_options": {},
                "updated": [{"range": "'口播视频组'!DL29", "count": 0}],
                "daily_counts": [
                    {"date": "2026-09-26", "sheet": "口播视频组",
                     "category": "短口播", "01": 2, "02": 1, "03": 0, "total": 3},
                    {"date": "2026-09-26", "sheet": "效果视频组",
                     "category": "特效", "01": 0, "02": 0, "03": 1, "total": 1},
                    {"date": "2026-09-25", "sheet": "口播视频组",
                     "category": "短口播", "01": 0, "02": 0, "03": 3, "total": 3},
                ],
            })
            self.assertIn("合计 4 个", dialog.summary_heading.text())
            self.assertEqual(dialog.metric_values["total"].text(), "4")
            self.assertEqual(dialog.metric_values["01"].text(), "2")
            self.assertIn("全部日期总合计 7 个", dialog.summary_heading.text())
            self.assertEqual(dialog.summary_table.item(2, 5).text(), "4")
            self.assertIn("不是今日视频总数", dialog.details.toPlainText())
            dialog.folder_day.setDate(QtCore.QDate(2026, 9, 25))
            self.assertIn("合计 3 个", dialog.summary_heading.text())
            self.assertEqual(dialog.summary_table.item(1, 5).text(), "3")
        finally:
            dialog.close()

    def test_refresh_result_never_overwrites_fixed_catalog_or_unsaved_choices(self):
        dialog = DailyQuantityDialog()
        try:
            options = {"口播": ["短口播", "长口播"]}
            dialog.show_category_options(options)
            dialog.bulk_sheet.setCurrentIndex(dialog.bulk_sheet.findData("口播"))
            dialog.bulk_category.setCurrentIndex(dialog.bulk_category.findData("长口播"))
            for remote in ({}, {"未知分页": ["线上类别"]}):
                dialog.show_result({"category_options": remote, "warnings": [], "updated": [], "counted": 0})
                self.assertEqual(dialog._category_options, options)
                self.assertEqual(dialog.bulk_category.currentData(), "长口播")
            dialog.show_category_options({**options, "新增": ["静态"]})
            self.assertEqual(dialog.bulk_category.currentData(), "长口播")
            requests = []
            dialog.edit_categories_requested.connect(lambda: requests.append(True))
            dialog.edit_categories_button.click()
            self.assertEqual(requests, [True])
        finally:
            dialog.close()

    def test_row_dropdowns_follow_sheet_and_save_selected_values(self):
        dialog = DailyQuantityDialog()
        try:
            dialog.show_external_records([{
                "id": "video-1", "file_name": "video.mp4", "included": True,
                "batch_date": "2026-09-26", "batch_slot": "01",
            }])
            dialog.set_category_options({"短视频": ["口播", "剧情"], "图片": ["静态"]})
            sheet = dialog.external_table.cellWidget(0, 5)
            category = dialog.external_table.cellWidget(0, 6)
            self.assertIsInstance(sheet, QtWidgets.QComboBox)
            self.assertIsInstance(category, QtWidgets.QComboBox)
            self.assertFalse(sheet.isEditable())
            sheet.setCurrentIndex(sheet.findData("短视频"))
            self.assertGreaterEqual(category.findData("口播"), 0)
            self.assertEqual(category.findData("静态"), -1)
            category.setCurrentIndex(category.findData("口播"))
            self.assertEqual(dialog.external_edits()[0]["sheet"], "短视频")
            self.assertEqual(dialog.external_edits()[0]["category"], "口播")
            sheet.setCurrentIndex(sheet.findData("图片"))
            self.assertEqual(category.currentData(), "")
            self.assertGreaterEqual(category.findData("静态"), 0)
        finally:
            dialog.close()

    def test_saved_unknown_classification_is_not_silently_lost(self):
        dialog = DailyQuantityDialog()
        try:
            dialog.show_external_records([{
                "id": "video-2", "file_name": "video.mp4",
                "sheet": "旧分页", "category": "旧类别",
            }])
            dialog.set_category_options({"短视频": ["口播"]})
            self.assertEqual(dialog.external_edits()[0]["sheet"], "旧分页")
            self.assertEqual(dialog.external_edits()[0]["category"], "旧类别")
            self.assertIn("未找到", dialog.external_table.cellWidget(0, 5).currentText())
        finally:
            dialog.close()

    def test_unclassified_inventory_rows_are_yellow_until_category_is_valid(self):
        dialog = DailyQuantityDialog()
        role = QtCore.Qt.ItemDataRole.BackgroundRole
        try:
            dialog.show_category_options({"统计": ["口播"]})
            base = {"batch_date": "2026-11-14", "batch_slot": "03", "included": True}
            dialog.show_external_records([
                dict(base, id="a", file_name="a.mp4", sheet="统计"),
                dict(base, id="b", file_name="b.mp4", sheet="统计", category="已删除"),
                dict(base, id="c", file_name="c.mp4", sheet="统计", category="口播",
                     review_required=True, review_status="pending"),
                dict(base, id="d", file_name="d.mp4", quantity_ignored=True),
                dict(base, id="e", file_name="e.mp4", possible_revision=True),
                dict(base, id="f", file_name="f.mp4", missing_from_daily=True),
            ])
            table = dialog.external_table
            for row in (0, 1):
                self.assertEqual(table.item(row, 2).data(role).color().name(), "#ffd36a")
                self.assertTrue(table.item(row, 7).text().startswith("待分类"))
            for row in (2, 3, 4, 5):
                self.assertIsNone(table.item(row, 2).data(role))
            self.assertEqual(dialog.changed_external_edits(), [])
            combo = table.cellWidget(0, 6)
            with patch.object(dialog, "_refresh_inventory_preview") as refresh:
                combo.setCurrentIndex(combo.findData("口播"))
                refresh.assert_called_once()
            self.assertIsNone(table.item(0, 2).data(role))
            self.assertTrue(table.item(0, 7).text().startswith("已分类"))
            self.assertFalse(table.item(0, 7).font().bold())
            dialog.set_category_options({"统计": ["口播", "已删除"]})
            self.assertIsNone(table.item(1, 2).data(role))
            self.assertTrue(table.item(1, 7).text().startswith("已分类"))
            combo.setCurrentIndex(0)
            self.assertEqual(table.item(0, 2).data(role).color().name(), "#ffd36a")
        finally:
            dialog.close()

    def test_all_overview_is_separate_read_only_and_requests_only_the_visible_day(self):
        dialog = DailyQuantityDialog()
        try:
            day = "2026-09-25"
            sent = []
            dialog.all_overview_requested.connect(sent.append)
            dialog.folder_day.setDate(QtCore.QDate.fromString(day, "yyyy-MM-dd"))
            row = {"date": day, "sheet": "统计", "category": "甲", "01": 0, "02": 1, "03": 0, "total": 1}
            dialog.show_result({"daily_counts": [row], "counted": 1})
            self.assertEqual(sent, [])
            self.assertEqual(dialog.tabs.tabText(1), "可填数据概览")
            self.assertEqual(dialog.metric_values["total"].text(), "1")
            self.assertEqual(dialog.summary_table.item(0, 3).data(QtCore.Qt.ItemDataRole.UserRole)["count"], 1)

            dialog.tabs.setCurrentIndex(dialog.all_overview_tab_index)
            self.assertEqual(sent, [day])
            self.assertEqual(dialog.tabs.tabText(dialog.all_overview_tab_index), "所有数据概览")
            dialog.show_all_overview({"date": day, "daily_counts": [dict(row, **{"03": 2, "total": 3})]})
            self.assertEqual(dialog.all_overview_table.item(1, 5).text(), "3")
            self.assertIsNone(dialog.all_overview_table.item(0, 3).data(QtCore.Qt.ItemDataRole.UserRole))
            self.assertEqual(dialog.metric_values["total"].text(), "1")
            self.assertEqual(dialog.summary_table.item(0, 3).text(), "1")

            next_day = "2026-09-26"
            dialog.folder_day.setDate(QtCore.QDate.fromString(next_day, "yyyy-MM-dd"))
            self.assertEqual(sent, [day, next_day])
            dialog.show_all_overview({"date": day, "daily_counts": [row]})
            self.assertEqual(dialog.all_overview_table.rowCount(), 0)
        finally:
            dialog.close()

    def test_bulk_dropdown_applies_to_selected_rows(self):
        dialog = DailyQuantityDialog()
        try:
            dialog.set_category_options({"短视频": ["口播"]})
            dialog.show_external_records([
                {"id": "one", "file_name": "one.mp4"},
                {"id": "two", "file_name": "two.mp4"},
            ])
            dialog.bulk_sheet.setCurrentIndex(dialog.bulk_sheet.findData("短视频"))
            dialog.bulk_category.setCurrentIndex(dialog.bulk_category.findData("口播"))
            dialog.external_table.selectRow(0)
            dialog._apply_bulk_category()
            edits = dialog.external_edits()
            self.assertEqual((edits[0]["sheet"], edits[0]["category"]), ("短视频", "口播"))
            self.assertEqual((edits[1]["sheet"], edits[1]["category"]), ("", ""))
        finally:
            dialog.close()

    def test_unmodified_no_slot_video_does_not_block_day_switch(self):
        dialog = DailyQuantityDialog()
        try:
            dialog.show_external_records([{
                "id": "outside-slot", "file_name": "outside.mp4",
                "batch_date": "2026-09-26", "batch_slot": "00",
                "daily_scan_date": "2026-09-26", "included": False,
            }])
            slot = dialog.external_table.cellWidget(0, 4)
            self.assertEqual(slot.currentData(), "03")
            self.assertNotIn("时段待确认", dialog.external_table.item(0, 7).text())
            self.assertTrue(slot.isEnabled())
            self.assertEqual(dialog.changed_external_edits(), [])
            dialog.external_table.cellWidget(0, 5).setCurrentIndex(0)
            self.assertEqual(dialog.changed_external_edits(), [])
            slot.setCurrentIndex(slot.findData("02"))
            self.assertEqual(dialog.changed_external_edits()[0]["batch_slot"], "02")
            self.assertTrue(dialog.external_edits()[0]["included"])
        finally:
            dialog.close()

    def test_context_menu_copies_file_names_and_links(self):
        dialog = DailyQuantityDialog()
        try:
            dialog.show_external_records([
                {"id": "one", "file_name": "one.mp4", "relative_path": "01/one.mp4",
                 "drive_link": "https://drive.google.com/file/d/one/view"},
                {"id": "two", "file_name": "two.mp4", "relative_path": "01/two.mp4",
                 "drive_link": "https://drive.google.com/file/d/two/view"},
            ])
            menu = dialog._external_context_menu([0, 1])
            self.assertIn("复制文件名", [action.text() for action in menu.actions()])
            self.assertIn("复制网盘链接", [action.text() for action in menu.actions()])
            menu.actions()[0].trigger()
            self.assertEqual(
                self.app.clipboard().text(), "one.mp4\ntwo.mp4"
            )
            menu.actions()[1].trigger()
            self.assertEqual(
                self.app.clipboard().text(),
                "https://drive.google.com/file/d/one/view\n"
                "https://drive.google.com/file/d/two/view",
            )
        finally:
            dialog.close()

    def test_bulk_count_actions_default_missing_period_to_last(self):
        dialog = DailyQuantityDialog()
        try:
            dialog.show_external_records([
                {"id": "one", "file_name": "one.mp4", "batch_slot": "01",
                 "batch_date": "2026-09-26", "included": False},
                {"id": "two", "file_name": "two.mp4", "batch_slot": "",
                 "batch_date": "2026-09-26", "included": False},
            ])
            dialog._set_external_inclusion([0, 1], "check")
            self.assertTrue(dialog.external_edits()[0]["included"])
            self.assertTrue(dialog.external_edits()[1]["included"])
            self.assertEqual(dialog.external_edits()[1]["batch_slot"], "03")
            self.assertNotIn("未勾选", dialog.folder_status.text())
            menu = dialog._external_context_menu([0])
            count_menu = next(action.menu() for action in menu.actions()
                              if action.text().startswith("计入每日数量"))
            count_menu.actions()[2].trigger()
            self.assertFalse(dialog.external_edits()[0]["included"])
        finally:
            dialog.close()

    def test_view_saved_day_previews_counts_and_slot_change_updates_total(self):
        dialog = DailyQuantityDialog()
        try:
            dialog.folder_day.setDate(QtCore.QDate(2026, 9, 25))
            dialog.show_external_records([
                {"id": "a", "drive_file_id": "a", "file_name": "a.mp4",
                 "batch_date": "2026-09-25", "batch_slot": "01", "included": True,
                 "sheet": "口播", "category": "短"},
                {"id": "b", "drive_file_id": "b", "file_name": "b.mp4",
                 "batch_date": "2026-09-25", "batch_slot": "02", "included": True,
                 "sheet": "口播", "category": "短"},
                {"id": "c", "drive_file_id": "c", "file_name": "c.mp4",
                 "batch_date": "2026-09-25", "batch_slot": "", "included": False,
                 "sheet": "口播", "category": "短"},
            ], day="2026-09-25")
            self.assertIn("合计 2 个", dialog.summary_heading.text())
            self.assertIn("已存清单 3 条", dialog.summary_heading.text())
            self.assertIn("缺时段 0", dialog.summary_heading.text())
            slot = dialog.external_table.cellWidget(2, 4)
            slot.setCurrentIndex(slot.findData("01"))
            slot.setCurrentIndex(slot.findData("03"))
            self.assertIn("合计 3 个", dialog.summary_heading.text())
            self.assertEqual(dialog.summary_table.item(1, 5).text(), "3")
        finally:
            dialog.close()

    def test_bulk_slot_menu_assigns_missing_period_but_keeps_folder_period(self):
        dialog = DailyQuantityDialog()
        try:
            dialog.show_external_records([
                {"id": "a", "file_name": "a.mp4", "batch_date": "2026-09-26",
                 "batch_slot": "", "daily_scan_date": "2026-09-26", "included": False},
                {"id": "b", "file_name": "b.mp4", "batch_date": "2026-09-26",
                 "batch_slot": "02", "detected_batch_slot": "02",
                 "daily_scan_date": "2026-09-26", "included": True},
            ])
            menu = dialog._external_context_menu([0, 1])
            slot_menu = next(action.menu() for action in menu.actions()
                             if action.text().startswith("设置交付时段"))
            slot_menu.actions()[0].trigger()
            edits = dialog.external_edits()
            self.assertEqual(edits[0]["batch_slot"], "01")
            self.assertTrue(edits[0]["included"])
            self.assertEqual(edits[1]["batch_slot"], "02")
            self.assertIn("由网盘目录确定", dialog.folder_status.text())
        finally:
            dialog.close()

    def test_bulk_edits_recompute_overview_once_and_keep_all_changes(self):
        dialog = DailyQuantityDialog()
        day = "2026-09-25"
        try:
            dialog.folder_day.setDate(QtCore.QDate.fromString(day, "yyyy-MM-dd"))
            dialog.set_category_options({"口播": ["短", "长"]})
            dialog.show_external_records([
                {"id": str(i), "drive_file_id": str(i), "file_name": f"{i:03}.mp4",
                 "batch_date": day, "batch_slot": "01", "included": True,
                 "sheet": "口播", "category": "短"} for i in range(180)
            ], day=day)
            with patch("app_plugins.builtin.task_delivery_daily_quantity.preview_external_day",
                       wraps=preview_external_day) as preview:
                dialog._set_external_inclusion(range(180), "uncheck")
                self.assertEqual(preview.call_count, 1)
                self.assertEqual(dialog._inventory_preview["counted"], 0)
                preview.reset_mock()
                dialog._set_external_slot(range(180), "02")
                self.assertEqual(preview.call_count, 1)
                self.assertTrue(all(item["batch_slot"] == "02" for item in dialog.external_edits()))
                self.assertEqual(len(dialog.changed_external_edits()), 180)
                dialog.external_table.selectAll()
                dialog.bulk_sheet.setCurrentIndex(dialog.bulk_sheet.findData("口播"))
                dialog.bulk_category.setCurrentIndex(dialog.bulk_category.findData("长"))
                preview.reset_mock()
                dialog._apply_bulk_category()
                self.assertEqual(preview.call_count, 1)
                self.assertTrue(all(item["category"] == "长" for item in dialog.external_edits()))
        finally:
            dialog.close()

    def test_switching_between_valid_categories_updates_summary_without_status_text_change(self):
        dialog = DailyQuantityDialog()
        day = "2026-09-25"
        try:
            dialog.folder_day.setDate(QtCore.QDate.fromString(day, "yyyy-MM-dd"))
            dialog.set_category_options({"口播": ["短", "长"]})
            dialog.show_external_records([{"id": "a", "drive_file_id": "a", "file_name": "a.mp4",
                "batch_date": day, "batch_slot": "01", "included": True, "sheet": "口播", "category": "短"}], day=day)
            self.assertEqual(dialog.summary_table.item(0, 1).text(), "短")
            item = dialog.external_table.item(0, 7)
            before = item.text()
            combo = dialog.external_table.cellWidget(0, 6)
            combo.setCurrentIndex(combo.findData("长"))
            self.assertEqual(item.text(), before)
            self.assertEqual(dialog.summary_table.item(0, 1).text(), "长")
        finally:
            dialog.close()


if __name__ == "__main__":
    unittest.main()
