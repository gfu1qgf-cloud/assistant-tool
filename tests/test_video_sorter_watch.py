from copy import deepcopy
from pathlib import Path
import time
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from qt_compat import QtCore, QtWidgets
from app_plugins.builtin.video_sorter.plugin import VideoSorterPlugin
from app_plugins.builtin.video_sorter import watch
from model.TaskFileDrop import local_file_stamp
from model.TaskResultFileGuard import FileStillWritingError
from tests.test_video_sorter_task_menu import Fixture


class WatchTests(Fixture, unittest.TestCase):
    def plan(self, *targets):
        return watch.make_plan(self.source, self.project, targets or (self.a, self.b), .03)

    def candidates(self, *files):
        return {path: local_file_stamp(path) for path in files}

    def test_requires_new_arrival_and_stable_length_and_remembers_rejected_file(self):
        old = self.video('old')
        arrivals = watch.Arrivals(self.candidates(old))
        new = self.video('new')
        window = watch.SETTLE_SECONDS
        self.assertEqual(arrivals.ready(self.candidates(old, new), 100), {})
        self.assertEqual(arrivals.ready(self.candidates(old, new), 100 + window / 2), {})
        new.write_bytes(b'still writing')
        old.write_bytes(b'already present and growing')
        self.assertEqual(arrivals.ready(self.candidates(old, new), 100 + window), {})
        ready = arrivals.ready(self.candidates(old, new), 100 + 2 * window)
        self.assertEqual(list(ready), [new])
        arrivals.mark_handled(ready)
        self.assertEqual(arrivals.ready(self.candidates(old, new), 100 + 3 * window), {})

    def test_batch_moves_only_clear_new_files_never_recycles_duplicates(self):
        clear, ambiguous, low, duplicate = (self.video(name) for name in
                                             ('clear', 'ambiguous', 'low', 'duplicate'))
        dest = Path(self.a['target_dir'])
        keeper = dest / 'already.mp4'
        keeper.write_bytes(duplicate.read_bytes())
        def score(image, video):
            if video == 'ambiguous':
                return .6
            if video == 'low':
                return .01
            return .8 if image == 'A' else .05
        self.fake_matching(score)
        with (patch.object(watch, 'check_file_ready'),
              patch('app_plugins.builtin.video_sorter.duplicates._send_to_trash') as trash):
            handled, summary = watch.sort_arrivals(
                self.plan(), self.candidates(clear, ambiguous, low, duplicate), self.context())
        trash.assert_not_called()
        self.assertEqual(len(handled), 4)
        self.assertIn('自动移动 1 个，原位保留 3 个', summary)
        self.assertEqual((dest / clear.name).read_bytes(), b'clear')
        self.assertFalse(clear.exists())
        self.assertTrue(all(path.exists() for path in (ambiguous, low, duplicate, keeper)))

    def test_locked_source_is_retried_and_is_rechecked_before_move(self):
        source = self.video('writer')
        self.fake_matching(lambda *_: .9)
        with patch.object(watch, 'check_file_ready', side_effect=FileStillWritingError('writing')):
            handled, _ = watch.sort_arrivals(self.plan(self.a), self.candidates(source), self.context())
        self.assertEqual(handled, ())
        with patch.object(watch, 'check_file_ready', side_effect=(None, FileStillWritingError('writing again'))):
            handled, summary = watch.sort_arrivals(self.plan(self.a), self.candidates(source), self.context())
        self.assertIn('原位保留 1 个', summary)
        self.assertTrue(source.exists())
        self.assertFalse((Path(self.a['target_dir']) / source.name).exists())

    def test_no_matching_to_a_replaced_target_and_refuse_overlapping_source(self):
        with self.assertRaisesRegex(ValueError, '不能互相包含'):
            watch.make_plan(self.project, self.project, (self.a,), .03)
        plan = self.plan(self.a)
        target = Path(self.a['target_dir'])
        target.rename(target.with_name('moved-aside'))
        target.mkdir()
        with self.assertRaisesRegex(ValueError, '已被更换'):
            watch.verify_plan(plan)


class WatchLifecycleTests(Fixture, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def wait_for(self, predicate):
        until = time.monotonic() + 4
        while time.monotonic() < until:
            self.app.processEvents()
            if predicate():
                return
            time.sleep(.005)
        self.assertTrue(predicate())

    def test_real_worker_ignores_existing_and_stops_when_idle(self):
        old = self.video('already-there')
        self.fake_matching(lambda *_: .9)
        plan = watch.make_plan(self.source, self.project, (self.a,), .03)
        lock = threading.Lock()
        thread = watch.SortWatchThread(plan, lock)
        events = []
        thread.notice.connect(events.append)
        with (patch.object(watch, 'POLL_SECONDS', .015), patch.object(watch, 'SETTLE_SECONDS', .06),
              patch.object(watch, 'check_file_ready')):
            thread.start()
            try:
                self.wait_for(lambda: any('已就绪' in message for message in events))
                lock.acquire()
                try:
                    new = self.video('just-downloaded')
                    until = time.monotonic() + .12
                    while time.monotonic() < until:
                        self.app.processEvents()
                        time.sleep(.005)
                    self.assertTrue(new.exists())
                finally:
                    lock.release()
                target = Path(self.a['target_dir']) / new.name
                # Wait for the operation lock to be released, not merely the
                # destination directory entry (Windows rename can still be open).
                def move_finished():
                    if not target.is_file() or not lock.acquire(blocking=False):
                        return False
                    lock.release()
                    return not new.exists()
                self.wait_for(move_finished)
                self.assertEqual(target.read_bytes(), b'just-downloaded')
                self.assertFalse(new.exists())
                self.assertTrue(old.exists())
            finally:
                thread.requestInterruption()
                self.assertTrue(thread.wait(1200))

    def test_session_only_default_persisted_restore_and_explicit_stop(self):
        saved = {}
        def patch_config(updates, *, expected):
            self.assertEqual(expected, saved)
            saved.update(deepcopy(updates))
            return True
        context = SimpleNamespace(load_config=lambda: deepcopy(saved), patch_config=Mock(side_effect=patch_config))
        plugin = VideoSorterPlugin()
        plugin.context = context
        with patch.object(plugin, '_launch_watch') as launch:
            plugin.start_watch(self.project, (self.a,), self.source, .03)
            context.patch_config.assert_not_called()
            plugin.start_watch(self.project, (self.a,), self.source, .03, persist=True)
            plan = deepcopy(saved[watch.WATCH_KEY])
            self.assertEqual(plan['targets'][0]['task_id'], 'A')
            moved_date = self.folder / 'another-project'
            plugin.context.current_project_directory = Mock(return_value=moved_date)
            self.assertTrue(plugin.stop())
            self.assertEqual(saved[watch.WATCH_KEY], plan)
            plugin.start()
            launch.assert_called_with(plan)
            with patch.object(plugin, '_watch_notice'):
                self.assertTrue(plugin.cancel_watch())
            self.assertIsNone(saved[watch.WATCH_KEY])
