import os
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from qt_compat import QtCore, QtGui, QtWidgets
from app_plugins.host import PluginHost
from app_plugins.builtin.video_sorter.plugin import VideoSorterPlugin
from app_plugins.builtin.video_sorter import task_matching as matcher
from model.AppDataStorage import ApplicationStorage
from model.BackgroundTasks import TaskRunContext


class Fixture:
    def setUp(self):
        super().setUp()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve()
        self.project = self.folder / '今日任务'
        self.source = self.folder / '分拣站'
        self.source.mkdir()
        self.a = self.make_target('A')
        self.b = self.make_target('B')
        self.results = []

    def make_target(self, task_id):
        target = self.project / '口播' / task_id
        reference = target / '参考图'
        reference.mkdir(parents=True)
        (reference / f'{task_id}.png').write_bytes(b'fake-image')
        return {'task_id': task_id, 'task_type': '口播', 'target_dir': str(target), 'label': task_id}

    def fake_matching(self, score, broken=''):
        fake = Mock()
        fake.get_features.side_effect = lambda value: (None, [value] * 8)
        fake.match.side_effect = lambda left, right: score(left[0], right[0])

        def frame(path):
            stem = Path(path).stem
            if stem == broken:
                raise matcher.cv2.error('bad file')
            return stem

        classifier = patch.object(matcher, 'FeatureMatcher', return_value=fake)
        classifier.start().get_video_frame_clean.side_effect = frame
        self.addCleanup(classifier.stop)
        images = patch.object(matcher, 'cv_imread', side_effect=lambda path: Path(path).stem)
        images.start()
        self.addCleanup(images.stop)

    def args(self, targets=None, files=()):
        return {'project': str(self.project), 'targets': targets or [self.a, self.b],
                'source_dir': str(self.source), 'files': files, 'threshold': .03}

    def video(self, name):
        result = self.source / f'{name}.mp4'
        result.write_bytes(name.encode())
        return result

    def context(self):
        return TaskRunContext(threading.Event(), lambda *args: self.results.append(args), lambda *_: None)

    def move(self, plan, entries, *, cleanup=False):
        return matcher.move_task_videos({**plan, 'entries': entries, 'recycle_duplicates': cleanup}, self.context())

    def simulated_recycle_bin(self):
        trash = self.folder/'模拟回收站'
        trash.mkdir()
        patcher = patch('app_plugins.builtin.video_sorter.duplicates._send_to_trash',
                        side_effect=lambda path: path.rename(trash/path.name))
        simulated = patcher.start()
        self.addCleanup(patcher.stop)
        return simulated, trash


class TaskVideoMatchingTests(Fixture, unittest.TestCase):
    def test_low_score_only_moves_with_explicit_confirmation_and_still_checks_duplicates(self):
        source = self.video('low')
        self.fake_matching(lambda _image, _video: .02)
        plan = matcher.preview_task_videos(self.args([self.a]), self.context())
        [entry] = plan['entries']
        self.assertTrue(matcher.can_confirm_low_score(entry))
        self.assertEqual(self.move(plan, [entry], cleanup=True)['updates'], [])
        self.assertTrue(source.exists())
        target = Path(self.a['target_dir'])
        existing = target / source.name
        existing.write_bytes(source.read_bytes())
        approved = {**plan, 'confirm_low_score': True, 'recycle_duplicates': False}
        duplicate = matcher.move_task_videos(approved, self.context())
        self.assertEqual(duplicate['updates'][0]['state'], matcher.DUPLICATE_TARGET)
        self.assertTrue(source.exists())
        existing.unlink()
        moved = matcher.move_task_videos(approved, self.context())
        self.assertEqual(moved['updates'][0]['state'], matcher.MOVED)
        self.assertFalse(source.exists())
        self.assertTrue(existing.exists())

    def test_low_score_without_a_candidate_cannot_be_confirmed(self):
        self.video('unidentified')
        self.fake_matching(lambda _image, _video: 0.)
        plan = matcher.preview_task_videos(self.args(), self.context())
        [entry] = plan['entries']
        self.assertEqual(entry['state'], matcher.LOW_SCORE)
        self.assertFalse(matcher.can_confirm_low_score(entry))

    def test_ambiguous_move_refuses_unlisted_target_and_keeps_duplicate(self):
        source = self.video('similar')
        self.fake_matching(lambda image, _video: .20 if image == 'A' else .19)
        plan = matcher.preview_task_videos(self.args(), self.context())
        [item] = plan['entries']
        self.assertEqual(item['state'], matcher.AMBIGUOUS)
        self.assertEqual([c['target']['task_id'] for c in item['candidates']], ['A', 'B'])
        self.assertFalse(self.move(plan, [item], cleanup=True)['updates'])
        invalid = self.make_target('C')['target_dir']
        with self.assertRaisesRegex(ValueError, '不是本次预览'):
            matcher.move_task_videos({**plan, 'confirm_ambiguous_target': invalid}, self.context())
        existing = Path(self.b['target_dir']) / source.name
        existing.write_bytes(source.read_bytes())
        result = matcher.move_task_videos({**plan, 'confirm_ambiguous_target': self.b['target_dir']}, self.context())
        [updated] = result['updates']
        self.assertEqual((updated['state'], updated['target']['task_id']), (matcher.DUPLICATE_TARGET, 'B'))
        self.assertEqual(source.read_bytes(), existing.read_bytes())

    def test_duplicate_downloads_and_existing_target_copy_are_not_approved(self):
        first = self.source/'a.mp4'
        repeat = self.source/'a (2).mp4'
        first.write_bytes(b'first clip')
        repeat.write_bytes(first.read_bytes())
        incoming = self.source/'b.mp4'
        incoming.write_bytes(b'other clip')
        child = Path(self.a['target_dir'])/'成片'
        child.mkdir()
        (child/'already-renamed.mov').write_bytes(incoming.read_bytes())
        different = self.source/'different.mp4'
        different.write_bytes(b'3rd-- clip')  # same size, different bytes
        self.fake_matching(lambda *_: .6)
        plan = matcher.preview_task_videos(self.args([self.a], list(map(str, (first, repeat, incoming, different)))),
                                           self.context())
        self.assertEqual([entry['state'] for entry in plan['entries']],
                         [matcher.READY, matcher.DUPLICATE_BATCH, matcher.DUPLICATE_TARGET, matcher.READY])
        self.assertIn('发现 2 个重复', plan['summary'])
        result = self.move(plan, plan['entries'])
        self.assertEqual(len(result['paths']), 2)
        self.assertFalse(first.exists())
        self.assertFalse(different.exists())
        self.assertTrue(repeat.exists() and incoming.exists())
        self.assertEqual((child/'already-renamed.mov').read_bytes(), b'other clip')

    def test_only_recycles_after_the_matching_copy_is_in_the_task(self):
        first = self.video('first')
        repeat = self.source/'repeat.mp4'
        repeat.write_bytes(first.read_bytes())
        self.fake_matching(lambda *_: .6)
        simulated, trash = self.simulated_recycle_bin()
        plan = matcher.preview_task_videos(self.args([self.a], [str(first), str(repeat)]), self.context())
        simulated.assert_not_called()
        result = self.move(plan, [plan['entries'][1]], cleanup=True)
        self.assertEqual(result['updates'][0]['state'], matcher.NO_KEPT_COPY)
        self.assertTrue(first.exists() and repeat.exists())
        simulated.assert_not_called()
        result = self.move(plan, plan['entries'], cleanup=True)
        self.assertIn('1 个重复副本已移入回收站', result['summary'])
        self.assertEqual([entry['state'] for entry in result['updates']], [matcher.MOVED, matcher.RECYCLED])
        self.assertEqual((Path(self.a['target_dir'])/first.name).read_bytes(), b'first')
        self.assertEqual((trash/repeat.name).read_bytes(), b'first')
        self.assertFalse(repeat.exists())

    def test_existing_copy_can_be_cleaned_when_there_is_nothing_to_move(self):
        source = self.video('first')
        keeper = Path(self.a['target_dir'])/'already.mp4'
        keeper.write_bytes(source.read_bytes())
        self.fake_matching(lambda *_: .6)
        simulated, trash = self.simulated_recycle_bin()
        plan = matcher.preview_task_videos(self.args([self.a]), self.context())
        simulated.assert_not_called()
        self.assertEqual(plan['entries'][0]['state'], matcher.DUPLICATE_TARGET)
        result = self.move(plan, plan['entries'], cleanup=True)
        self.assertEqual(result['paths'], [])
        self.assertEqual(result['updates'][0]['state'], matcher.RECYCLED)
        self.assertEqual(keeper.read_bytes(), (trash/source.name).read_bytes())
        self.assertFalse(source.exists())

    def test_missing_keeper_and_failed_recycle_leave_original_intact(self):
        source = self.video('first')
        keeper = Path(self.a['target_dir'])/'already.mp4'
        keeper.write_bytes(source.read_bytes())
        self.fake_matching(lambda *_: .6)
        plan = matcher.preview_task_videos(self.args([self.a]), self.context())
        keeper.unlink()
        with patch('app_plugins.builtin.video_sorter.duplicates._send_to_trash',
                   side_effect=OSError('fixture: recycle bin unavailable')) as bin:
            result = self.move(plan, plan['entries'], cleanup=True)
            self.assertEqual(result['updates'][0]['state'], matcher.NO_KEPT_COPY)
            bin.assert_not_called()
            keeper.write_bytes(source.read_bytes())
            result = self.move(plan, plan['entries'], cleanup=True)
            self.assertEqual(result['updates'][0]['state'], matcher.FAILED)
            bin.assert_called_once_with(source)
        self.assertEqual(source.read_bytes(), b'first')
        self.assertEqual(keeper.read_bytes(), b'first')

    def test_destructive_check_compares_bytes_even_after_duplicate_classification(self):
        from app_plugins.builtin.video_sorter.duplicates import recycle_duplicate
        from model.TaskFileDrop import local_file_stamp
        source = self.video('first')
        keeper = Path(self.a['target_dir'])/'already.mp4'
        keeper.write_bytes(b'other')
        with patch('app_plugins.builtin.video_sorter.duplicates._send_to_trash') as bin:
            with self.assertRaisesRegex(ValueError, '内容已不同'):
                recycle_duplicate(source, keeper, self.project, local_file_stamp(source), lambda: None)
            bin.assert_not_called()
        self.assertEqual(source.read_bytes(), b'first')
        self.assertEqual(keeper.read_bytes(), b'other')

    def test_target_copy_arriving_after_preview_still_prevents_move(self):
        source = self.video('first')
        self.fake_matching(lambda *_: .6)
        plan = matcher.preview_task_videos(self.args([self.a]), self.context())
        self.assertEqual(plan['entries'][0]['state'], matcher.READY)
        (Path(self.a['target_dir'])/'downloaded-later.mp4').write_bytes(source.read_bytes())
        result = self.move(plan, plan['entries'])
        self.assertEqual(result['paths'], [])
        self.assertEqual(result['updates'][0]['state'], matcher.DUPLICATE_TARGET)
        self.assertIn('1 个重复未移动', result['summary'])
        self.assertTrue(source.is_file())

    def test_size_prefilter_does_not_hash_a_unique_video(self):
        source = self.video('first')
        (Path(self.a['target_dir'])/'other.mp4').write_bytes(b'different size')
        self.fake_matching(lambda *_: .6)
        with patch('model.MaterialDuplicateIndex._digest', side_effect=AssertionError('unnecessary hashing')):
            plan = matcher.preview_task_videos(self.args([self.a]), self.context())
            self.assertEqual(plan['entries'][0]['state'], matcher.READY)
            self.assertEqual(len(self.move(plan, plan['entries'])['paths']), 1)
        self.assertFalse(source.exists())

    def test_preview_only_uses_selected_tasks_and_move_leaves_reference_folder_unmodified(self):
        first, second = self.video('first'), self.video('second')
        self.fake_matching(lambda image, video: {
            ('A', 'first'): .24, ('B', 'first'): .4,
            ('A', 'second'): .35, ('B', 'second'): .1,
        }.get((image, video), 0))
        plan = matcher.preview_task_videos(self.args([self.a]), self.context())
        self.assertEqual([item['target']['task_id'] for item in plan['entries']], ['A', 'A'])
        self.assertTrue(first.exists() and second.exists())
        target = Path(self.a['target_dir'])
        (target / first.name).write_bytes(b'existing')
        result = self.move(plan, [plan['entries'][0]])
        self.assertFalse(first.exists())
        self.assertTrue(second.exists())
        self.assertEqual((target / first.name).read_bytes(), b'existing')
        self.assertEqual(Path(result['paths'][0]).read_bytes(), b'first')
        self.assertEqual(Path(result['paths'][0]).parent, target)
        self.assertEqual(list((target/'参考图').iterdir()), [target/'参考图'/'A.png'])

    def test_two_similar_tasks_and_unreadable_video_do_not_block_clear_one(self):
        for name in ('ambiguous', 'broken', 'clear'):
            self.video(name)
        self.fake_matching(lambda image, video: {
            ('A','ambiguous'): .031, ('B','ambiguous'): .029,
            ('A','clear'): .3, ('B','clear'): .02,
        }.get((image, video), 0), broken='broken')
        plan = matcher.preview_task_videos(self.args(), self.context())
        self.assertEqual([item['state'] for item in plan['entries']],
                         [matcher.AMBIGUOUS, matcher.NO_FRAME, matcher.READY])
        result = self.move(plan, plan['entries'])
        self.assertEqual(len(result['paths']), 1)
        self.assertTrue((self.source/'ambiguous.mp4').is_file())
        self.assertTrue((self.source/'broken.mp4').is_file())

    def test_changed_video_and_replaced_destination_are_not_moved(self):
        source = self.video('first')
        self.fake_matching(lambda *_: .4)
        plan = matcher.preview_task_videos(self.args([self.a]), self.context())
        source.write_bytes(b'replaced after preview')
        result = self.move(plan, plan['entries'])
        self.assertEqual(result['paths'], [])
        self.assertIn('预览后已变化', result['updates'][0]['detail'])
        plan = matcher.preview_task_videos(self.args([self.a]), self.context())
        target = Path(self.a['target_dir'])
        target.rename(target.with_name('旧任务目录'))
        target.mkdir()
        result = self.move(plan, plan['entries'])
        self.assertEqual(result['paths'], [])
        self.assertIn('目标任务目录已变化', result['updates'][0]['detail'])
        self.assertEqual(source.read_bytes(), b'replaced after preview')

    def test_explicit_local_files_do_not_scan_station_and_already_sorted_files_stay(self):
        already = Path(self.a['target_dir']) / 'already.mp4'
        already.write_bytes(b'keep')
        only = self.video('only')
        unselected = self.video('unselected')
        self.fake_matching(lambda *_: .3)
        plan = matcher.preview_task_videos(self.args([self.a], [str(already), str(only)]), self.context())
        self.assertEqual([item['state'] for item in plan['entries']], [matcher.IN_PROJECT, matcher.READY])
        self.move(plan, plan['entries'])
        self.assertTrue(already.exists())
        self.assertTrue(unselected.exists())
        self.assertFalse(only.exists())

    def test_missing_reference_folder_does_not_prevent_other_tasks(self):
        self.video('first')
        self.fake_matching(lambda *_: .4)
        (Path(self.b['target_dir'])/'参考图'/'B.png').unlink()
        plan = matcher.preview_task_videos(self.args(), self.context())
        self.assertEqual(len(plan['warnings']), 1)
        self.assertEqual(plan['entries'][0]['target']['task_id'], 'A')

    def test_stop_leaves_unprocessed_video_and_reports_completed_move(self):
        first, second = self.video('first'), self.video('second')
        self.fake_matching(lambda *_: .5)
        plan = matcher.preview_task_videos(self.args([self.a]), self.context())
        stop = threading.Event()

        def progress(text, _percent):
            if text.startswith('移动 2/2'):
                stop.set()

        result = matcher.move_task_videos(plan, TaskRunContext(stop, progress, lambda *_: None))
        self.assertEqual(len(result['paths']), 1)
        self.assertFalse(first.exists())
        self.assertTrue(second.exists())
        self.assertIn('已停止', result['summary'])

    def test_real_orb_decodes_video_and_matches_with_non_ascii_path(self):
        import cv2
        import numpy as np
        image = np.random.default_rng(5).integers(32, 255, (240, 320, 3), dtype=np.uint8)
        other = np.random.default_rng(70).integers(32, 255, (240, 320, 3), dtype=np.uint8)
        for task, picture in ((self.a, image), (self.b, other)):
            ok, data = cv2.imencode('.png', picture)
            self.assertTrue(ok)
            (Path(task['target_dir'])/'参考图'/f"{task['task_id']}.png").write_bytes(data.tobytes())
        # Encode in an ASCII basename to avoid limitations of a particular video writer.
        film = self.folder / 'sample.avi'
        writer = cv2.VideoWriter(str(film), cv2.VideoWriter_fourcc(*'MJPG'), 12, (320, 240))
        self.assertTrue(writer.isOpened(), 'OpenCV MJPEG encoder unavailable in this runtime')
        try:
            for _ in range(9):
                writer.write(image)
        finally:
            writer.release()
        named = self.source / '待归类样例.avi'
        film.rename(named)
        copied = self.source / '重复下载样例.avi'
        copied.write_bytes(named.read_bytes())
        result = matcher.preview_task_videos(self.args(), self.context())
        self.assertEqual(result['entries'][0]['state'], matcher.READY)
        self.assertEqual(result['entries'][0]['target']['task_id'], 'A')
        self.assertEqual(result['entries'][1]['state'], matcher.DUPLICATE_BATCH)
        self.assertTrue(named.is_file())
        self.assertTrue(copied.is_file())


class Window(QtWidgets.QWidget):
    def __init__(self, project, station, targets):
        super().__init__()
        self.loaded_project_dir = project
        self.station = station
        self.targets = targets
        self.config = {'video_sorting_station_path': str(station), 'video_match_ratio_threshold': .035}
        self.config_updates = []

    def load_config(self):
        return dict(self.config)

    def saveCurrentConfig(self, *, config_updates, expected_config):
        assert expected_config == self.config
        self.config_updates.append(dict(config_updates))
        self.config.update(config_updates)
        return True

    def appendLog(self, *_args, **_kwargs): pass

    def taskTargetsForRows(self, rows, require_loaded=True):
        assert require_loaded
        return [{**self.targets[i], 'task': SimpleNamespace(**self.targets[i])} for i in rows]


class SorterTaskMenuTests(Fixture, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def wait(self, dialog):
        deadline = time.monotonic() + 6
        while dialog.busy and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(.005)
        self.assertFalse(dialog.busy)

    def test_right_click_confirms_only_that_low_score_row(self):
        source = self.video('low')
        other = self.video('other')
        self.fake_matching(lambda _image, _video: .02)
        with patch('model.AppDataStorage._APPLICATION_STORAGE', ApplicationStorage(self.folder/'state')):
            parent = Window(self.project, self.source, [self.a])
            host = PluginHost(parent)
            plugin = host.install(VideoSorterPlugin())
            self.addCleanup(self.clean, parent, host, plugin)
            dialog = host.invoke('video_sorter.sort_into_selected_tasks', [0])
            dialog.set_files([str(source), str(other)])
            dialog.scan()
            self.wait(dialog)
            self.assertFalse(dialog.move_button.isEnabled())
            dialog.show()
            self.app.processEvents()
            index = dialog.model.index(0, 1)
            pos = dialog.table.visualRect(index).center()
            real_menu = QtWidgets.QMenu
            def choose(parent):
                menu = real_menu(parent)
                wrapper = Mock(wraps=menu)
                wrapper.exec.side_effect = lambda _position: next(
                    action for action in menu.actions() if action.text() == '确认匹配并移动…')
                return wrapper
            with (patch.object(QtWidgets, 'QMenu', side_effect=choose),
                  patch.object(QtWidgets.QMessageBox, 'question', return_value=QtWidgets.QMessageBox.StandardButton.No)):
                dialog.open_table_menu(pos)
            self.assertTrue(source.exists())
            with (patch.object(QtWidgets, 'QMenu', side_effect=choose),
                  patch.object(QtWidgets.QMessageBox, 'question', return_value=QtWidgets.QMessageBox.StandardButton.Yes)):
                dialog.open_table_menu(pos)
            self.wait(dialog)
            self.assertEqual(dialog.model.entries[0]['state'], matcher.MOVED)
            self.assertTrue(other.exists())
            self.assertFalse(source.exists())

    def test_right_click_can_move_to_second_candidate_without_touching_other_rows(self):
        source = self.video('similar')
        other = self.video('other')
        self.fake_matching(lambda image, _video: .21 if image == 'A' else .20)
        with patch('model.AppDataStorage._APPLICATION_STORAGE', ApplicationStorage(self.folder/'state')):
            parent = Window(self.project, self.source, [self.a, self.b])
            host = PluginHost(parent)
            plugin = host.install(VideoSorterPlugin())
            self.addCleanup(self.clean, parent, host, plugin)
            dialog = host.invoke('video_sorter.sort_into_selected_tasks', [0, 1])
            dialog.set_files([str(source), str(other)])
            dialog.scan()
            self.wait(dialog)
            self.assertFalse(dialog.move_button.isEnabled())
            dialog.show()
            self.app.processEvents()
            pos = dialog.table.visualRect(dialog.model.index(0, 1)).center()
            real_menu = QtWidgets.QMenu

            def choose(parent):
                menu = real_menu(parent)
                wrapper = Mock(wraps=menu)
                def choose_second(_position):
                    submenu = next(action.menu() for action in menu.actions()
                                   if action.text() == '选择目标任务并移动')
                    self.assertEqual([action.text() for action in submenu.actions()],
                                     ['21.0% · A', '20.0% · B'])
                    return submenu.actions()[1]
                wrapper.exec.side_effect = choose_second
                return wrapper

            with (patch.object(QtWidgets, 'QMenu', side_effect=choose),
                  patch.object(QtWidgets.QMessageBox, 'question', return_value=QtWidgets.QMessageBox.StandardButton.No)):
                dialog.open_table_menu(pos)
            self.assertTrue(source.exists())
            with (patch.object(QtWidgets, 'QMenu', side_effect=choose),
                  patch.object(QtWidgets.QMessageBox, 'question', return_value=QtWidgets.QMessageBox.StandardButton.Yes)):
                dialog.open_table_menu(pos)
            self.wait(dialog)
            self.assertEqual(dialog.model.entries[0]['state'], matcher.MOVED)
            self.assertEqual(dialog.model.entries[0]['target']['task_id'], 'B')
            self.assertFalse(source.exists())
            self.assertTrue(other.exists())
            self.assertFalse((Path(self.a['target_dir']) / source.name).exists())
            self.assertTrue((Path(self.b['target_dir']) / source.name).is_file())

    def test_registered_menu_uses_selected_rows_runs_in_background_and_retains_review(self):
        source = self.video('first')
        unused = self.video('ignored-in-station')
        repeat = self.source / 'rename (2).mp4'
        repeat.write_bytes(source.read_bytes())
        simulated, trash = self.simulated_recycle_bin()
        self.fake_matching(lambda image, video: .6 if image == 'A' else .8)
        fixture_storage = patch('model.AppDataStorage._APPLICATION_STORAGE', ApplicationStorage(self.folder/'state'))
        fixture_storage.start()
        self.addCleanup(fixture_storage.stop)
        parent = Window(self.project, self.source, [self.a, self.b])
        host = PluginHost(parent)
        plugin = host.install(VideoSorterPlugin())
        self.addCleanup(self.clean, parent, host, plugin)
        menu = QtWidgets.QMenu(parent)
        actions = {action.property('plugin_command_id'): action
                   for action in host.populate_task_context_menu(menu, [0])}
        action = actions['video_sorter.sort_into_selected_tasks']
        self.assertTrue(actions['video_sorter.watch_task_sorting'].isEnabled())
        self.assertFalse(actions['video_sorter.stop_task_sort_watch'].isEnabled())
        choice = Mock()
        choice.exec.return_value = QtWidgets.QDialog.DialogCode.Accepted
        choice.source.text.return_value = str(self.source)
        choice.persist.isChecked.return_value = False
        with (patch('app_plugins.builtin.video_sorter.watch_ui.SortWatchDialog', return_value=choice),
              patch.object(plugin, 'start_watch') as start_watch):
            actions['video_sorter.watch_task_sorting'].trigger()
        project, targets, source_dir, threshold = start_watch.call_args.args
        self.assertEqual((project, source_dir, threshold), (self.project, str(self.source), .035))
        self.assertEqual([target['task_id'] for target in targets], ['A'])
        self.assertFalse(start_watch.call_args.kwargs['persist'])
        self.assertEqual(menu.actions()[0].text(), '分拣视频')
        with patch.object(QtWidgets.QMessageBox, 'critical') as critical:
            action.trigger()
        critical.assert_not_called()
        dialog = plugin.task_dialog
        self.assertEqual([t['task_id'] for t in dialog.targets], ['A'])
        self.assertEqual(dialog.source.text(), str(self.source))
        self.assertEqual(dialog.threshold.value(), 3.5)
        self.assertFalse(dialog.move_button.isEnabled())
        mime = QtCore.QMimeData()
        mime.setUrls([QtCore.QUrl.fromLocalFile(str(path)) for path in (source, repeat)])
        point = QtCore.QPoint(5, 5)
        actions = QtCore.Qt.DropAction.MoveAction | QtCore.Qt.DropAction.CopyAction
        enter = QtGui.QDragEnterEvent(point, actions, mime, QtCore.Qt.MouseButton.LeftButton,
                                      QtCore.Qt.KeyboardModifier.NoModifier)
        QtWidgets.QApplication.sendEvent(dialog, enter)
        self.assertTrue(enter.isAccepted())
        drop = QtGui.QDropEvent(QtCore.QPointF(point), actions, mime, QtCore.Qt.MouseButton.LeftButton,
                                QtCore.Qt.KeyboardModifier.NoModifier)
        QtWidgets.QApplication.sendEvent(dialog, drop)
        self.assertTrue(drop.isAccepted())
        self.assertEqual(drop.dropAction(), QtCore.Qt.DropAction.CopyAction)
        self.assertTrue(source.exists(), 'drop only queues the input, it must not move it')
        dialog.preview_button.click()
        self.assertTrue(dialog.busy)
        dialog.close()
        self.wait(dialog)
        self.assertTrue(source.is_file())
        self.assertIs(host.invoke('video_sorter.sort_into_selected_tasks', [0]), dialog)
        self.assertEqual(dialog.model.rowCount(), 2)
        self.assertEqual(dialog.model.entries[0]['target']['task_id'], 'A')
        self.assertEqual(dialog.model.entries[1]['state'], matcher.DUPLICATE_BATCH)
        simulated.assert_not_called()
        self.assertEqual(dialog.model.checked, {0, 1})
        dialog.model.set_checked([0, 1], False)
        self.assertFalse(dialog.move_button.isEnabled())
        dialog.model.set_checked([0, 1], True)
        dialog.move_button.click()
        self.wait(dialog)
        self.assertEqual(dialog.model.entries[0]['state'], matcher.MOVED)
        self.assertEqual(dialog.model.entries[1]['state'], matcher.RECYCLED)
        self.assertFalse(source.exists())
        self.assertTrue(unused.exists())
        self.assertFalse(repeat.exists())
        self.assertEqual((trash/repeat.name).read_bytes(), b'first')
        self.assertTrue((Path(self.a['target_dir'])/source.name).exists())
        self.assertFalse((Path(self.b['target_dir'])/source.name).exists())
        another = self.source/'downloaded-once-more.mp4'
        another.write_bytes(b'first')
        dialog.set_files([str(another)])
        dialog.preview_button.click()
        self.wait(dialog)
        self.assertEqual(dialog.model.entries[0]['state'], matcher.DUPLICATE_TARGET)
        self.assertTrue(another.exists())
        self.assertTrue(dialog.move_button.isEnabled(), 'a duplicate-only batch must still be executable')
        dialog.move_button.click()
        self.wait(dialog)
        self.assertFalse(another.exists())
        self.assertEqual((trash/another.name).read_bytes(), b'first')

    def test_right_click_source_is_shared_across_tasks_and_both_windows(self):
        fixture_storage = patch('model.AppDataStorage._APPLICATION_STORAGE', ApplicationStorage(self.folder/'state'))
        fixture_storage.start()
        self.addCleanup(fixture_storage.stop)
        parent = Window(self.project, self.source, [self.a, self.b])
        host = PluginHost(parent)
        plugin = host.install(VideoSorterPlugin())
        self.addCleanup(self.clean, parent, host, plugin)
        one = plugin.open_for_tasks([0])
        target = self.folder/'常用分拣站'
        target.mkdir()
        with patch.object(QtWidgets.QFileDialog, 'getExistingDirectory', return_value=str(target)):
            one.choose_folder()
        self.assertEqual(parent.config_updates, [{'video_sorting_station_path': str(target)}])
        self.assertEqual(parent.config['video_match_ratio_threshold'], .035)
        self.assertEqual(plugin.open_dialog().source.text(), str(target))
        two = plugin.open_for_tasks([1])
        self.assertIs(one, two)
        self.assertEqual(two.source.text(), str(target))
        drop = self.video('standalone')
        two.set_files([str(drop)])
        self.assertEqual(len(parent.config_updates), 1)
        parent.config['video_sorting_station_path'] = str(self.source)  # other settings view saved
        self.assertIs(plugin.open_for_tasks([1]), two)
        self.assertEqual(two.source.text(), str(self.source))
        self.assertEqual(two.files, (str(drop),))

    def test_right_click_stop_exits_reference_scan_and_reenables_preview(self):
        source = self.video('stop-fixture')
        self.fake_matching(lambda *_: .6)
        fixture_storage = patch('model.AppDataStorage._APPLICATION_STORAGE', ApplicationStorage(self.folder/'state'))
        fixture_storage.start()
        self.addCleanup(fixture_storage.stop)
        parent = Window(self.project, self.source, [self.a, self.b])
        host = PluginHost(parent)
        plugin = host.install(VideoSorterPlugin())
        self.addCleanup(self.clean, parent, host, plugin)
        entered, release = threading.Event(), threading.Event()

        def slow_read(_path):
            entered.set()
            if not release.wait(5):
                raise RuntimeError('test did not release the read')
            return None

        def spin_until(condition):
            deadline = time.monotonic() + 5
            while not condition() and time.monotonic() < deadline:
                self.app.processEvents()
                time.sleep(.005)
            self.assertTrue(condition())

        with patch('model.VideoHelper.cv_imread', side_effect=slow_read) as image:
            legacy = plugin.open_dialog()
            thread = plugin.assignVideo()
            self.assertIsNotNone(thread)
            try:
                spin_until(entered.is_set)
                task = plugin.open_for_tasks([0])
                self.assertTrue(task.legacy_stop_button.isVisible())
                self.assertFalse(task.preview_button.isEnabled())
                task.legacy_stop_button.click()
                self.assertIn('正在停止', task.legacy_notice.text())
                self.assertIn('扫描任务参考图', task.legacy_notice.text())
                self.assertFalse(task.legacy_stop_button.isEnabled())
                self.assertFalse(legacy.run_button.isEnabled())
                task.scan()
                self.assertFalse(task.busy)
            finally:
                release.set()
                spin_until(lambda: plugin.assign_video_thread is None)
            image.assert_called_once()
            self.assertTrue(source.is_file(), 'canceling reference scan must not move or recycle inputs')
            self.assertFalse(task.legacy_notice.isVisible())
            self.assertTrue(task.preview_button.isEnabled())
            self.assertTrue(legacy.run_button.isEnabled())
            task.preview_button.click()
            self.wait(task)
            self.assertEqual(task.model.entries[0]['state'], matcher.READY)
            self.assertTrue(source.is_file())

    def clean(self, parent, host, plugin):
        if plugin.task_dialog is not None and plugin.task_dialog.busy:
            plugin.task_dialog.cancel()
            self.wait(plugin.task_dialog)
        plugin.stop()
        host.background_tasks.shutdown()
        parent.deleteLater()
        self.app.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
