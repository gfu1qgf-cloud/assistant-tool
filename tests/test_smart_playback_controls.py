"""Shared transport integration: full review time, one seek, grey audition, audio."""
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from qt_compat import QtCore, QtGui, QtTest, QtWidgets
from PYUI.playback_controls import PlaybackControls
from app_plugins.builtin.smart_video_editor.timeline_review import SmartVideoTimelineReview


def bundle(first="first.mp4", second="second.mp4", *, breath=False, second_duration=4):
    def clip(source, duration, order):
        return dict(source=str(source), file_name=Path(source).name, included=True,
                    export_order=order, original_duration=duration, trim_start=0,
                    trim_end=duration, kept_ranges=[[0, duration]], issues=[],
                    status="green", expected_text="", recognized_text="")
    one, two = clip(first, 6, 1), clip(second, second_duration, 2)
    one.update(kept_ranges=[[0, 2], [3, 6]], pause_removals=[[2, 3]])
    return dict(workflow="breath_cut" if breath else "smart_video", settings={},
                tasks=[dict(task_id="transport", label="播放条接入验证", clips=[one, two])])


class SmartTransportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        for target, options in (
            ("app_plugins.builtin.smart_video_editor.timeline_review.FfplayReviewSurface.prepare", {}),
            ("app_plugins.builtin.smart_video_editor.timeline_review.WaveformLoader.load_task", {}),
            ("app_plugins.builtin.smart_video_editor.timeline_review._media_shape", {"return_value": (160, 284, 10)}),
        ):
            patcher = patch(target, **options)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.review = SmartVideoTimelineReview(bundle())
        self.review.resize(1366, 850)
        self.review.show()
        self.review.activateWindow()
        self.app.processEvents()
        self.controls = self.review.playback_controls
        self.player = self.review.player
        self.state = {"playing": False}
        def playing(value):
            self.state["playing"] = value
            self.review._player_state_changed(value)
        for name, options in (
            ("is_playing", {"side_effect": lambda: self.state["playing"]}),
            ("play", {"side_effect": lambda: playing(True)}),
            ("pause", {"side_effect": lambda *args, **kwargs: playing(False)}),
        ):
            patcher = patch.object(self.player, name, **options)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.player.prepare.reset_mock()

    def tearDown(self):
        self.review.close_player()
        self.review.close()
        self.review.deleteLater()
        QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
        self.app.processEvents()

    def point(self, seconds):
        slider = self.controls.seek_bar
        x = slider.INSET + round((slider.width()-2*slider.INSET)*seconds/self.review.duration)
        return QtCore.QPoint(x, slider.height()//2)

    def click(self, seconds):
        QtTest.QTest.mouseClick(self.controls.seek_bar, QtCore.Qt.MouseButton.LeftButton,
                               pos=self.point(seconds))

    def test_reuses_shared_component_with_full_review_duration_and_visible_actions(self):
        self.assertIsInstance(self.controls, PlaybackControls)
        self.assertIs(self.review.play_button, self.controls.play_button)
        self.assertIs(self.review.seek_slider, self.controls.seek_bar)
        self.assertEqual(self.controls.seek_bar.maximum(), 10_000)
        self.assertEqual(len(self.review.findChildren(PlaybackControls)), 1)
        self.assertTrue(self.review.previous_issue_button.isVisible())
        self.assertTrue(self.review.next_issue_button.isVisible())
        self.assertGreaterEqual(self.controls.width(), self.controls.sizeHint().width())
        for widget in (self.controls.position_label, self.controls.duration_label,
                       self.controls.back_button, self.controls.forward_button):
            self.assertGreaterEqual(widget.width(), widget.sizeHint().width())
        self.assertTrue(self.controls.rect().contains(
            self.controls.duration_label.mapTo(self.controls, self.controls.duration_label.rect().bottomRight())))
        self.assertTrue(self.review.rect().contains(self.controls.mapTo(self.review, self.controls.rect().bottomRight())))
        self.assertTrue(self.review.preview_column.rect().contains(
            self.controls.mapTo(self.review.preview_column, self.controls.rect().bottomRight())))
        screenshot = os.environ.get("LZX_SMART_TRANSPORT_SCREENSHOT")
        if screenshot:
            self.assertTrue(self.review.grab().save(screenshot))

    def test_click_maps_to_second_source_once_without_starting_paused_playback(self):
        self.click(7.5)
        self.assertEqual(self.player.prepare.call_count, 1)
        source, start, end, position = self.player.prepare.call_args.args
        self.assertEqual(source, "second.mp4")
        self.assertAlmostEqual(position, 1.5, delta=.03)
        self.assertEqual((start, end), (0, 4))
        self.player.play.assert_not_called()

    def test_playing_drag_commits_once_and_resumes_without_cursor_feedback_overwrite(self):
        self.state["playing"] = True
        slider = self.controls.seek_bar
        QtTest.QTest.mousePress(slider, QtCore.Qt.MouseButton.LeftButton, pos=self.point(4))
        QtTest.QTest.mouseMove(slider, self.point(8))
        draft = slider.sliderPosition()
        self.review._player_position_changed(1)
        self.assertEqual(slider.sliderPosition(), draft)
        self.player.prepare.assert_not_called()
        QtTest.QTest.mouseRelease(slider, QtCore.Qt.MouseButton.LeftButton, pos=self.point(8))
        self.assertEqual(self.player.prepare.call_count, 1)
        self.player.play.assert_called_once()
        self.assertTrue(self.state["playing"])
        self.assertAlmostEqual(self.review.output_position, 8, delta=.03)

    def test_escape_cancels_drag_without_seek_and_restores_playback(self):
        self.state["playing"] = True
        slider = self.controls.seek_bar
        QtTest.QTest.mousePress(slider, QtCore.Qt.MouseButton.LeftButton, pos=self.point(8))
        QtTest.QTest.keyClick(slider, QtCore.Qt.Key.Key_Escape)
        QtTest.QTest.mouseRelease(slider, QtCore.Qt.MouseButton.LeftButton, pos=self.point(8))
        self.player.prepare.assert_not_called()
        self.player.play.assert_called_once()
        self.assertEqual(slider.value(), 0)

    def test_grey_range_can_be_auditioned_and_jumps_cross_source_boundaries(self):
        self.click(2.5)
        self.assertTrue(self.review.current_segment["is_removed"])
        self.controls.play_button.click()
        self.assertEqual(self.player.prepare.call_args.args[:3], ("first.mp4", 2., 3.))
        self.controls.play_button.click()
        self.controls.forward_button.click()
        self.assertEqual(self.player.prepare.call_args.args[0], "second.mp4")
        self.assertAlmostEqual(self.review.output_position, 7.5, delta=.03)
        self.controls.back_button.click()
        self.assertTrue(self.review.current_segment["is_removed"])

    def test_audio_controls_reach_all_decoders_and_survive_task_reload(self):
        self.controls.volume_slider.setValue(35)
        self.controls.mute_button.click()
        self.review._load_task(0)
        for output in self.player.backend.audio_outputs:
            self.assertAlmostEqual(output.volume(), .35)
            self.assertTrue(output.isMuted())
        self.assertEqual(self.controls.volume_percent, 35)
        self.assertTrue(self.controls.muted)

    def test_one_space_action_and_volume_arrows_do_not_seek(self):
        self.controls.play_button.setFocus()
        self.app.processEvents()
        QtTest.QTest.keyClick(self.controls.play_button, QtCore.Qt.Key.Key_Space)
        self.player.play.assert_called_once()
        self.assertEqual(self.controls.play_button.accessibleName(), "暂停")
        self.controls.volume_slider.setFocus()
        self.app.processEvents()
        QtTest.QTest.keyClick(self.controls.volume_slider, QtCore.Qt.Key.Key_Left)
        self.assertEqual(self.controls.volume_percent, 95)
        self.assertEqual(self.player.prepare.call_count, 1)

    def test_presented_frame_feedback_updates_shared_clock_without_seek(self):
        self.click(7.5)
        self.player.prepare.reset_mock()
        self.review._player_position_changed(2)
        self.assertEqual(self.controls.seek_bar.value(), 8000)
        self.assertEqual(self.controls.position_label.text(), "00:08")
        self.player.prepare.assert_not_called()

    def test_empty_task_resets_transport_and_cancels_scrub_without_resuming(self):
        self.state["playing"] = True
        QtTest.QTest.mousePress(self.controls.seek_bar, QtCore.Qt.MouseButton.LeftButton,
                               pos=self.point(8))
        self.review._load_task(-1)
        self.assertFalse(self.controls.seek_bar.isEnabled())
        self.assertFalse(self.controls.play_button.isEnabled())
        self.assertFalse(self.controls.seek_bar.isSliderDown())
        self.assertEqual(self.controls.position_label.text(), "00:00")
        self.assertEqual(self.review.output_position, 0)
        self.player.play.assert_not_called()

    def test_play_after_end_restarts_whole_timeline(self):
        self.click(10)
        self.controls.play_button.click()
        self.assertEqual(self.player.prepare.call_args.args, ("first.mp4", 0., 2., 0.))

    def test_breath_review_also_uses_shared_transport(self):
        other = SmartVideoTimelineReview(bundle(breath=True))
        try:
            self.assertIsInstance(other.playback_controls, PlaybackControls)
            self.assertTrue(other.previous_issue_button.isHidden())
            self.assertEqual(other.playback_controls.seek_bar.maximum(), 10000)
        finally:
            other.close_player()
            other.deleteLater()


FFMPEG = os.environ.get("NODE_FFMPEG", "")


@unittest.skipUnless(FFMPEG and Path(FFMPEG).is_file(), "Synthetic video generator not configured")
class SmartTransportNativeTests(unittest.TestCase):
    def test_seek_and_fast_forward_present_correct_frames_across_grey_and_sources(self):
        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "colors.mp4"
            args = [FFMPEG, "-v", "error", "-y"]
            for color in ("red", "green", "blue"):
                args += ["-f", "lavfi", "-i", f"color=c={color}:s=160x284:r=10:d=2"]
            args += ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=6",
                     "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]",
                     "-map", "[v]", "-map", "3:a", "-c:v", "libx264", "-g", "200",
                     "-sc_threshold", "0", "-pix_fmt", "yuv420p", "-c:a", "aac", str(source)]
            subprocess.run(args, check=True, timeout=30,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            with patch("app_plugins.builtin.smart_video_editor.timeline_review.WaveformLoader.load_task"):
                review = SmartVideoTimelineReview(bundle(source, source, second_duration=6))
                try:
                    review.resize(1366, 850)
                    review.show()
                    app.processEvents()
                    backend = review.player.backend
                    def wait_frame(color):
                        target = review.current_segment["source_start"] + review.output_position - review.current_segment["timeline_start"]
                        deadline = time.monotonic() + 6
                        while time.monotonic() < deadline:
                            app.processEvents()
                            slot = backend._active
                            frame = backend._last_frames[slot]
                            if not backend._seek_pending[slot] and frame is not None:
                                if abs(frame.startTime()/1e6-target) < .15:
                                    image = frame.toImage()
                                    pixel = image.pixelColor(image.width()//2, image.height()//2)
                                    self.assertGreater(getattr(pixel, color)(), 90)
                                    self.assertFalse(review.player.is_playing())
                                    return
                            time.sleep(.005)
                        self.fail("Native frame never reached requested timeline position")
                    def seek(seconds, color):
                        slider = review.playback_controls.seek_bar
                        x = slider.INSET + round((slider.width()-2*slider.INSET)*seconds/12)
                        QtTest.QTest.mouseClick(slider, QtCore.Qt.MouseButton.LeftButton,
                                               pos=QtCore.QPoint(x, slider.height()//2))
                        wait_frame(color)
                    seek(4.5, "blue")
                    seek(2.5, "green")
                    self.assertTrue(review.current_segment["is_removed"])
                    seek(9.5, "green")
                    self.assertEqual(review.current_segment["clip_index"], 1)
                    previous_position = review.output_position
                    review.playback_controls.back_button.click()
                    self.assertAlmostEqual(review.output_position, previous_position-5, delta=.03)
                    wait_frame("blue")
                    previous_position = review.output_position
                    review.playback_controls.forward_button.click()
                    self.assertAlmostEqual(review.output_position, previous_position+5, delta=.03)
                    wait_frame("green")
                finally:
                    review.close_player()
                    review.close()
                    review.deleteLater()
                    QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
                    app.processEvents()
