"""Qt input and state tests for the standalone play bar."""
import os
import unittest

from qt_compat import QtCore, QtGui, QtTest, QtWidgets
from PYUI.playback_controls import PlaybackControls, timecode


class PlaybackControlsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.controls = PlaybackControls()
        self.controls.resize(460, 64)
        self.controls.show()
        self.controls.activateWindow()
        self.app.processEvents()
        self.addCleanup(self.controls.close)
        self.addCleanup(self.controls.deleteLater)
        self.seeks = []
        self.controls.seekRequested.connect(self.seeks.append)

    def point(self, fraction):
        slider = self.controls.seek_bar
        x = slider.INSET + round((slider.width()-2*slider.INSET)*fraction)
        return QtCore.QPoint(x, slider.height()//2)

    def test_click_on_track_directly_jumps_and_left_right_edges_clamp(self):
        self.controls.set_media(20_000)
        slider = self.controls.seek_bar
        for fraction, expected in ((.72, 14_400), (0, 0), (1, 20_000)):
            QtTest.QTest.mouseClick(slider, QtCore.Qt.MouseButton.LeftButton, pos=self.point(fraction))
            self.assertAlmostEqual(self.seeks[-1], expected, delta=65)
        self.assertEqual(len(self.seeks), 3)
        self.assertEqual(self.controls.position_label.text(), '00:20')

    def test_drag_updates_display_but_emits_only_one_seek_and_ignores_decoder_clock(self):
        self.controls.set_media(30_000, 4200)
        slider = self.controls.seek_bar
        QtTest.QTest.mousePress(slider, QtCore.Qt.MouseButton.LeftButton, pos=self.point(.14))
        QtTest.QTest.mouseMove(slider, self.point(.5))
        self.controls.set_position(4400)
        self.assertAlmostEqual(slider.value(), 15_000, delta=70)
        self.assertEqual(self.seeks, [])
        QtTest.QTest.mouseRelease(slider, QtCore.Qt.MouseButton.LeftButton, pos=self.point(.8))
        self.assertEqual(len(self.seeks), 1)
        self.assertAlmostEqual(self.seeks[0], 24_000, delta=70)

    def test_cancelled_scrub_restores_last_report_without_seek(self):
        self.controls.set_media(20_000, 3000)
        slider = self.controls.seek_bar
        QtTest.QTest.mousePress(slider, QtCore.Qt.MouseButton.LeftButton, pos=self.point(.7))
        self.controls.set_position(3400)
        QtTest.QTest.keyClick(slider, QtCore.Qt.Key.Key_Escape)
        QtTest.QTest.mouseRelease(slider, QtCore.Qt.MouseButton.LeftButton, pos=self.point(.7))
        self.assertFalse(slider.isSliderDown())
        self.assertEqual(slider.value(), 3400)
        self.assertEqual(self.seeks, [])

    def test_transport_buttons_keyboard_and_reset(self):
        playback = []
        self.controls.playRequested.connect(lambda: playback.append('play'))
        self.controls.pauseRequested.connect(lambda: playback.append('pause'))
        self.controls.play_button.click()
        self.assertFalse(playback)
        self.controls.set_media(19_000, 2000)
        self.controls.play_button.click()
        self.controls.set_playing(True)
        self.assertEqual(self.controls.play_button.accessibleName(), '暂停')
        self.controls.play_button.click()
        self.assertEqual(playback, ['play', 'pause'])
        self.controls.back_button.click()
        self.controls.forward_button.click()
        slider = self.controls.seek_bar
        slider.setFocus()
        self.app.processEvents()
        QtTest.QTest.keyClick(slider, QtCore.Qt.Key.Key_Right)
        QtTest.QTest.keyClick(slider, QtCore.Qt.Key.Key_Space)
        self.assertEqual(self.seeks, [0, 5000, 10_000])
        self.assertEqual(playback, ['play', 'pause', 'pause'])
        self.controls.reset()
        self.assertFalse(slider.isEnabled())
        self.assertEqual(self.controls.duration_label.text(), '/ 00:00')

    def test_monitor_controls_emit_only_user_changes_and_retain_settings(self):
        self.controls.set_media(10_000)
        volume, muting = [], []
        self.controls.volumeChanged.connect(volume.append)
        self.controls.mutedChanged.connect(muting.append)
        self.controls.set_volume(45)
        self.controls.set_muted(True)
        self.assertEqual((volume, muting), ([], []))
        self.controls.volume_slider.setFocus()
        QtTest.QTest.keyClick(self.controls.volume_slider, QtCore.Qt.Key.Key_Left)
        self.assertEqual(volume, [40])
        self.assertEqual(self.seeks, [])
        self.controls.mute_button.click()
        self.assertEqual(muting, [False])
        self.assertEqual(self.controls.volume_percent, 40)
        self.controls.reset()
        self.controls.set_media(9000)
        self.assertEqual(self.controls.volume_percent, 40)

    def test_time_display_for_long_media_and_screenshot(self):
        self.controls.set_media(3_725_000, 65000)
        self.controls.set_playing(True)
        self.assertEqual(self.controls.position_label.text(), '0:01:05')
        self.assertEqual(self.controls.duration_label.text(), '/ 1:02:05')
        self.assertEqual(timecode(1250, precise=True), '00:01.250')
        screenshot = os.environ.get('LZX_TRANSPORT_SCREENSHOT')
        if screenshot:
            self.controls.set_media(57_000, 26_000)
            self.controls.set_volume(65)
            self.app.processEvents()
            self.assertTrue(self.controls.grab().save(screenshot))
