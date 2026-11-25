"""Preparation lanes keep each export's setup and cleanup on the same thread.

Only one task at a time may reach the coordinator's resource reservation.
Once assigned, a task can continue preparing while the next gets its inputs.
"""
from concurrent.futures import Future, ThreadPoolExecutor, FIRST_COMPLETED, wait
from contextlib import ExitStack
from contextvars import ContextVar, copy_context

from .render_progress import bind, stage

_ENCODING_WORKERS = ContextVar('batch_video_encoding_workers', default=1)


def current_encoding_workers():
    return _ENCODING_WORKERS.get()


class PreparationWorker:
    def __init__(self, preparer, directory, progress, message, effects, binding, music=None, *, lanes=1, encoding_workers=1):
        self.preparer, self.directory, self.progress = preparer, directory, progress
        self.message, self.effects, self.binding = message, effects, binding
        self.music = music
        self.encoding_workers = encoding_workers
        self.lanes = [ThreadPoolExecutor(max_workers=1, thread_name_prefix=f'TextVideoPrepare-{index+1}')
                      for index in range(lanes)]
        self.pending = None
        self.assigned = []
        self.cleanups = []

    def __enter__(self):
        return self

    @property
    def count(self):
        return len(self.assigned) + int(self.pending is not None)

    def can_start(self):
        return self.pending is None and len(self.assigned) < len(self.lanes)

    def start(self, index, job, state, token, *, ahead=False):
        if not self.can_start():
            raise RuntimeError('上一条准备任务尚未回收。')
        in_use = {entry['lane'] for entry in self.assigned}
        lane = next(value for value in self.lanes if value not in in_use)
        entry = dict(index=index, job_id=job['id'], token=token, lane=lane)
        reserve = None
        if len(self.lanes) > 1:
            checkpoint, reply = Future(), Future()
            entry.update(checkpoint=checkpoint, reply=reply)

            def reserve(assignment):
                from .engine import Cancelled
                checkpoint.set_result(assignment)
                while not token.is_set():
                    wait((reply,), timeout=.1)
                    if reply.done():
                        return reply.result()
                raise Cancelled('已取消等待素材分配。')

        context = copy_context()
        context.run(_ENCODING_WORKERS.set, self.encoding_workers)
        entry['future'] = lane.submit(context.run, self.prepare, job, state, token, ahead, reserve)
        self.pending = entry

    def prepare(self, job, state, token, ahead=False, reserve=None):
        scope = ExitStack()
        progress = bind(self.progress, job['id'])
        normal_stage=getattr(progress,'stage',None)
        if ahead and normal_stage is not None:progress.stage=lambda text:normal_stage('预准备 · '+text)
        report = lambda text: self.message(f'[{job["id"]}] {text}')
        try:
            if job.get('requires_title') and not str(job.get('title', '')).strip():
                raise ValueError('表格文案没有标题，请补上第一行标题后再生成。')
            if token.is_set():
                from .engine import Cancelled
                raise Cancelled('已取消准备。')
            stage(progress, '准备素材')
            effect = self.effects.fork(cancel=token, report=report) if self.effects is not None else None
            kwargs = {'node_effects': effect} if effect is not None else {}
            if reserve is not None:
                kwargs['reserve_assignment'] = reserve
            from model.ElevenLabsService import alignment_session
            from .music_preparation import music_session
            with alignment_session(self.binding), music_session(self.music):
                prepared = scope.enter_context(self.preparer(job, state, self.directory, token, progress, report, **kwargs))
            return {'prepared': prepared, 'scope': scope}
        except BaseException:
            scope.close()
            raise
        finally:
            if ahead and normal_stage is not None:progress.stage=normal_stage

    def awaiting_assignment(self):
        entry = self.pending
        return (entry is not None and 'checkpoint' in entry and entry['checkpoint'].done()
                and not entry['reply'].done())

    def confirm_assignment(self, reserved):
        entry, self.pending = self.pending, None
        entry['reserved'] = True
        self.assigned.append(entry)
        entry['reply'].set_result(reserved)

    def ready(self):
        if self.pending is not None and self.pending['future'].done():
            return self.pending
        return next((entry for entry in self.assigned if entry['future'].done()), None)

    def result(self, entry=None):
        entry = self.pending if entry is None else entry
        if entry is self.pending:
            self.pending = None
        else:
            self.assigned.remove(entry)
        entry.update(entry['future'].result())
        return entry

    def cleanup(self, entry):
        from .preparation_budget import release
        release(entry)
        timing = getattr(self.progress, 'timing', None)
        if timing is not None and entry.get('job_id'):
            timing.pause(entry['job_id'])
        closing = entry['lane'].submit(entry['scope'].close)
        live = [closing]
        for future in self.cleanups:
            if future.done():
                future.result()
            else:
                live.append(future)
        self.cleanups = live

    def wait_for(self, future=None):
        futures = ([future] if future is not None else [])
        futures.extend(entry['future'] for entry in self.assigned)
        if self.pending is not None:
            futures.append(self.pending['future'])
            checkpoint = self.pending.get('checkpoint')
            if checkpoint is not None and not checkpoint.done():
                futures.append(checkpoint)
        if futures:
            wait(futures, timeout=.1, return_when=FIRST_COMPLETED)

    def discard(self):
        entries = self.assigned + ([self.pending] if self.pending is not None else [])
        self.assigned, self.pending = [], None
        for entry in entries:
            entry['token'].set()
        # Do not cancel the future: it must enter/leave its owned context itself.
        from .preparation_budget import release
        for entry in entries:
            try:
                value = entry['future'].result()
            except Exception:
                release(entry)
            else:
                self.cleanup({**entry, **value})
        return sorted((entry['index'], entry['job_id']) for entry in entries)

    def __exit__(self, *_args):
        try:
            self.discard()
            for future in self.cleanups:
                future.result()
        finally:
            for lane in self.lanes:
                lane.shutdown(wait=True)
