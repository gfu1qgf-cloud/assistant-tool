"""Proxy movement uses the existing frame and keeps authoritative geometry intact."""
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from qt_compat import QtCore, QtGui, QtWidgets
from app_plugins.builtin.batch_text_video.layers import DEFAULT_LAYERS
from app_plugins.builtin.batch_text_video.preview import Preview
from app_plugins.builtin.batch_text_video.preview_drag_frame import DragFrame
from app_plugins.builtin.batch_text_video.store import Store
from app_plugins.builtin.batch_text_video.ui import BatchTextVideoDialog


def mouse(kind, point):
    left = QtCore.Qt.MouseButton.LeftButton
    button = QtCore.Qt.MouseButton.NoButton if kind == QtCore.QEvent.Type.MouseMove else left
    held = QtCore.Qt.MouseButton.NoButton if kind == QtCore.QEvent.Type.MouseButtonRelease else left
    return QtGui.QMouseEvent(kind, point, point, button, held, QtCore.Qt.KeyboardModifier.AltModifier)


def rect(x, y, width, height):
    return QtCore.QRectF(x, y, width, height)


def layer(identifier, path, *, x=25, y=50, width=20, height=20):
    return dict(id=identifier, name=identifier, kind='image', source='file', path=str(path),
                enabled=True, opacity=100, x=x, y=y, width=width, height=height)


def color_image(color, size=64):
    image = QtGui.QImage(size, size, QtGui.QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(QtGui.QColor(color))
    return image


def wait_for_preview(app, window):
    deadline = time.monotonic() + 7
    while window.overlay_worker is not None and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(.005)
    if window.overlay_worker is not None:
        raise AssertionError('preview worker did not settle')


class BatchDragResponseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def test_proxy_moves_pixels_and_preserves_layers_above_without_drawing_old_copy(self):
        view = Preview()
        view.resize(400, 400)
        view.canvas_size = QtCore.QSize(400, 400)
        lower = layer('subject', '')
        top = layer('top', '', x=55, width=4)
        view.set_layers([lower, top], lower['id'])
        view.show_bounds = False
        frame = DragFrame(400, 400)
        frame.reset(0)
        frame.add(lower, color_image('red'), rect(60, 160, 80, 80), opacity=1)
        frame.add(top, color_image('lime'), rect(212, 160, 16, 80), opacity=1)
        view.set_drag_frame(frame, [lower, top])
        start = QtCore.QPointF(100, 200)
        end = QtCore.QPointF(250, 200)
        try:
            view.mousePressEvent(mouse(QtCore.QEvent.Type.MouseButtonPress, start))
            view.mouseMoveEvent(mouse(QtCore.QEvent.Type.MouseMove, end))
            image = color_image('black', 400)
            painter = QtGui.QPainter(image)
            try:
                view._paint_composition(painter, view.canvas_rect())
            finally:
                painter.end()
            self.assertEqual(image.pixelColor(100, 200), QtGui.QColor('black'))
            self.assertEqual(image.pixelColor(250, 200), QtGui.QColor('red'))
            self.assertEqual(image.pixelColor(220, 200), QtGui.QColor('lime'))
            self.assertTrue(view.drag_active)
        finally:
            view.cancel_drag()
            view.deleteLater()

    def test_many_moves_skip_inspector_save_and_refresh_until_release(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            path = root / 'visual.png'
            self.assertTrue(color_image('red').save(str(path)))
            store = Store(root)
            state = store.load()
            state['settings'].update(layers=[layer('poster', path),
                                             *[dict(item, enabled=False) for item in DEFAULT_LAYERS]])
            store.save(state, state['revision'])
            with patch.object(BatchTextVideoDialog, 'request_background'):
                window = BatchTextVideoDialog(store=store)
                try:
                    window.show()
                    self.app.processEvents()
                    wait_for_preview(self.app, window)
                    preview = window.preview
                    self.assertIsNotNone(preview._proxy)
                    self.assertTrue(preview._proxy[0].has_layer('poster'))
                    selected = next(item for item in preview.layers if item['id'] == 'poster')
                    start = preview.layer_rect(selected).center()
                    preview.mousePressEvent(mouse(QtCore.QEvent.Type.MouseButtonPress, start))
                    with patch.object(window.layer_panel, 'set_geometry', wraps=window.layer_panel.set_geometry) as panel, \
                         patch.object(window, 'persist_editor', wraps=window.persist_editor) as save, \
                         patch.object(window, 'update_preview', wraps=window.update_preview) as refresh:
                        for step in range(1, 100):
                            end = start + QtCore.QPointF(step * preview.canvas_rect().width() / 500, 0)
                            preview.mouseMoveEvent(mouse(QtCore.QEvent.Type.MouseMove, end))
                        panel.assert_not_called()
                        save.assert_not_called()
                        refresh.assert_not_called()
                        self.assertTrue(preview.drag_active)
                        self.assertEqual(window.layer_panel.current()['x'], 25)
                        preview.mouseReleaseEvent(mouse(QtCore.QEvent.Type.MouseButtonRelease, end))
                        panel.assert_called_once()
                        save.assert_called_once()
                        refresh.assert_called_once()
                    saved = next(item for item in store.load()['settings']['layers'] if item['id'] == 'poster')
                    self.assertGreater(saved['x'], 44)
                    wait_for_preview(self.app, window)
                    self.assertIsNone(preview._pending_drag)
                    self.assertEqual(preview._proxy[1]['poster'][0], saved['x'])
                    # Esc restores the original geometry without a write or re-layout.
                    point = preview.layer_rect(saved).center()
                    with patch.object(window, 'persist_editor', wraps=window.persist_editor) as save:
                        preview.mousePressEvent(mouse(QtCore.QEvent.Type.MouseButtonPress, point))
                        preview.mouseMoveEvent(mouse(QtCore.QEvent.Type.MouseMove, point + QtCore.QPointF(25, 0)))
                        preview.cancel_drag()
                        save.assert_not_called()
                    self.assertEqual(window.layer_panel.current()['x'], saved['x'])
                    previous_frame = preview._proxy[0]
                    window.animation_timeline.jump(window.animation_timeline.STEPS//2)
                    deadline = time.monotonic() + 7
                    while preview._proxy[0] is previous_frame and time.monotonic() < deadline:
                        self.app.processEvents()
                        time.sleep(.005)
                    self.assertIsNot(preview._proxy[0], previous_frame)
                finally:
                    window.close()
                    wait_for_preview(self.app, window)
                    window.deleteLater()
                    self.app.processEvents()


    def test_resize_proxy_preserves_image_aspect(self):
        view = Preview()
        view.resize(400, 400)
        view.canvas_size = QtCore.QSize(400, 400)
        poster = layer('subject', '', x=50)
        view.set_layers([poster], poster['id'])
        view.set_snapping_enabled(False)
        frame = DragFrame(400, 400)
        frame.reset(0)
        frame.add(poster, color_image('red'), rect(160, 160, 80, 80), opacity=1)
        view.set_drag_frame(frame, [poster])
        handle = dict(view.handle_rects(poster))[(1, 1)].center()
        end = handle + QtCore.QPointF(80, 40)
        try:
            view.mousePressEvent(mouse(QtCore.QEvent.Type.MouseButtonPress, handle))
            view.mouseMoveEvent(mouse(QtCore.QEvent.Type.MouseMove, end))
            image = color_image('black', 400)
            painter = QtGui.QPainter(image)
            try:
                view._paint_composition(painter, view.canvas_rect())
            finally:
                painter.end()
            # The box grows 160 × 120; the image grows to 120 × 120 inside it.
            self.assertEqual(image.pixelColor(190, 164), QtGui.QColor('red'))
            self.assertEqual(image.pixelColor(320, 200), QtGui.QColor('black'))
            self.assertEqual(image.pixelColor(270, 275), QtGui.QColor('red'))
        finally:
            view.cancel_drag()
            view.deleteLater()
