import copy
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import numpy as np
from qt_compat import QtCore, QtGui, QtWidgets
from app_plugins.builtin.batch_text_video.component_ui import TextBoxProperties
from app_plugins.builtin.batch_text_video.components import new_text_component
from app_plugins.builtin.batch_text_video.font_presets import FontPresetDialog, PRESETS, preset_patch
from app_plugins.builtin.batch_text_video.layers import normalize_layers
from app_plugins.builtin.batch_text_video.text_components import render_text_box


def pixels(image):
    rgba = image.convertToFormat(QtGui.QImage.Format.Format_RGBA8888)
    return np.frombuffer(rgba.constBits().asstring(rgba.sizeInBytes()), np.uint8).reshape(rgba.height(), rgba.width(), 4)


class AdvancedFontPresets(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        from app_plugins.builtin.batch_text_video.fonts import ensure_bundled_fonts
        ensure_bundled_fonts()

    def layer(self, **changes):
        return normalize_layers([{**new_text_component(), 'kind': 'title', 'id': 'title',
                                  'text': 'Život · Dios guía mi vida', **changes}])[0]

    def test_presets_render_with_real_faces_and_leave_layout_identical(self):
        original = self.layer()
        before = copy.deepcopy(original)
        families = QtGui.QFontDatabase.families()
        for index, (name, _) in enumerate(PRESETS):
            with self.subTest(preset=name):
                patch = preset_patch(original, index)
                self.assertIn(patch['font'], families)
                candidate = normalize_layers([{**original, **patch}])[0]
                for key in ('x', 'y', 'width', 'height', 'font_min', 'font_max', 'text', 'source', 'vertical'):
                    self.assertEqual(candidate[key], original[key])
                image, _ = render_text_box(candidate, 540, 270)
                self.assertGreater(np.count_nonzero(pixels(image)[:, :, 3]), 50)
        self.assertEqual(original, before)
        for name in ('Playball', 'Cinzel', 'Lobster'):
            font = QtGui.QFont(name)
            font.setPixelSize(48)
            raw = QtGui.QRawFont.fromFont(font)
            self.assertEqual(raw.familyName(), name)
            for ch in 'Žáôľñí':
                self.assertTrue(raw.supportsCharacter(ch), (name, ch))

    def test_both_gradient_channels_reach_real_pixels_and_can_be_edited(self):
        layer = self.layer(text='IIII IIII', font='Poppins', font_min=100, font_max=100, height=86,
                           color='#ff0000', color_gradient_end='#00ff00', color_gradient='horizontal',
                           outline_position='outside', outline_width=10, outline_opacity=100,
                           outline_color='#ff00ff', outline_gradient_end='#0000ff', outline_gradient='horizontal')
        image, _ = render_text_box(layer, 640, 260)
        colors = pixels(image)
        opaque = colors[:, :, 3] >= 250
        fill = colors[opaque & (colors[:, :, 2] < 20)]
        outline = colors[opaque & (colors[:, :, 2] > 235)]
        self.assertGreater(len(fill), 100)
        self.assertGreater(len(outline), 100)
        self.assertTrue(np.any(fill[:, 0] > 220) and np.any(fill[:, 1] > 220))
        self.assertTrue(np.any(outline[:, 0] > 220) and np.any(outline[:, 0] < 40))
        editor = TextBoxProperties()
        self.addCleanup(editor.deleteLater)
        editor.set_layer(layer)
        changes = []
        editor.changed.connect(changes.append)
        mode = editor.controls['outline_gradient']
        mode.setCurrentIndex(mode.findData('vertical'))
        self.assertEqual(changes[-1]['outline_gradient'], 'vertical')
        self.assertEqual(changes[-1]['outline_gradient_end'], '#0000ff')

    def test_gallery_applies_one_edit_through_the_dialog_and_undo_restores(self):
        from app_plugins.builtin.batch_text_video.ui import BatchTextVideoDialog
        from app_plugins.builtin.batch_text_video.store import Store, fresh_state
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as folder:
            state = fresh_state()
            layer = self.layer()
            state['settings']['layers'] = [layer]
            store = Store(Path(folder))
            store.save(state, 0)
            with patch.object(BatchTextVideoDialog, 'request_background'), patch.object(BatchTextVideoDialog, 'update_preview'):
                owner = BatchTextVideoDialog(store=store)
                self.addCleanup(owner.deleteLater)
                self.addCleanup(owner.close)
                owner.layer_panel.select_layer_id('title')
                owner.reset_editor_history()
                editor = owner.layer_panel.text_properties
                original_font = editor.layer['font']
                selected = []

                def choose():
                    dialog = self.app.activeModalWidget()
                    if isinstance(dialog, FontPresetDialog):
                        dialog.styles.setCurrentRow(0)
                        selected.append(not dialog.preview.pixmap().isNull())
                        output = os.environ.get('FONT_PRESET_QA_PNG')
                        if output:
                            dialog.grab().save(output)
                        dialog.accept_selection()

                QtCore.QTimer.singleShot(0, choose)
                editor.font_presets.click()
                self.assertEqual(selected, [True])
                owner.flush_editor_history()
                self.assertEqual(owner.layer_panel.current()['font'], 'Playball')
                self.assertEqual(owner.layer_panel.current()['outline_gradient'], 'horizontal')
                self.assertTrue(owner.undo_edit())
                self.assertEqual(owner.layer_panel.current()['font'], original_font)
                self.assertTrue(owner.redo_edit())
                self.assertEqual(owner.layer_panel.current()['font'], 'Playball')
                owner.close()

    @unittest.skipUnless(os.environ.get('NODE_FFMPEG'), 'Uses the configured standard FFmpeg')
    def test_real_export_uses_both_outline_colours_from_the_presets(self):
        from app_plugins.builtin.batch_text_video.engine import render_static_text
        from app_plugins.builtin.batch_text_video.store import fresh_state
        ffmpeg = os.environ['NODE_FFMPEG']
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            background = root / 'background.png'
            original = QtGui.QImage(540, 270, QtGui.QImage.Format.Format_RGB32)
            original.fill(QtGui.QColor('#303841'))
            self.assertTrue(original.save(str(background)))
            layer = self.layer(text='DIOS GUÍA MI VIDA', font_min=64, font_max=76, height=78)
            layer.update(preset_patch(layer, 0))
            state = fresh_state()
            state['settings'].update(layers=[layer], aspect='source', darkness=0,
                output_dir=str(root / 'out'), use_voice=False, music_enabled=False,
                unvoiced_duration_seconds=.5, ffmpeg_path=ffmpeg)
            job = dict(id='sample', path=str(background), title='', body='', name='sample', task_dir='')
            state['jobs'] = [job]
            output, _ = render_static_text(job, state, root / 'render-data')
            frame = subprocess.run([ffmpeg, '-v', 'error', '-i', str(output), '-frames:v', '1',
                                    '-f', 'image2pipe', '-vcodec', 'png', 'pipe:1'],
                                   capture_output=True, check=True).stdout
            rgb = pixels(QtGui.QImage.fromData(frame))[:, :, :3].astype(int)
            for color in ('#1254ca', '#9818ba'):
                target = QtGui.QColor(color)
                value = np.array([target.red(), target.green(), target.blue()])
                self.assertGreater(np.count_nonzero(np.max(np.abs(rgb - value), axis=2) < 52), 10)
