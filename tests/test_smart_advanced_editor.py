"""Real media and offline UI regression for speech editing and ripple tracks."""
import copy
import json
import math
import os
from pathlib import Path
import shutil
import struct
import subprocess
import time
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image
from qt_compat import QtCore, QtGui, QtTest, QtWidgets, delete_qobject
from app_plugins.builtin.smart_video_editor import engine
from app_plugins.builtin.smart_video_editor.advanced_media import load_track_media, render_preview
from app_plugins.builtin.smart_video_editor.background import render_inputs
from app_plugins.builtin.smart_video_editor.advanced_timeline import (
    EditSession, Item, PROJECT_KEY, active_tracks, new_id, require_layer_export, spoken_words,
)


def sample(root):
    text = "Hello wrong world"
    lines, script = engine.build_script_word_records(text)
    offsets = ((.20, .60), (1., 1.5), (2.05, 2.5))
    clip = dict(
        source=str(root / "voice.mp4"), file_name="voice.mp4", original_duration=4.,
        trim_start=0., trim_end=4., kept_ranges=[[0., 4.]], export_order=1, source_index=0,
        expected_text=text, recognized_text=text, included=True, status="green",
        script_word_start=0, script_word_end=2,
        words=[dict(text=word["raw"], start=left, end=right) for word, (left, right) in zip(script, offsets)],
        word_timeline=[dict(raw=word["raw"], start=left, end=right, line_index=0, script_word_index=index)
                       for index, (word, (left, right)) in enumerate(zip(script, offsets))],
        issues=[dict(severity="orange", kind="错读", start=1., end=1.5)],
    )
    return dict(task_id="001", label="合成素材", task_dir=str(root), script=text,
                script_words=script, script_lines=lines, clips=[clip], missing_blocks=[],
                output_dir=str(root / "out"), report_path=str(root / "out" / "review.json"))


def read_words(session):
    return spoken_words(session.snapshot(), session.spans)


class EditModelTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.original = sample(self.root)
        self.session = EditSession(self.original)

    def test_speech_cut_moves_and_splits_layers_and_undo_keeps_raw_words(self):
        before = copy.deepcopy(self.original)
        tone = Item(new_id(), 400, 2200, str(self.root / "music.wav"), source_length=4000)
        self.session.add_track("audio", (tone,))
        pic = Item(new_id(), 2000, 500, str(self.root / "image.png"))
        self.session.add_track("image", (pic,))
        selection = [read_words(self.session)[1]]
        self.assertEqual(selection[0].issue, "错读")
        self.session.cut_words(selection)
        snapshot = self.session.snapshot()
        self.assertEqual(snapshot["clips"][0]["kept_ranges"], [[0, 1], [1.5, 4]])
        self.assertEqual(snapshot["clips"][0]["words"], before["clips"][0]["words"])
        music, pictures = active_tracks(snapshot)
        self.assertEqual([(i.at, i.length, i.source_in) for i in music.items], [(400, 600, 0), (1000, 1100, 1100)])
        self.assertEqual(pictures.items[0].at, 1500)
        self.assertEqual([word.text for word in read_words(self.session)], ["Hello", "world"])
        self.assertNotIn("wrong", engine.subtitle_text_for_export(snapshot))
        self.assertEqual(self.original, before)
        self.session.undo()
        self.assertEqual(self.session.duration, 4000)
        self.assertEqual(self.session.tracks[0].items, (tone,))
        self.session.redo()
        self.assertEqual(self.session.duration, 3500)

    def test_no_invented_word_timing_and_overlap_leaves_draft_unchanged(self):
        self.original["missing_blocks"] = [{"text": "full sentence that was not spoken"}]
        self.original["clips"][0]["words"][2]["start"] = 1.43
        session = EditSession(self.original)
        session_words = read_words(session)
        self.assertEqual(len(session_words), 3)
        with self.assertRaisesRegex(ValueError, "重叠"):
            session.cut_words([session_words[1]])
        self.assertEqual(session.duration, 4000)
        self.assertFalse(session.undo_stack)

    def test_layer_move_split_reopen_and_no_silent_resolve_drop(self):
        first = self.session.add_track("text", (Item(new_id(), 500, 1200, text="片头"),))
        second = self.session.add_track("text")
        item = self.session.track(first).items[0]
        self.session.edit_item(item.uid, target=second, at=700)
        self.session.split_item(item.uid, 1100)
        engine.save_analysis_reports({"tasks": [self.session.snapshot()], "settings": {}})
        saved = json.loads(Path(self.original["report_path"]).read_text(encoding="utf-8"))["task"]
        reopened = EditSession(saved)
        self.assertEqual([(part.at, part.length) for part in reopened.track(second).items], [(700, 400), (1100, 800)])
        require_layer_export([saved], "joined")
        with self.assertRaisesRegex(ValueError, "不会静默丢弃"):
            require_layer_export([saved], "resolve")
        saved["clips"][0]["kept_ranges"] = [[.2, 4.]]
        with self.assertRaisesRegex(ValueError, "重新|主轨"):
            active_tracks(saved)
        rebased = EditSession(saved)
        self.assertTrue(rebased.rebased)
        self.assertEqual(rebased.track(second).items[0].at, 500)
        self.assertEqual(active_tracks(rebased.snapshot())[0].items[0].at, 500)

    def test_saved_edits_stay_with_same_recognition_when_task_refreshes(self):
        from app_plugins.builtin.smart_video_editor.advanced_timeline import preserve_advanced_edit
        self.session.add_track("subtitle", (Item(new_id(), 1700, 900, text="附加字幕"),))
        self.session.cut_words([read_words(self.session)[1]])
        previous = self.session.snapshot()
        updated = preserve_advanced_edit(previous, copy.deepcopy(self.original))
        self.assertIn(PROJECT_KEY, updated)
        self.assertEqual(updated["clips"][0]["kept_ranges"], [[0, 1], [1.5, 4]])
        changed = copy.deepcopy(self.original)
        changed["clips"][0]["words"][1]["start"] += .1
        fresh = preserve_advanced_edit(previous, changed)
        self.assertEqual(fresh["clips"][0]["kept_ranges"], [[0., 4.]])
        self.assertTrue(EditSession(fresh).rebased)

    def test_manual_edit_uses_the_same_ripple_and_undo(self):
        item = Item(new_id(), 1700, 1000, text="overlay")
        self.session.add_track("text", (item,))
        self.session.cut_interval(1000, 1500)
        self.assertEqual(self.session.duration, 3500)
        self.assertEqual(self.session.tracks[0].items[0].at, 1200)
        self.session.undo()
        self.assertEqual(self.session.tracks[0].items[0], item)

    def test_srt_import_keeps_explicit_times_and_not_a_recognition_track(self):
        path = self.root / "本地字幕.srt"
        path.write_text("1\n00:00:00,280 --> 00:00:02,500\n原字幕\n", encoding="utf-8")
        result = load_track_media({"kind": "subtitle", "paths": [str(path)], "start": 200, "duration": 1400},
                                  SimpleNamespace(check_canceled=lambda: None))
        item = Item(**result["items"][0])
        self.assertEqual((item.at, item.end, item.text), (480, 1400, "原字幕"))
        self.assertEqual(item.placement, "bottom")

    def test_dedicated_overlay_does_not_get_scanned_as_a_new_spoken_take(self):
        primary = self.root / "voice.mp4"
        extra = self.root / "broll.mp4"
        primary.touch(); extra.touch()
        self.session.add_track("video", (Item(new_id(), 200, 1000, str(extra), source_length=1000),))
        saved = self.session.snapshot()
        settings = engine.normalize_smart_video_editor_settings()
        report = self.root / settings["output_folder_name"] / engine.SMART_VIDEO_EDITOR_REPORT_NAME
        engine.save_analysis_reports({"tasks": [dict(saved, report_path=str(report))], "settings": settings})
        self.assertEqual(engine.discover_task_videos(self.root, settings), [primary])

    def test_refresh_excludes_an_overlay_before_the_draft_is_saved(self):
        from app_plugins.builtin.smart_video_editor.review_reanalysis import refresh_job

        voice = self.root / "voice.mp4"
        overlay = self.root / "unsaved-overlay.mp4"
        voice.touch()
        overlay.touch()
        self.session.add_track("video", (Item(new_id(), 0, 1000, str(overlay), source_length=1000),))
        settings = engine.normalize_smart_video_editor_settings()
        self.assertEqual(refresh_job(self.session.snapshot(), settings)["sources"], [str(voice)])


class RealCompositionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ffmpeg = shutil.which("ffmpeg")
        if not cls.ffmpeg:
            raise unittest.SkipTest("没有本机 FFmpeg")

    def ff(self, *args):
        task = subprocess.run([self.ffmpeg, "-hide_banner", "-loglevel", "error", "-y", *map(str, args)],
                              capture_output=True, timeout=40)
        self.assertEqual(task.returncode, 0, task.stderr.decode("utf-8", "replace"))
        return task.stdout

    def test_real_video_mix_and_subtitles_share_ripple_timing(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            self.ff("-f", "lavfi", "-i", "color=blue:s=160x120:r=25:d=4",
                    "-f", "lavfi", "-i", "sine=f=220:r=48000:d=4", "-c:v", "libx264", "-c:a", "aac",
                    "-pix_fmt", "yuv420p", "-shortest", root / "voice.mp4")
            self.ff("-f", "lavfi", "-i", "sine=f=880:r=48000:d=2", root / "upper.wav")
            self.ff("-f", "lavfi", "-i", "color=lime:s=64x40:r=25:d=1", "-c:v", "libx264", root / "overlay.mp4")
            Image.new("RGB", (64, 40), "#ff0000").save(root / "tile.png")
            session = EditSession(sample(root))
            session.add_track("image", (Item(new_id(), 2000, 650, str(root / "tile.png"), placement="corner"),))
            session.add_track("audio", (Item(new_id(), 2000, 650, str(root / "upper.wav"), source_length=2000, gain=100),))
            session.add_track("text", (Item(new_id(), 1900, 1200, text="你好", placement="bottom"),))
            session.add_track("video", (Item(new_id(), 240, 550, str(root / "overlay.mp4"),
                                             source_length=1000, placement="corner"),))
            session.cut_words([read_words(session)[1]])
            settings = engine.normalize_smart_video_editor_settings({"export_mode": "joined"})
            muted = lambda _: None
            with patch.object(engine, "_generate_final_aligned_srt", side_effect=AssertionError("不应重跑模型")):
                result = engine._export_task(session.snapshot(), settings, self.ffmpeg, muted, lambda: False)
            def pixels(seconds, source=None):
                data = self.ff("-ss", seconds, "-i", source or result["video"], "-frames:v", 1,
                               "-pix_fmt", "rgb24", "-f", "rawvideo", "-")
                i = (16 * 160 + 128) * 3
                return tuple(data[i:i+3])
            red_before, _, blue_before = pixels(1.34)
            red_during, _, blue_during = pixels(1.75)
            video_red, video_green, video_blue = pixels(.48)
            self.assertGreater(video_green, max(video_red, video_blue) + 100)
            self.assertGreater(blue_before, red_before + 100)
            self.assertGreater(red_during, blue_during + 100)
            # Look at a short decoded PCM window; 880 Hz is audible only inside the mix.
            def amplitude(seconds, hz):
                raw = self.ff("-ss", seconds, "-i", result["video"],
                              "-t", .10, "-ac", 1, "-ar", 8000, "-f", "s16le", "-")
                samples = struct.unpack("<" + "h" * (len(raw) // 2), raw)
                return abs(sum(v * math.sin(2 * math.pi * hz * i / 8000) for i, v in enumerate(samples)))
            self.assertGreater(amplitude(1.68, 880), amplitude(1.25, 880) * 5)
            subtitles = Path(result["srt"]).read_text(encoding="utf-8-sig")
            self.assertIn("world", subtitles)
            self.assertNotIn("wrong", subtitles)
            self.assertIn("00:00:01,550", subtitles)
            self.assertEqual(result["subtitle_alignment"], "review_timeline")
            self.assertTrue((root / "voice.mp4").exists())
            task = session.snapshot()
            context = SimpleNamespace(check_canceled=lambda: None, is_canceled=lambda: False,
                                      report=lambda *_: None)
            # Starting within 80 ms of a cut skips that sliver in the encoded preview.
            result_preview = render_preview(dict(task=task, token=new_id(), start=950, stop=2000,
                settings=settings, versions=render_inputs({"tasks": [task]}, settings)), context)
            preview_red, _, preview_blue = pixels(.75, result_preview["preview"])
            self.assertGreater(preview_red, preview_blue + 100)
            self.assertAlmostEqual(result_preview["duration"], 1.)
            self.assertEqual(result_preview["timeline_start_ms"], 1000)

    def test_native_preview_seeks_to_the_presented_frame_and_plays_across_a_cut(self):
        from app_plugins.builtin.smart_video_editor.advanced_editor_ui import AdvancedEditorDialog

        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        with TemporaryDirectory() as folder:
            root = Path(folder)
            self.ff("-f", "lavfi", "-i", "color=red:s=160x120:r=25:d=2",
                    "-f", "lavfi", "-i", "color=blue:s=160x120:r=25:d=2",
                    "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0",
                    "-c:v", "libx264", "-g", 100, "-pix_fmt", "yuv420p", root / "voice.mp4")
            task = sample(root)
            task["clips"][0]["kept_ranges"] = [[.2, .8], [2.2, 3.5]]
            view = AdvancedEditorDialog(task, {})
            errors = []
            view.player.errorOccurred.connect(errors.append)
            view.show()

            def wait_for_frame(is_expected):
                backend = view.player.backend
                deadline = time.monotonic() + 6
                while time.monotonic() < deadline and not errors:
                    app.processEvents()
                    frame = backend._last_frames[0]
                    if not backend._seek_pending[0] and frame is not None and is_expected(frame):
                        return frame
                    time.sleep(.005)
                self.fail(f"没有到达预期的预览帧，播放头 {view.playhead} ms，播放器错误 {errors}")

            try:
                view.transport.seekRequested.emit(900)
                frame = wait_for_frame(lambda frame: abs(frame.startTime() - 2500000) <= 50000)
                image = frame.toImage()
                color = image.pixelColor(image.width() // 2, image.height() // 2)
                self.assertGreater(color.blue(), color.red() + 100)
                self.assertAlmostEqual(view.transport.seek_bar.value(), view.canvas.playhead, delta=1)

                view.transport.seekRequested.emit(200)
                wait_for_frame(lambda frame: abs(frame.startTime() - 400000) <= 50000)
                view.canvas.setFocus()
                app.processEvents()
                QtTest.QTest.keyClick(view.canvas, QtCore.Qt.Key.Key_Space)
                wait_for_frame(lambda frame: frame.startTime() >= 2220000 and view.playhead >= 620)
                self.assertLess(view.playhead, 1000)
                self.assertEqual(view.transport.seek_bar.value(), view.canvas.playhead)
            finally:
                view.reject()
                delete_qobject(view)


class EditorUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def test_existing_review_opens_editor_applies_words_and_keeps_export_mode(self):
        from app_plugins.builtin.smart_video_editor.advanced_editor_ui import AdvancedEditorDialog
        from app_plugins.builtin.smart_video_editor.settings import normalize_smart_video_editor_settings
        from app_plugins.builtin.smart_video_editor.ui import SmartVideoReviewDialog
        base = "app_plugins.builtin.smart_video_editor.timeline_review"
        with TemporaryDirectory() as folder, patch(base + ".FfplayReviewSurface.prepare"), patch(
                base + ".WaveformLoader.load_task"), patch(
                base + ".SmartVideoTimelineReview._detect_task_preview_aspect", return_value=None, create=True):
            original = sample(Path(folder))
            mode = "resolve" if normalize_smart_video_editor_settings({"export_mode": "resolve"})["export_mode"] == "resolve" else "video_only"
            view = SmartVideoReviewDialog({"tasks": [original], "settings": {"export_mode": mode}, "summary": {}})
            def operate(window):
                window.show()
                self.app.processEvents()
                window.words.selectRow(1)
                self.assertTrue(window.cut_button.isEnabled())
                window.cut_button.click()
                self.assertEqual(window.session.duration, 3500)
                window.undo_button.click()
                self.assertEqual(window.session.duration, 4000)
                window.redo_button.click()
                window.apply_button.click()
                return window.result()
            try:
                with patch.object(AdvancedEditorDialog, "exec", operate):
                    view.track_editor_button.click()
                self.assertEqual(view.bundle["tasks"][0]["clips"][0]["kept_ranges"], [[0, 1], [1.5, 4]])
                self.assertEqual(original["clips"][0]["kept_ranges"], [[0, 4]])
                self.assertEqual(view.export_mode_combo.currentData(), mode)
            finally:
                view.timeline_review.close_player()
                delete_qobject(view)

    def test_selected_speech_is_auditioned_directly_without_a_render_job(self):
        from app_plugins.builtin.smart_video_editor.advanced_editor_ui import AdvancedEditorDialog

        with TemporaryDirectory() as folder:
            task = sample(Path(folder))
            view = AdvancedEditorDialog(task, {})
            try:
                with patch.object(view.player, "prepare") as prepare, patch.object(view.player, "play") as play:
                    view.words.selectRow(1)
                    self.assertTrue(view.listen_button.isEnabled())
                    self.assertFalse(view.preview_button.isEnabled())
                    view.listen_button.click()
                    prepare.assert_called_with(task["clips"][0]["source"], .65, 1.85)
                    play.assert_called_once()
                    view.player.positionChanged.emit(.50)
                    self.assertEqual(view.playhead, 1150)
                    self.assertEqual(view.canvas.playhead, 1150)
                    view.player.rangeFinished.emit()
                    self.assertEqual(view.playhead, 1850)
            finally:
                view.reject()
                delete_qobject(view)

    def test_drag_moves_only_selected_clip_between_compatible_tracks(self):
        from app_plugins.builtin.smart_video_editor.advanced_editor_ui import AdvancedEditorDialog
        with TemporaryDirectory() as folder:
            view = AdvancedEditorDialog(sample(Path(folder)), {})
            try:
                overlay = Item(new_id(), 300, 800, text="A")
                first = view.session.add_track("text", (overlay,))
                second = view.session.add_track("text")
                view.show()
                view._redraw()
                canvas = view.canvas
                left = QtCore.QPointF(canvas.pixel_at(400), canvas.RULER + canvas.ROW * 3 + 15)
                right = QtCore.QPointF(canvas.pixel_at(1600), canvas.RULER + canvas.ROW * 4 + 15)
                button = QtCore.Qt.MouseButton
                kind = QtCore.QEvent.Type
                mod = QtCore.Qt.KeyboardModifier.NoModifier
                for number, point, b, bs in ((kind.MouseButtonPress, left, button.LeftButton, button.LeftButton),
                                              (kind.MouseMove, right, button.NoButton, button.LeftButton),
                                              (kind.MouseButtonRelease, right, button.LeftButton, button.NoButton)):
                    QtWidgets.QApplication.sendEvent(canvas, QtGui.QMouseEvent(number, point, point, b, bs, mod))
                self.assertFalse(view.session.track(first).items)
                moved, = view.session.track(second).items
                self.assertEqual(moved.uid, overlay.uid)
                self.assertAlmostEqual(moved.at, 1500, delta=50)
                self.assertEqual(view.session.clips[0]["kept_ranges"], [[0, 4]])
            finally:
                view.reject()
                delete_qobject(view)

    def test_add_media_after_undoing_selected_track(self):
        from app_plugins.builtin.smart_video_editor.advanced_editor_ui import AdvancedEditorDialog

        with TemporaryDirectory() as folder:
            view = AdvancedEditorDialog(sample(Path(folder)), {})
            try:
                view._add_track("image")
                view._undo()
                with patch.object(QtWidgets.QFileDialog, "getOpenFileNames", return_value=([], "")) as choose:
                    view._add_item("image")
                choose.assert_called_once()
                self.assertFalse(view.session.tracks)
            finally:
                view.reject()
                delete_qobject(view)


if __name__ == "__main__":
    unittest.main()
