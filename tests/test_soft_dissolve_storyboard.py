import json
import tempfile
from pathlib import Path
import unittest

import cv2
import numpy as np

from app_plugins.builtin.facebook_contact_sheet import engine, task_cache, ui
from qt_compat import QtWidgets


def _scenes():
    first = np.full((90, 160, 3), (28, 35, 42), np.uint8)
    second = np.full_like(first, 38)
    cv2.rectangle(first, (0, 0), (86, 89), (24, 137, 224), -1)
    cv2.circle(first, (46, 43), 22, (215, 191, 28), -1)
    cv2.rectangle(second, (66, 32), (159, 89), (222, 173, 28), -1)
    cv2.rectangle(second, (37, 0), (154, 28), (191, 30, 204), -1)
    return first, second


def _blend(first, second, count):
    # Ease in/out instead of abrupt starts/ends with high per-frame differences.
    frames = []
    for index in range(1, count + 1):
        part = index / (count + 1)
        part = part * part * (3 - 2 * part)
        frames.append(cv2.addWeighted(first, 1 - part, second, part, 0))
    return frames


def _sample(frames):
    return [(index / 5, engine._descriptor(frame)) for index, frame in enumerate(frames)]


class SoftDissolveTests(unittest.TestCase):
    def test_three_second_crossfade_is_one_cut_and_preserves_nearby_hard_cut(self):
        first, second = _scenes()
        switched = np.full_like(first, 250)
        frames = [first] * 10 + _blend(first, second, 14) + [second] * 10 + [switched] * 8
        cuts = engine.classify_cuts(_sample(frames))
        self.assertEqual([cut.kind for cut in cuts], ["慢叠化/渐变", "硬切"], cuts)
        self.assertAlmostEqual(cuts[0].seconds, 3.3, delta=0.35)
        self.assertIsNotNone(cuts[0].transition)
        self.assertLess(cuts[0].transition[0], cuts[0].seconds)
        self.assertGreater(cuts[0].transition[1], cuts[0].seconds)
        self.assertAlmostEqual(cuts[1].seconds, 6.8, delta=0.3)

    def test_dissolve_can_detect_different_shots_with_some_subject_motion(self):
        first, second = _scenes()
        frames = []
        for i in range(36):
            a, b = first.copy(), second.copy()
            cv2.circle(a, (106 + i % 12, 61), 7, (116, 200, 142), -1)
            cv2.circle(b, (30 + i % 10, 36), 5, (142, 185, 57), -1)
            mix = max(0.0, min(1.0, (i - 10) / 15))
            frames.append(cv2.addWeighted(a, 1 - mix, b, mix, 0))
        cuts = engine.classify_cuts(_sample(frames))
        self.assertEqual(len(cuts), 1, cuts)
        self.assertEqual(cuts[0].kind, "慢叠化/渐变")
        self.assertAlmostEqual(cuts[0].seconds, 3.5, delta=0.35)

    def test_slow_pan_and_zoom_that_pause_at_each_end_do_not_cut(self):
        canvas = np.full((140, 280, 3), (30, 37, 40), np.uint8)
        cv2.rectangle(canvas, (12, 10), (90, 130), (22, 145, 235), -1)
        cv2.circle(canvas, (120, 65), 34, (212, 173, 23), -1)
        cv2.rectangle(canvas, (179, 8), (255, 115), (220, 51, 186), -1)
        for start, end in (((0, 10, 160, 100), (105, 10, 265, 100)),
                           ((0, 0, 280, 140), (53, 20, 180, 112))):
            frames = []
            for amount in [0] * 10 + [index / 20 for index in range(1, 20)] + [1] * 10:
                amount = amount * amount * (3 - 2 * amount)
                x, y, r, b = [round(a * (1 - amount) + c * amount) for a, c in zip(start, end)]
                frames.append(cv2.resize(canvas[y:b, x:r], (160, 90), interpolation=cv2.INTER_AREA))
            self.assertEqual(engine.classify_cuts(_sample(frames)), [])

    def test_gradual_exposure_change_and_flash_do_not_cut(self):
        source, _ = _scenes()
        subdued = cv2.convertScaleAbs(source, alpha=0.48, beta=14)
        frames = [subdued] * 10 + _blend(subdued, source, 14) + [source] * 10
        self.assertEqual(engine.classify_cuts(_sample(frames)), [])
        frames = [source] * 10 + [subdued] + [source] * 10
        self.assertEqual(engine.classify_cuts(_sample(frames)), [])

    def test_video_exports_the_clean_incoming_shot_and_never_adds_periodic_frame_in_a_dissolve(self):
        from PIL import Image

        first, second = _scenes()
        frames = [first] * 11 + _blend(first, second, 29) + [second] * 9
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            video = root / "slow.avi"
            writer = cv2.VideoWriter(str(video), cv2.VideoWriter_fourcc(*"MJPG"), 10, (160, 90))
            self.assertTrue(writer.isOpened())
            try:
                for frame in frames:
                    writer.write(frame)
            finally:
                writer.release()
            duration, cuts = engine.detect_cuts(video)
            self.assertEqual(len(cuts), 1, cuts)
            transition = cuts[0].transition
            self.assertIsNotNone(transition)
            for cut in engine.add_overview_frames(cuts, duration, max_interval=0.5):
                if cut.kind == "定时补帧":
                    self.assertFalse(transition[0] <= cut.seconds <= transition[1])
            files = engine.render_contact_sheets(video, duration, cuts, root, separate=True)
            self.assertEqual(len(files), 2)
            with Image.open(files[1]) as exported:
                rgb = np.asarray(exported).astype(np.float32)
                expected = second[:, :, ::-1].astype(np.float32)
                self.assertLess(float(np.abs(rgb - expected).mean()), 6)
            sheet = engine.render_contact_sheets(video, duration, cuts, root)[0]
            with Image.open(sheet) as exported:
                # Second cell near the center of the incoming shot's colored block.
                self.assertLess(sum(abs(a - b) for a, b in zip(exported.getpixel((560, 145)), (28, 173, 222))), 40)

    def test_cancel_is_checked_during_slow_pass(self):
        first, second = _scenes()
        with self.assertRaises(engine.AnalysisCanceled):
            engine.classify_cuts(_sample([first] * 10 + _blend(first, second, 14) + [second] * 10),
                                 canceled=lambda: True)


class SoftDissolveIntegrationTests(unittest.TestCase):
    def test_old_cache_can_be_viewed_without_redownloading_but_explicit_generate_uses_current_rules(self):
        link = "https://www.instagram.com/reel/Sample/"
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root)
            image = folder / "previous.jpg"
            image.write_bytes(b"fixture")
            task_cache.remember_sheets(folder, link, [image])
            manifest = task_cache.manifest_path(folder, link)
            old = json.loads(manifest.read_text(encoding="utf-8"))
            old["analysis_version"] = 2
            manifest.write_text(json.dumps(old), encoding="utf-8")
            self.assertEqual(task_cache.cached_sheets(folder, link), [image])
            self.assertEqual(task_cache.cached_sheets(folder, link, separate=False), [])
            self.assertEqual(image.read_bytes(), b"fixture")

    def test_editing_cut_table_preserves_dissolve_bounds_for_reexport(self):
        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        dialog = ui.ContactSheetDialog()
        try:
            dialog._fill_cuts([engine.Cut(2.1, "慢叠化/渐变", transition=(1.2, 3.1)),
                               engine.Cut(4.0, "手动")])
            cut, manual = dialog._table_cuts()
            self.assertEqual(cut.transition, (1.2, 3.1))
            self.assertIsNone(manual.transition)
        finally:
            dialog.close()
            dialog.deleteLater()
            app.processEvents()
