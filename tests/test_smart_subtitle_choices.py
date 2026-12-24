import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from qt_compat import QtCore, QtTest, QtWidgets
from app_plugins.builtin.smart_video_editor import engine
from app_plugins.builtin.smart_video_editor.timeline_model import (
    build_subtitle_tracks, build_task_review_timeline,
)
from app_plugins.builtin.smart_video_editor.timeline_review import SmartVideoTimelineReview


def fixture():
    original = "Úvod\nV dňoch 5., 6. a 7. decembra nech každého,\nZáver!"
    heard = "V dňoch 24 25 a 26 novembra nech každého"
    lines, words = engine.build_script_word_records(original)
    timings = [dict(raw=word["raw"], script_word_index=index, line_index=word["line_index"],
                    start=.4+index*.4+word["line_index"]*1.2,
                    end=.65+index*.4+word["line_index"]*1.2)
               for index, word in enumerate(words)]
    raw_words = []
    for index, value in enumerate(("Úvod " + heard + " Záver!").split()):
        raw_words.append(dict(text=value, start=timings[index]["start"], end=timings[index]["end"]))
    clip = dict(source="one.mp4", file_name="one.mp4", included=True, status="green",
                export_order=1, original_duration=7., trim_start=0., trim_end=7.,
                kept_ranges=[[0., 7.]], script_word_start=0, script_word_end=len(words)-1,
                expected_text=original, words=raw_words, word_timeline=timings)
    task = dict(task_id="date", label="日期改词", script=original, script_lines=lines,
                script_words=words, clips=[clip], missing_blocks=[])
    settings = engine.normalize_smart_video_editor_settings(
        dict(srt_block_gap_ms=0, srt_max_words_per_block=15, srt_max_chars_per_block=90))
    return task, settings


def set_choice(task):
    clip = task["clips"][0]
    indices = [word["word_index"] for word in task["script_words"] if word["line_index"] == 1]
    first, last = min(indices), max(indices)
    clip["subtitle_choices"] = [dict(first=first, last=last, start=clip["word_timeline"][first]["start"],
                                    end=clip["word_timeline"][last]["end"],
                                    text="V dňoch 24 25 a 26 novembra nech každého")]


class SubtitleChoicesTests(unittest.TestCase):
    def test_adoption_reaches_both_export_paths_and_keeps_neighbouring_script(self):
        task, settings = fixture()
        before = copy.deepcopy(task)
        set_choice(task)
        updated = engine.subtitle_text_for_export(task)
        self.assertEqual(updated, "Úvod\nV dňoch 24 25 a 26 novembra nech každého,\nZáver!")
        with patch.object(engine, "smart_video_task_review_decision", return_value="approved"):
            self.assertEqual(engine.subtitle_text_for_export(task), updated)
        cues = engine.build_srt_cues(task, settings, retained_only=True)
        self.assertEqual(len(cues), 3)
        self.assertIn("novembra", cues[1]["text"])
        self.assertNotIn("decembra", " ".join(cue["text"] for cue in cues))
        self.assertEqual(cues[1]["end"], cues[2]["start"])
        for key in ("script", "script_words"):
            self.assertEqual(task[key], before[key])
        for key in ("words", "word_timeline"):
            self.assertEqual(task["clips"][0][key], before["clips"][0][key])

    def test_preview_choice_is_persistent_and_raw_recognition_stays_unchanged(self):
        task, settings = fixture()
        segments, _ = build_task_review_timeline(task)
        original_raw, _ = build_subtitle_tracks(task, segments, settings=settings)
        set_choice(task)
        with tempfile.TemporaryDirectory() as root:
            report = Path(root) / "report.json"
            engine.save_analysis_reports({"tasks": [dict(task, report_path=str(report))], "settings": settings})
            task = json.loads(report.read_text(encoding="utf8"))["task"]
        raw, aligned = build_subtitle_tracks(task, segments, settings=settings)
        self.assertEqual(raw, original_raw)
        self.assertEqual([block["text"] for block in aligned if block.get("subtitle_choice")],
                         ["V dňoch 24 25 a 26 novembra nech každého"])
        self.assertFalse(any("decembra" in block["text"] for block in aligned))
        self.assertEqual(aligned[1]["timeline_end"], aligned[2]["timeline_start"])

    def test_trimmed_choice_is_excluded_from_subtitles(self):
        task, settings = fixture()
        set_choice(task)
        task["clips"][0]["kept_ranges"] = [[0, .7]]
        self.assertFalse(any("novembra" in cue["text"] for cue in
                             engine.build_srt_cues(task, settings, retained_only=True)))
        self.assertNotIn("novembra", engine.subtitle_text_for_export(task))

    def test_joined_passes_chosen_text_to_final_alignment(self):
        task, settings = fixture()
        set_choice(task)
        def write_subtitle(_video, _text, path, **_kwargs):
            Path(path).write_text("subtitle", encoding="utf8")
        with tempfile.TemporaryDirectory() as root, patch(
                "model.SubtitleHelper.generate_srt_whisper_only", side_effect=write_subtitle) as aligned:
            engine._generate_final_aligned_srt(Path(root)/"clip.mp4", Path(root)/"clip.srt",
                                               task, settings, lambda _message: None)
            self.assertIn("24 25 a 26 novembra", aligned.call_args.args[1])
            self.assertNotIn("decembra", aligned.call_args.args[1])

    def test_review_option_applies_and_undoes_the_chosen_subtitle_block(self):
        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        task, settings = fixture()
        with patch("app_plugins.builtin.smart_video_editor.timeline_review.FfplayReviewSurface.prepare"), \
             patch("app_plugins.builtin.smart_video_editor.timeline_review.WaveformLoader.load_task"):
            review = SmartVideoTimelineReview(dict(tasks=[task], settings=settings))
            try:
                block = next(block for block in review.aligned_subtitles if "decembra" in block["text"])
                review._subtitle_activated(block)
                self.assertEqual(review.inspector_tabs.currentIndex(), review.subtitle_review_tab)
                self.assertTrue(review.subtitle_choice_button.isEnabled())
                self.assertEqual(review.subtitle_review.model_text.text(), block["comparison_text"])
                review.subtitle_choice_button.click()
                replacement = next(block for block in review.aligned_subtitles if block.get("subtitle_choice"))
                self.assertEqual(replacement["text"], block["comparison_text"])
                review._subtitle_activated(replacement)
                self.assertIn("任务原文", review.task_subtitle_button.text())
                review.task_subtitle_button.click()
                self.assertNotIn("subtitle_choices", task["clips"][0])
                self.assertEqual(engine.subtitle_text_for_export(task), task["script"])
                heard = next(block for block in review.recognized_subtitles if "novembra" in block["text"])
                review._subtitle_activated(heard)
                self.assertEqual(review.task_subtitle_button.text(), "用任务原文")
                self.assertEqual(review.task_subtitle_button.toolTip(), "V dňoch 5., 6. a 7. decembra nech každého,")
                review.task_subtitle_button.click()
                self.assertIn("已确认使用任务原文", review.subtitle_review.result.text())
                self.assertEqual(engine.subtitle_text_for_export(task), task["script"])
                self.assertEqual(review.subtitle_choice_button.text(), "用模型识别")
                review.subtitle_choice_button.click()
                self.assertIn("novembra", engine.subtitle_text_for_export(task))
                review.task_subtitle_button.click()
                self.assertEqual(engine.subtitle_text_for_export(task), task["script"])
            finally:
                review.close_player()
                review.close()
                review.deleteLater()
                QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
                app.processEvents()

    def test_keyboard_navigation_confirmation_filter_and_bounded_listen(self):
        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        task, settings = fixture()
        with patch("app_plugins.builtin.smart_video_editor.timeline_review.FfplayReviewSurface.prepare"), \
             patch("app_plugins.builtin.smart_video_editor.timeline_review.FfplayReviewSurface.play") as play, \
             patch("app_plugins.builtin.smart_video_editor.timeline_review.FfplayReviewSurface.pause") as pause, \
             patch("app_plugins.builtin.smart_video_editor.timeline_review.WaveformLoader.load_task"):
            review = SmartVideoTimelineReview(dict(tasks=[task], settings=settings))
            try:
                review.resize(1230, 800)
                review.show()
                review.activateWindow()
                review.timeline.setFocus()
                app.processEvents()
                self.assertIn("1 处待核对", review.subtitle_review.count.text())
                QtTest.QTest.keyClick(review.timeline, QtCore.Qt.Key.Key_F9)
                self.assertEqual(review.inspector_tabs.currentIndex(), review.subtitle_review_tab)
                self.assertIn("novembra", review.subtitle_review.model_text.text())
                self.assertIn("decembra", review.subtitle_review.task_text.text())
                screenshot = os.environ.get("LZX_SUBTITLE_REVIEW_SCREENSHOT")
                if screenshot:
                    app.processEvents()
                    self.assertTrue(review.grab().save(screenshot))
                review._seek_output(0)
                self.assertIsNone(review._subtitle_block)
                review.jump_subtitle_difference(1)
                review.subtitle_review.task_button.click()
                self.assertIn("0 处待核对", review.subtitle_review.count.text())
                self.assertFalse(review.subtitle_review.following.isEnabled())
                review.subtitle_review.pending.setChecked(False)
                self.assertTrue(review.subtitle_review.following.isEnabled())
                clip = task["clips"][0]
                clip["pause_removals"] = [[3, 3.2]]
                clip["kept_ranges"] = [[0, 3], [3.2, 7]]
                review.refresh()
                app.processEvents()
                review.jump_subtitle_difference(1)
                QtTest.QTest.keyClick(review.timeline, QtCore.Qt.Key.Key_F10)
                play.assert_called_once()
                cutoff = review._subtitle_listen_end
                self.assertIsNotNone(cutoff)
                self.assertLess(cutoff, review.duration)
                review._play_next_range()
                self.assertEqual(review.current_segment["source_start"], 3.2)
                self.assertEqual(play.call_count, 2)
                pause.reset_mock()
                review._player_position_changed(cutoff - review.current_segment["timeline_start"] + .01)
                pause.assert_called_once()
                self.assertIsNone(review._subtitle_listen_end)
                self.assertIn("decembra", review.subtitle_review.task_text.text())
            finally:
                review.close_player()
                review.close()
                review.deleteLater()
                QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
                app.processEvents()
