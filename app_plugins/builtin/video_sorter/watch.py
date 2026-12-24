"""Monitor one local inbox; match only complete arrivals, never recycle files."""

import math
import os
import threading
import time
from pathlib import Path

from qt_compat import QtCore
from model.BackgroundTasks import BackgroundTaskCanceled, TaskRunContext
from model.TaskFileDrop import local_file_stamp
from model.TaskResultFileGuard import check_file_ready
from . import task_matching as matching


WATCH_KEY = 'video_sorter_watch'
POLL_SECONDS = 1.0
SETTLE_SECONDS = 3.0
BATCH_LIMIT = 12


def make_plan(source, project, targets, threshold):
    source, project = matching._directory(source), matching._directory(project)
    if source.is_relative_to(project) or project.is_relative_to(source):
        raise ValueError('监视目录必须与任务项目分开，不能互相包含。')
    threshold = float(threshold)
    if not math.isfinite(threshold) or not 0 <= threshold <= 1:
        raise ValueError('最低匹配度无效。')
    pinned = []
    seen = set()
    for target in targets:
        try:
            folder = matching._task_directory(project, target)
        except (OSError, ValueError) as error:
            raise ValueError(f"任务 {target['task_id']} 的目录不可用，请先准备参考图所在的任务目录。") from error
        if folder not in seen:
            seen.add(folder)
            pinned.append({**target, 'target_dir': str(folder),
                           'folder_stamp': list(matching._directory_stamp(folder))})
    if not pinned:
        raise ValueError('请先选择至少一个有效的任务。')
    return {'version': 1, 'source': str(source), 'project': str(project), 'targets': pinned,
            'threshold': threshold, 'source_stamp': list(matching._directory_stamp(source)),
            'project_stamp': list(matching._directory_stamp(project))}


def verify_plan(plan):
    if plan['version'] != 1:
        raise ValueError('不支持此监视配置，请重新建立监视。')
    actual = make_plan(plan['source'], plan['project'], plan['targets'], plan['threshold'])
    if any(actual[key] != plan[key] for key in ('source_stamp', 'project_stamp', 'targets')):
        raise ValueError('来源或任务目录已被更换；为避免分错，请重新建立监视。')


def inbox_snapshot(source, check):
    """Scan only the chosen directory; no links or unrelated recursive I/O."""
    files = {}
    with os.scandir(source) as entries:
        for index, entry in enumerate(entries):
            if index % 64 == 0:
                check()
            if Path(entry.name).suffix.casefold() not in matching.VIDEO_TYPES:
                continue
            try:
                if entry.is_file(follow_symlinks=False):
                    path = Path(entry.path)
                    files[path] = local_file_stamp(path)
            except FileNotFoundError:
                continue
            except (OSError, ValueError):
                # Keep an observation if metadata became temporarily unavailable.
                files[Path(entry.path)] = None
    return files


class Arrivals:
    """Only new file versions are eligible; a rejected version is never spammed."""

    def __init__(self, initial):
        self.entries = {path: (stamp, 0.0, True, True) for path, stamp in initial.items()}

    def ready(self, files, now):
        observed = {}
        ready = {}
        for path, stamp in files.items():
            before = self.entries.get(path)
            if stamp is None:
                if before is not None:
                    observed[path] = before
                continue
            if before and before[0] == stamp:
                observed[path] = before
            elif before and before[3] and (before[0] is None or before[0][:2] == stamp[:2]):
                # A pre-existing file growing in place is still not an arrival.
                observed[path] = (stamp, now, True, True)
            else:
                observed[path] = (stamp, now, False, False)
            _, since, handled, _baseline = observed[path]
            if not handled and now - since >= SETTLE_SECONDS and stamp[2] > 0:
                ready[path] = stamp
        self.entries = observed
        return ready

    def mark_handled(self, paths):
        for path in paths:
            stamp, since, _handled, baseline = self.entries[path]
            self.entries[path] = (stamp, since, True, baseline)


def sort_arrivals(plan, candidates, context):
    """Report ambiguous, low-confidence, duplicate and failed files, never move them."""
    verify_plan(plan)
    source = Path(plan['source'])
    eligible = {}
    for path, stamp in candidates.items():
        context.check_canceled()
        if path.parent != source:
            continue
        try:
            check_file_ready(path)
            if local_file_stamp(path) == stamp:
                eligible[path] = stamp
        except (OSError, ValueError):
            continue  # A writer can finish later; don't mark the file handled.
        if len(eligible) >= BATCH_LIMIT:
            break
    if not eligible:
        return (), ''
    preview = matching.preview_task_videos({
        'project': plan['project'], 'targets': plan['targets'], 'threshold': plan['threshold'],
        'source_dir': plan['source'], 'files': [str(path) for path in eligible],
    }, context)
    context.check_canceled()
    if preview['warnings']:
        return eligible, f'保留 {len(eligible)} 个：' + '；'.join(preview['warnings'][:3]) + '。'

    def verify_file(path):
        context.check_canceled()
        verify_plan(plan)
        check_file_ready(path)
        if local_file_stamp(path) != eligible[path]:
            raise ValueError('文件在监视匹配期间发生变化，保留原件。')

    approved = [entry for entry in preview['entries'] if entry['state'] == matching.READY
                and tuple(entry['source_stamp']) == eligible.get(Path(entry['source']))]
    outcome = matching.move_task_videos({**preview, 'entries': approved, 'recycle_duplicates': False},
                                      context, watch_verify=verify_file) if approved else {'updates': []}
    moved = sum(entry['state'] == matching.MOVED for entry in outcome['updates'])
    kept = len(eligible) - moved
    detail = [f"{Path(entry['source']).name}：{entry['state']}" for entry in
              (*preview['entries'], *outcome['updates']) if entry['state'] != matching.READY
              and entry['state'] != matching.MOVED]
    summary = f'自动移动 {moved} 个，原位保留 {kept} 个。'
    if detail:
        summary += ' ' + '；'.join(detail[:5])
    return eligible, summary


class SortWatchThread(QtCore.QThread):
    notice = QtCore.pyqtSignal(str)

    def __init__(self, plan, operation_lock, parent=None):
        super().__init__(parent)
        self.plan = plan
        self.operation_lock = operation_lock
        self.stopping = threading.Event()

    def requestInterruption(self):
        self.stopping.set()

    def run(self):
        source = Path(self.plan['source'])
        context = TaskRunContext(self.stopping, lambda *_: None, self.notice.emit)
        try:
            verify_plan(self.plan)
            arrivals = Arrivals(inbox_snapshot(source, context.check_canceled))
            self.notice.emit(f'监视已就绪：{source}，只处理新视频。')
            while not self.stopping.wait(POLL_SECONDS):
                context.check_canceled()
                if matching._directory_stamp(matching._directory(source)) != tuple(self.plan['source_stamp']):
                    raise ValueError('监视来源已被替换。')
                ready = arrivals.ready(inbox_snapshot(source, context.check_canceled), time.monotonic())
                if not ready or not self.operation_lock.acquire(blocking=False):
                    continue
                try:
                    handled, message = sort_arrivals(self.plan, ready, context)
                    arrivals.mark_handled(handled)
                    if message:
                        self.notice.emit(message)
                finally:
                    self.operation_lock.release()
        except BackgroundTaskCanceled:
            pass
        except Exception as error:
            self.notice.emit(f'监视已停止：{error}；剩余原件保留。')
