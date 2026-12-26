"""Bounded encode pipeline with fixed native assignments and independent saves.

Native jobs reserve sources/music in order, then prepare and encode independently.
The coordinator alone saves and publishes. Node and paid alignment paths retain
their ordered preparation and reservation/replay contract.
"""
from collections import deque
from concurrent.futures import ThreadPoolExecutor, TimeoutError, wait
import copy
from pathlib import Path
import threading
import time
import traceback


class ExportToken:
    def __init__(self, parent):
        self.parent, self.local = parent, threading.Event()

    def is_set(self):
        return self.local.is_set() or bool(self.parent and self.parent.is_set())

    def set(self):
        self.local.set()


def pipeline_workers(settings, effects=None):
    workers = settings.get('export_workers', 1)
    if workers <= 1:
        return workers
    if effects is not None:
        # Failed reservation replay must not repeat paid AI calls or arbitrary code.
        kinds = {node['kind'] for graphs in effects.bundle['jobs'].values() for payload in graphs.values()
                 for node in payload['graph']['nodes']}
        if kinds & {'ai_model_client.request', 'core.python_code', 'core.lex'}:
            return 1
    return workers


def execute_parallel_batch(store, state, ids, cancel, progress, message, done, preparer,
                           *, node_effects=None, elevenlabs_binding=None):
    from .engine import Cancelled
    from .shared_music import SharedMusicChanged,KEY as SHARED_MUSIC,is_shared
    state = copy.deepcopy(state)
    speculative = copy.deepcopy(state)
    remaining = deque(enumerate(ids))
    pending = deque()
    outputs = {}
    from .export_destination import OutputNames
    output_names = OutputNames()
    completed = failed = 0
    paths, failures = [], []
    paths_by_id = {}
    error = ''
    workers = min(pipeline_workers(state['settings'], node_effects), max(1, len(ids)))
    started = time.monotonic()
    from .memory_pressure import ADMISSION,estimate
    from .media_errors import memory_failure
    from .render_progress import stage,bind
    prepare_memory=estimate(settings=state['settings'])
    from .preparation_budget import BUFFER,MAX_AHEAD,release as release_buffer
    # Paid alignment and node workflows retain their existing work boundary.
    read_ahead=node_effects is None and elevenlabs_binding is None
    prepare_workers = workers if read_ahead and getattr(preparer, 'supports_early_assignment', False) is True else 1
    pending_limit=workers+(MAX_AHEAD if read_ahead else 0)
    memory_waiting=False
    buffer_notified=False
    unclaimed_ticket=None
    memory_retries={}
    message(f'本批导出：本项目最多{workers}路最终编码；原生任务编码前固定分配、完成即保存，失败重试沿用原分配；节点轮换保留原安全顺序。')
    if read_ahead:
        message(f'本批最多{prepare_workers}路准备；素材按队列分配后并行处理，受可用内存及缓存盘预算限制。')

    def reserve_output(job_id, prepared):
        nonlocal state, speculative
        from .store import file_identity
        identity = file_identity(prepared.output)
        if identity in outputs and outputs[identity] != job_id:
            if getattr(prepared, 'overwrite', state['settings']['overwrite']):
                raise ValueError('本批次多个任务指向同一成品文件，已阻止覆盖；请检查任务文件名。')
            base = getattr(prepared, 'requested_output', None) or prepared.output
            prepared.output = output_names.choose(base, getattr(prepared, 'source_paths', ()))
            identity = file_identity(prepared.output)
        from .render_assignment import reserve
        state, reserved = reserve(store, state, job_id, prepared)
        output_names.claimed.add(identity)
        speculative = copy.deepcopy(state) if reserved else store.completion_state(speculative, job_id, prepared.output,
            prepared.music, prepared.sequence_plan)
        outputs[identity] = job_id

    def encode(entry):
        # A queued future starts only when an existing encoder thread is free.
        # Releasing the extra buffer never grants an extra encoding slot.
        release_buffer(entry)
        return entry['prepared'].encode()

    def fail(job_id, exc, prepared=None):
        nonlocal state, failed
        from .media_errors import describe
        detail = describe(exc)
        job = next(item for item in state['jobs'] if item['id'] == job_id)
        job.update(status='需处理', error=detail)
        from .render_timing import save_item_timing
        save_item_timing(state, job_id, progress, '需处理', getattr(prepared, 'duration', None))
        state = store.save(state, state['revision'])
        failed += 1
        failures.append(f"{Path(job['path']).name}：{detail}")
        progress(job_id, 100)
        done(job_id, '需处理')
        message(f"[{job_id}] 导出失败：{detail}\n{''.join(traceback.format_exception(type(exc), exc, exc.__traceback__))}")

    def drain(entries):
        for entry in entries:
            entry['token'].set()
            entry['future'].cancel()
        waiting = [entry['future'] for entry in entries]
        notified = time.monotonic()
        while waiting:
            _finished, running = wait(waiting, timeout=.1)
            waiting = list(running)
            if waiting and time.monotonic()-notified > 10:
                message('正在安全停止未提交的并发编码；不会强制终止Python线程。')
                notified = time.monotonic()
        for entry in entries:
            preparation.cleanup(entry)

    try:
        if len(ids) != len(set(ids)):
            raise ValueError('同一批次包含重复任务编号，未开始并发导出。')
        from .export_preparation import PreparationWorker
        from .music_preparation import MusicPreparationSession
        with MusicPreparationSession(cancel, workers) as music, \
                ThreadPoolExecutor(max_workers=workers, thread_name_prefix='TextVideoEncode') as executor, \
                PreparationWorker(preparer, store.directory, progress, message, node_effects, elevenlabs_binding,
                                  music, lanes=prepare_workers, encoding_workers=workers) as preparation:
            try:
                while (remaining or pending or preparation.count) and not cancel.is_set():
                    buffer_waiting=False
                    in_flight = len(pending) + preparation.count
                    if remaining and preparation.can_start() and in_flight < pending_limit:
                        ahead_ticket=None
                        if in_flight>=workers:
                            held_memory=max(prepare_memory,max((getattr(v['prepared'],'caption_memory_bytes',0) for v in pending),default=0))
                            anchor=getattr(pending[-1]['prepared'],'target',store.directory) if pending else store.directory
                            ahead_ticket,detail=BUFFER.request(held_memory,Path(anchor).parent)
                            unclaimed_ticket=ahead_ticket
                            buffer_waiting=ahead_ticket is None
                            if buffer_waiting and not buffer_notified:
                                stage(bind(progress,remaining[0][1]),'等待预准备资源')
                                message(detail);buffer_notified=True
                        ready,detail=(False,'') if buffer_waiting else ADMISSION.request(prepare_memory*(1+memory_retries.get(remaining[0][1],0)))
                        if ready:
                            if is_shared(speculative['settings'].get('music_pool_id')):
                                live=store.load()
                                state[SHARED_MUSIC]=copy.deepcopy(live[SHARED_MUSIC])
                                speculative[SHARED_MUSIC]=copy.deepcopy(live[SHARED_MUSIC])
                            memory_waiting=False
                            buffer_notified=False
                            index, job_id = remaining.popleft()
                            job = copy.deepcopy(next(item for item in speculative['jobs'] if item['id'] == job_id))
                            token = ExportToken(cancel)
                            progress(job_id, 0)
                            message(f"[{index+1}/{len(ids)}] 准备 {Path(job['path']).name}")
                            try:
                                preparation.start(index, job, copy.deepcopy(speculative), token,ahead=ahead_ticket is not None)
                                if ahead_ticket is not None:preparation.pending['ahead_ticket']=ahead_ticket
                                unclaimed_ticket=None
                            except BaseException:
                                if ahead_ticket is not None:ahead_ticket.release()
                                raise
                        elif not buffer_waiting:
                            if ahead_ticket is not None:ahead_ticket.release()
                            unclaimed_ticket=None
                            if not memory_waiting:
                                memory_waiting=True
                                waiting_id=remaining[0][1]
                                progress(waiting_id,0);stage(bind(progress,waiting_id),'等待内存释放')
                                message(detail)
                    if preparation.awaiting_assignment() and not cancel.is_set():
                        assigning = preparation.pending
                        reservation = assigning['checkpoint'].result()
                        try:
                            stage(bind(progress, assigning['job_id']), '固定素材分配')
                            reserve_output(assigning['job_id'], reservation)
                        except Exception as exc:
                            assigning['reply'].set_exception(exc)
                        else:
                            preparation.confirm_assignment(reservation)
                    preparing = preparation.ready()
                    if preparing is not None:
                        job_id, index, token = preparing['job_id'], preparing['index'], preparing['token']
                        entry = None
                        try:
                            entry = preparation.result(preparing)
                            prepared = entry['prepared']
                            if not entry.get('reserved'):
                                reserve_output(job_id, prepared)
                            stage(bind(progress,job_id),'已准备待渲染')
                            entry['future'] = executor.submit(encode,entry)
                            pending.append(entry)
                        except Cancelled:
                            release_buffer(preparing)
                            if entry is not None: preparation.cleanup(entry)
                            if cancel.is_set():
                                break
                            raise
                        except Exception as exc:
                            release_buffer(preparing)
                            if entry is not None: preparation.cleanup(entry)
                            if cancel.is_set():
                                break
                            if isinstance(exc,SharedMusicChanged):
                                live=store.load()
                                state[SHARED_MUSIC]=copy.deepcopy(live[SHARED_MUSIC])
                                speculative[SHARED_MUSIC]=copy.deepcopy(live[SHARED_MUSIC])
                                remaining.appendleft((index,job_id))
                                stage(bind(progress,job_id),'重新分配共享音乐')
                                message(f'[{job_id}] 其他项目刚取用了共享音乐，自动重新分配本条；不记为失败。')
                                continue
                            if memory_failure(exc) and node_effects is None and memory_retries.get(job_id,0)<3:
                                memory_retries[job_id]=memory_retries.get(job_id,0)+1
                                ADMISSION.failed();memory_waiting=True
                                remaining.appendleft((index,job_id))
                                stage(bind(progress,job_id),'等待内存释放')
                                message(f'[{job_id}] 准备时内存不足，等待释放后按原任务重试。')
                                continue
                            fail(job_id, exc, entry['prepared'] if entry else None)
                            if not pending:
                                speculative = copy.deepcopy(state)
                    if cancel.is_set():
                        break
                    if (remaining and preparation.can_start() and len(pending) + preparation.count < pending_limit
                            and not memory_waiting and not buffer_waiting
                            and not any(item['future'].done() for item in pending)):
                        continue  # Fill the next preparation slot before waiting for an encode.
                    if not pending:
                        if not preparation.count and memory_waiting:time.sleep(.2)
                        else:preparation.wait_for()
                        continue
                    # Independent outputs can commit immediately. Resource-based
                    # reservations retain ordered commits and failure rollback.
                    entry = next((item for item in pending if item['future'].done()
                                  and not item['prepared'].music and not item['prepared'].sequence_plan), pending[0])
                    if not entry['future'].done():
                        preparation.wait_for(entry['future'])
                        continue
                    try:
                        entry['future'].result()
                    except TimeoutError:
                        if not entry['future'].done():
                            continue
                        # A renderer's own TimeoutError is a real job failure.
                        exc = entry['future'].exception()
                    except Exception as caught:
                        exc = caught
                    else:
                        exc = None
                    pending.remove(entry)
                    prepared, job_id = entry['prepared'], entry['job_id']
                    try:
                        if exc is None:
                            # Refuse stale-record replacement before touching an existing result.
                            revision = (store.current_revision() if callable(getattr(store, 'current_revision', None))
                                        else store.load()['revision'])
                            if revision != state['revision']:
                                raise ValueError('导出期间项目已被其他窗口修改，未覆盖其记录或未提交的成品。')
                            try:
                                store.completion_state(state, job_id, prepared.output, prepared.music,
                                                       sequence_plan=prepared.sequence_plan)
                                output = prepared.publish()
                            except Exception as caught:
                                exc = caught
                        if exc is not None:
                            if isinstance(exc, Cancelled) and cancel.is_set():
                                break
                            fail(job_id, exc, prepared)
                            if prepared.music or prepared.sequence_plan:
                                # Resource-dependent lookahead used this reservation.
                                redo = [(item['index'], item['job_id']) for item in pending]
                                redo.extend(preparation.discard())
                                drain(pending)
                                pending.clear()
                                remaining.extendleft(reversed(redo))
                                speculative = copy.deepcopy(state)
                                if redo:
                                    message('失败项未消耗轮换；已撤销后续未提交临时编码，自动按原队列重新分配。')
                            elif not pending:
                                speculative = copy.deepcopy(state)
                            continue
                        from .render_timing import save_item_timing
                        save_item_timing(state, job_id, progress, '已完成', getattr(prepared, 'duration', None))
                        state = store.completed(state, job_id, output, prepared.music,
                                                sequence_plan=prepared.sequence_plan)
                        paths.append(str(output))
                        paths_by_id[job_id] = str(output)
                        completed += 1
                        progress(job_id, 100)
                        done(job_id, '已完成')
                        message('已完成：'+output.name)
                        if not pending:
                            speculative = copy.deepcopy(state)
                    finally:
                        preparation.cleanup(entry)
            finally:
                if unclaimed_ticket is not None:unclaimed_ticket.release()
                preparation.discard()
                drain(pending)
                pending.clear()
    except Cancelled:
        if not cancel.is_set():
            error = '编码意外取消，未提交的任务及轮换已保留。'
    except Exception as exc:
        message(traceback.format_exc())
        error = f'记录保存或并发调度异常，已安全停止：{type(exc).__name__}：{exc}；已完成{completed}个，未提交的轮换已保留。'
    result = {'completed': completed, 'failed': failed, 'cancelled': cancel.is_set(),
              'paths': [paths_by_id[job_id] for job_id in ids if job_id in paths_by_id], 'failures': failures}
    if error:
        result['error'] = error
    message(f'本批导出总耗时 {time.monotonic()-started:.2f}秒，完成{completed}个，失败{failed}个。')
    return result, state
