from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from app_plugins.builtin.video_sorter import duplicates, task_matching as matcher, worker
from model.ProtectedStorage import StorageUnavailable
from model.TaskFileDrop import local_file_stamp
from model.TaskResultFileGuard import FileStillWritingError
from tests.test_video_sorter_task_menu import Fixture


class RecoveryTests(Fixture, unittest.TestCase):
    def pair(self):
        source = self.video('gemini 回收样例 (26)')
        keeper = Path(self.a['target_dir']) / '任务成品.mp4'
        keeper.write_bytes(source.read_bytes())
        return source, keeper

    def test_recycle_failure_moves_verified_duplicate_and_does_not_scan_recovery_folder(self):
        source, keeper = self.pair()
        previous = source.parent / duplicates.RECOVERY_FOLDER / source.name
        previous.parent.mkdir()
        previous.write_bytes(b'do not overwrite')
        self.fake_matching(lambda *_: .9)
        plan = matcher.preview_task_videos(self.args([self.a]), self.context())
        fake = Mock()
        fake.moveToTrash.return_value = False
        fake.errorString.return_value = '未指定的错误'
        with patch.object(duplicates.QtCore, 'QFile', return_value=fake):
            result = self.move(plan, plan['entries'], cleanup=True)
        [item] = result['updates']
        self.assertEqual(item['state'], matcher.QUARANTINED)
        stored = Path(item['placed'])
        self.assertIn('可恢复', result['summary'])
        self.assertEqual(stored.parent, previous.parent)
        self.assertEqual(stored.read_bytes(), keeper.read_bytes())
        self.assertEqual(previous.read_bytes(), b'do not overwrite')
        self.assertFalse(source.exists())
        self.assertEqual(list(duplicates.media_files(self.source, duplicates.VIDEO_TYPES, lambda: None)), [])

    def test_output_remains_in_place_if_keeper_changes_after_os_error(self):
        source, keeper = self.pair()
        stamp = local_file_stamp(source)
        changed = False

        def os_recycle_failed(_source):
            nonlocal changed
            changed = True
            raise duplicates.RecycleUnavailable('未指定的错误')

        def observed_stamp(path):
            actual = local_file_stamp(path)
            # The real handle pins the keeper on Windows. Inject a changed
            # observation rather than deleting an intentionally opened file.
            return (*actual[:3], actual[3] + 1) if changed and path == keeper else actual

        with (patch.object(duplicates, '_send_to_trash', side_effect=os_recycle_failed),
              patch.object(duplicates, 'local_file_stamp', side_effect=observed_stamp)):
            with self.assertRaisesRegex(OSError, '未能暂存'):
                duplicates.recycle_duplicate(source, keeper, self.project, stamp, lambda: None)
        self.assertTrue(source.is_file())
        self.assertFalse((source.parent / duplicates.RECOVERY_FOLDER).exists())

    def test_occupied_source_is_preserved_and_protected_storage_stop_is_not_swallowed(self):
        source, keeper = self.pair()
        stamp = local_file_stamp(source)
        with patch.object(duplicates, '_send_to_trash', side_effect=duplicates.RecycleUnavailable('no bin')):
            with patch.object(duplicates, 'read_without_writer', side_effect=FileStillWritingError('writing')):
                with self.assertRaisesRegex(OSError, '未能暂存'):
                    duplicates.recycle_duplicate(source, keeper, self.project, stamp, lambda: None)
            with patch.object(duplicates, '_recoverable_move', side_effect=StorageUnavailable('卷已停止')):
                with self.assertRaises(StorageUnavailable):
                    duplicates.recycle_duplicate(source, keeper, self.project, stamp, lambda: None)
        self.assertEqual(source.read_bytes(), keeper.read_bytes())
        self.assertFalse((source.parent / duplicates.RECOVERY_FOLDER).exists())

    def test_whole_directory_sorter_does_not_reprocess_recovery_files(self):
        source, keeper = self.pair()
        classifier = Mock()
        classifier.get_features.return_value = (None, object())
        classifier.match.return_value = 1.0
        lines, counts = [], []
        with (patch.object(duplicates, '_send_to_trash', side_effect=duplicates.RecycleUnavailable('no bin')),
              patch.object(worker, 'FeatureMatcher', return_value=classifier) as probe):
            probe.scan_images_recursively.return_value = [{'desc': object(), 'folder': str(keeper.parent),
                                                          'name': 'reference.png'}]
            probe.get_video_frame_clean.return_value = object()
            for _ in range(2):
                task = worker.VideoAssignmentThread(self.project, self.source, recycle_duplicates=True)
                task.log.connect(lines.append)
                task.completed.connect(lambda moved, total: counts.append((moved, total)))
                task.run()
        self.assertEqual(counts, [(0, 1), (0, 0)])
        self.assertTrue(any('重复已暂存' in line for line in lines))
        self.assertEqual((self.source / duplicates.RECOVERY_FOLDER / source.name).read_bytes(),
                         keeper.read_bytes())
