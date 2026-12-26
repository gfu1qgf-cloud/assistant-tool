import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image, ImageDraw, ImageFont
from qt_compat import QtCore, QtWidgets

from app_plugins.builtin import image_batch_ops as ops
from app_plugins.builtin.image_batch_ui import ImageBatchDialog
from app_plugins.builtin.image_black_text import black_text_boxes


def synth(text='', ink=(14, 14, 14), textured=True, index=0):
    width, height = 960, 720
    if textured:
        yy, xx = np.ogrid[:height, :width]
        wave = (17*np.sin(xx/60)+21*np.cos(yy/94)+14*np.sin((xx+yy)/51)).astype(np.int16)
        image = Image.fromarray(np.stack([190+wave, 177+wave, 151+wave], axis=2).astype(np.uint8))
    else:
        image = Image.new('RGB', (width, height), (232, 230, 224))
    draw = ImageDraw.Draw(image)
    draw.ellipse((100, 110, 450, 430), fill=(17, 17, 17))
    draw.rectangle((420, 150, 735, 392), fill=(61, 52, 44))
    if text:
        font = ImageFont.truetype('arial.ttf', 42)
        draw.text((85 + index % 8 * 7, 520), text, font=font, fill=ink)
    return image


def run(inputs, mode, **kwargs):
    return ops.run_image_batch({'inputs': [str(p) for p in inputs], 'mode': mode,
                                'recursive': True, **kwargs}, Mock())


class ConversionTests(unittest.TestCase):
    def test_sixteen_bit_grayscale_is_not_clipped_to_white(self):
        with TemporaryDirectory() as temporary:
            base = Path(temporary)
            levels = np.tile(np.array([0, 8192, 32768, 65535], dtype=np.uint16), (12, 1))
            original = base/'grayscale.png'
            Image.fromarray(levels).save(original)
            png = run([original], 'convert', format='PNG', output=str(base/'PNG'))['rows'][0]['output']
            jpg = run([original], 'convert', format='JPEG', output=str(base/'JPG'))['rows'][0]['output']
            with Image.open(png) as out:
                np.testing.assert_array_equal(np.asarray(out), levels)
            with Image.open(jpg) as out:
                self.assertAlmostEqual(out.getpixel((2, 5)), 128, delta=5)

    def test_content_beats_suffix_and_recurses_without_reprocessing_output(self):
        with TemporaryDirectory() as temporary:
            base = Path(temporary)
            (base/'nested').mkdir()
            (base/'out').mkdir()
            img = Image.new('RGB', (60, 48), (10, 100, 180))
            img.save(base/'nested'/'found.jpg', 'PNG')
            img.save(base/'mystery.data', 'WEBP')
            img.save(base/'nested'/'found.webp', 'JPEG')
            (base/'wrong.png').write_bytes(b'not an image')
            (base/'notes.txt').write_text('not an image')
            img.save(base/'out'/'old.png', 'PNG')
            originals = {p: p.read_bytes() for p in base.rglob('*') if p.is_file()}
            rows = run([base], 'convert', format='JPEG', output=str(base/'out'))['rows']
            outputs = [row for row in rows if row['status'] == 'converted']
            self.assertEqual({row['actual'] for row in outputs}, {'WEBP','JPEG','PNG'})
            self.assertEqual(sum(row['status'] == 'error' for row in rows), 1)
            self.assertNotIn(str(base/'out'/'old.png'), {row['path'] for row in rows})
            self.assertEqual(len({row['output'] for row in outputs}), 3)
            for row in outputs:
                dest = Path(row['output'])
                self.assertEqual(dest.suffix, '.jpg')
                if '/nested/' in row['path'].replace('\\', '/'):
                    self.assertEqual(dest.parent.name, 'nested')
                with Image.open(dest) as out:
                    self.assertEqual(out.format, 'JPEG')
            self.assertEqual({p: p.read_bytes() for p in originals}, originals)
            repeated = run([base], 'convert', format='JPEG', output=str(base/'out'))['rows']
            self.assertFalse({row['output'] for row in repeated if 'output' in row}
                             & {row['output'] for row in outputs})

    def test_explicit_file_can_convert_beside_source_without_overwriting(self):
        with TemporaryDirectory() as temporary:
            base = Path(temporary)
            original = base / 'same.png'
            Image.new('RGB', (24, 24), 'red').save(original)
            before = original.read_bytes()
            result = run([original], 'convert', format='PNG', output=str(base))['rows'][0]
            self.assertEqual(Path(result['output']).name, 'same (2).png')
            self.assertEqual(original.read_bytes(), before)
            with self.assertRaisesRegex(ValueError, '上级'):
                run([base], 'convert', format='PNG', output=str(base))

    def test_animation_not_flattened_by_default_alpha_and_orientation(self):
        with TemporaryDirectory() as temporary:
            base = Path(temporary)
            frames = [Image.new('RGB', (32, 24), color) for color in ('red', 'blue')]
            gif = base/'motion.fake'
            frames[0].save(gif, 'GIF', save_all=True, append_images=frames[1:], duration=100)
            transparent = base/'alpha.src'
            Image.new('RGBA', (32, 24), (5, 3, 8, 0)).save(transparent, 'PNG')
            rotated = base/'rotated.src'
            exif = Image.Exif()
            exif[274] = 6
            frames[0].save(rotated, 'JPEG', exif=exif)
            rows = run([base], 'convert', format='PNG', output=str(base/'png'))['rows']
            found = {Path(row['path']).name: row for row in rows}
            self.assertEqual(found[gif.name]['status'], 'skipped')
            with Image.open(found[transparent.name]['output']) as image:
                self.assertEqual(image.getpixel((0, 0))[3], 0)
            with Image.open(found[rotated.name]['output']) as image:
                self.assertEqual(image.size, (24, 32))
                self.assertNotIn(274, image.getexif())
            rows = run([gif, transparent], 'convert', format='JPEG', output=str(base/'jpg'), first_frame=True)['rows']
            self.assertEqual(rows[0]['detail'], '只转换首帧')
            with Image.open(rows[1]['output']) as image:
                self.assertEqual(image.getpixel((0, 0)), (255, 255, 255))


class AuditTests(unittest.TestCase):
    def test_dark_shapes_not_automatically_text(self):
        blank = synth()
        black = synth('Dnes je krásny deň – Modlitba')
        blue = synth('Dnes je krásny deň – Modlitba', ink=(10, 25, 131))
        white = synth('Dnes je krásny deň – Modlitba', ink=(250, 248, 248))
        self.assertFalse(black_text_boxes(np.asarray(blank)))
        self.assertFalse(black_text_boxes(np.asarray(blue)))
        self.assertFalse(black_text_boxes(np.asarray(white)))
        regions = black_text_boxes(np.asarray(black))
        self.assertTrue(regions)
        self.assertTrue(any(top > .65 and bottom < .88 for _l, top, _r, bottom in regions))

    def test_cjk_typography_if_os_font_available(self):
        windir = Path(os.environ.get('WINDIR', 'C:/Windows'))
        font = windir/'Fonts'/'msyh.ttc'
        if not font.is_file():
            self.skipTest('Windows CJK system font unavailable')
        image = synth()
        ImageDraw.Draw(image).text((120, 500), '正在人工审核图片', font=ImageFont.truetype(str(font), 39), fill='black')
        boxes = black_text_boxes(np.asarray(image), sensitive=True)
        self.assertTrue(any(top > .62 for _left, top, _right, _bottom in boxes))

    def test_batch_benchmark_skips_non_images_and_finds_synthetic_dark_text(self):
        with TemporaryDirectory() as temporary:
            base = Path(temporary)
            n = 80
            for i in range(n):
                synth('Modlitba za moju rodinu' if i % 2 else '', index=i).save(base/f'{i:03}.jpg', 'JPEG', quality=91)
            (base/'note.txt').write_text('not image')
            start = time.perf_counter()
            result = run([base], 'audit')
            elapsed = time.perf_counter() - start
            self.assertEqual(result['scanned'], n + 1)
            suspects = sum(row['status'] == 'suspect' for row in result['rows'])
            self.assertEqual(suspects, n // 2)
            self.assertTrue(all(row['status'] == ('suspect' if int(Path(row['path']).stem) % 2 else 'unchecked')
                                for row in result['rows']))
            print(f'IMAGE_AUDIT n={n} size=960x720 elapsed={elapsed:.3f}s mean_ms={elapsed*1000/n:.1f}', flush=True)


class WindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def test_real_background_audit_survives_window_close_and_loads_preview(self):
        from model.BackgroundTasks import BackgroundTaskManager

        manager = BackgroundTaskManager()
        context = Mock()
        context.submit_background_task.side_effect = lambda **options: manager.submit(owner='inventory', **options)
        dialog = ImageBatchDialog(context)
        try:
            with TemporaryDirectory() as temporary:
                path = Path(temporary)/'input.not_png'
                synth('Fast preview text').save(path, 'PNG')
                dialog.add_paths([path])
                dialog.tabs.setCurrentIndex(1)
                dialog.show()
                dialog.audit_button.click()
                job = dialog.job
                self.assertIsNotNone(job)
                dialog.close()
                limit = time.monotonic() + 6
                while (dialog.job is not None or dialog.preview.image.isNull()) and time.monotonic() < limit:
                    self.app.processEvents()
                    time.sleep(.01)
                self.assertEqual(manager.get(job.task_id)['status'], 'succeeded')
                self.assertFalse(dialog.isVisible())
                self.assertFalse(dialog.preview.image.isNull())
                self.assertTrue(dialog.preview.boxes)
                self.assertIn('待审核 1', dialog.status.text())
        finally:
            dialog.deleteLater()
            manager.shutdown()
            manager.deleteLater()
            self.app.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)

    def test_marking_moves_to_next_and_undo_restores_to_pending(self):
        dialog = ImageBatchDialog(Mock())
        try:
            dialog.tabs.setCurrentIndex(1)
            dialog.completed({'mode': 'audit', 'scanned': 2, 'rows': [
                {'path': 'a.png', 'actual': 'PNG', 'status': 'suspect', 'stamp':[1, 2]},
                {'path': 'b.png', 'actual': 'PNG', 'status': 'suspect', 'stamp':[1, 3]}]})
            self.assertEqual(dialog.model.rowCount(), 2)
            dialog.mark_black.click()
            self.assertEqual(dialog.model.rowCount(), 1)
            self.assertEqual(dialog.selected_row()['path'], 'b.png')
            dialog.filter.setCurrentIndex(dialog.filter.findData('black'))
            self.assertEqual(dialog.model.rowCount(), 1)
            self.assertEqual(dialog.selected_row()['path'], 'a.png')
            dialog.undo_mark.click()
            self.assertEqual(dialog.model.rowCount(), 0)
            dialog.filter.setCurrentIndex(dialog.filter.findData('suspect'))
            self.assertEqual(dialog.model.rowCount(), 2)
            self.assertIn('待审核 2', dialog.status.text())
            with patch('qt_compat.QtGui.QDesktopServices.openUrl') as shell:
                dialog.open_converted()
                shell.assert_not_called()
        finally:
            dialog.deleteLater()
            self.app.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
