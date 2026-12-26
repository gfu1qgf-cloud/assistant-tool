from functools import partial
from uuid import uuid4

from qt_compat import QtCore
from app_plugins.api import MAIN_MENU, PluginCommand, PluginSettingsPage
from model.AIProviderKeys import request_provider_config
from .service import run_operation, credential_identity
from .prompts import DEFAULT_REWRITE_MODEL


class ImageRemixPlugin(QtCore.QObject):
    plugin_id = 'image_remix'
    display_name = 'GPT 图片翻版'
    version = '0.6.0'
    submission_api_version = 9
    required_api_version = 1

    def __init__(self):
        super().__init__()
        self.context = self.dialog = self.handle = None
        self.jobs = []
        self.queued_ids = []
        self.message = '可选即时生成（标准价）或Batch（优惠价）；提交记录持久化，关闭面板不取消。'
        self.auto_continue = False
        self.stopping = False
        self.loaded = False
        self.poll = QtCore.QTimer(self)
        self.poll.setInterval(5 * 60 * 1000)
        self.poll.timeout.connect(self.check)
        self.watch = QtCore.QTimer(self)
        self.watch.setInterval(1000)
        self.watch.timeout.connect(self.reclaim)

    def register(self, context):
        self.context = context
        self.setParent(context.parent_widget)
        context.register_command(PluginCommand('open', 'GPT 图片翻版…', lambda _rows: self.open_dialog(),
            frozenset({MAIN_MENU}), order=23, tooltip='文字提示词批量生图，可选人物参考图；即时／Batch与重启恢复'))
        from .settings import RemixSettingsPage
        context.register_settings_page(PluginSettingsPage('settings', self.display_name,
            lambda parent=None: RemixSettingsPage(context, parent), order=223))

    def start(self):
        self.stopping = False
        self.poll.start()
        QtCore.QTimer.singleShot(3000, self.check)

    def open_dialog(self):
        if self.dialog is None:
            from .ui import RemixDialog
            self.dialog = RemixDialog(self, self.context.parent_widget)
        self.dialog.show(); self.dialog.showNormal(); self.dialog.raise_(); self.dialog.activateWindow()
        self.check()
        return self.dialog

    def reclaim(self):
        handle = self.handle
        try:
            if handle is not None and callable(getattr(handle, 'isSettled', None)) and handle.isSettled():
                self.finished(handle)
        except (RuntimeError, KeyError):
            pass

    def busy(self):
        self.reclaim()
        return self.handle is not None

    def launch(self, action, **fields):
        if self.stopping or self.busy():
            return False
        config = request_provider_config(self.context, 'openai')
        payload = {'root': str(self.context.storage.path), 'action': action,
                   'config': config, **fields}
        # Persist only a fingerprint in jobs. The host's encrypted key list is
        # consulted on each check; no plaintext credentials in plugin storage.
        handle = self.context.submit_background_task(title='图片翻版 · ' + {
            'create': '提交批次', 'create_many': '提交提示词表格', 'check': '检查并收取',
            'retry': '重试失败项', 'complete': '补全Batch缺失图片',
            'cancel': '停止／取消', 'delete': '删除记录', 'snapshot': '读取记录', 'bind': '关联原批次',
            'resume': '继续未提交图片', 'retry_unknown': '确认重试未确认图片', 'retry_planning': '重试提示词创新',
            'models': '刷新账号模型'}[action],
            runner=run_operation, payload=payload, kind='network', execution='parallel',
            resources=('image-remix-state',), retryable=False, dedup_key='image-remix-operation')
        from model.BackgroundTasks import BackgroundTaskHandle
        if not isinstance(handle, BackgroundTaskHandle):
            raise TypeError('图片翻版只接受宿主BackgroundTaskHandle，不接受插件自管QThread。')
        self.handle = handle
        handle.completed.connect(self.completed)
        handle.failed.connect(self.failed)
        handle.itemStage.connect(self.item_stage)
        handle.finished.connect(partial(self.finished, handle))
        self.watch.start()
        self.refresh()
        return True

    def submit(self, spec):
        if self.stopping:
            return False
        spec = {**spec, 'rewrite_enabled': True, 'rewrite_model': spec.get('rewrite_model') or DEFAULT_REWRITE_MODEL}
        credential = self.submission_credential()
        from .store import Store
        # Save the user's intent before joining the host queue. Even an exit
        # while queued cannot erase it. Image decoding stays in the worker.
        job = Store(self.context.storage.path).create(spec, credential, identifier=uuid4().hex,
                                                     defer_snapshot=True)
        self.jobs.insert(0, job)
        self.loaded = True
        if self.handle is not None:
            self.queue_submissions([job])
            return True
        return self.launch('create', spec=spec, credential=credential, id=job['id'])

    def submit_many(self, specs, *, draft_after=None):
        if self.stopping or not specs:
            return False
        from .store import Store
        jobs = Store(self.context.storage.path).create_many(
            specs, self.submission_credential(), draft_after=draft_after)
        self.jobs[:0] = reversed(jobs)
        self.loaded = True
        if self.handle is not None:
            self.queue_submissions(jobs)
            return True
        self.message = f'已保存 {len(jobs)} 条任务，正在加入后台队列。'
        try:
            if self.launch('create_many', ids=[job['id'] for job in jobs]):
                return True
            self.message = f'已保存 {len(jobs)} 条待处理任务，下次检查时继续。'
        except Exception as error:
            self.failed(f'已保存 {len(jobs)} 条待处理任务，下次检查时继续。队列启动失败：{error}')
        self.refresh()
        return True

    def queue_submissions(self, jobs):
        self.queued_ids.extend(job['id'] for job in jobs)
        self.message = f'已保存 {len(jobs)} 条新任务。当前后台操作结束后自动提交。'
        self.refresh()

    def submission_credential(self):
        try:
            return credential_identity(request_provider_config(self.context, 'openai'))
        except (ValueError, RuntimeError, OSError) as error:
            raise ValueError('请在“程序设置 → AI 服务密钥 → OpenAI / GPT”添加或检查 Key，并设为当前。') from error

    def check(self, *_args, manual=False, instant_only=False):
        if self.stopping:
            return
        if self.loaded and not manual and not any(j['status'] not in ('done', 'partial', 'failed', 'cancelled', 'attention', 'paused', 'planning_failed') for j in self.jobs):
            return
        try:
            if self.queued_ids and self.handle is None and not manual:
                identifiers = self.queued_ids[:]
                if self.launch('create_many', ids=identifiers):
                    del self.queued_ids[:len(identifiers)]
            elif instant_only:
                self.launch('check', manual=manual, instant_only=True)
            else:
                self.launch('check', manual=manual)
        except Exception as error:
            self.failed(str(error))

    def completed(self, result):
        self.loaded = True
        jobs = result.get('jobs', [])
        returned = {job['id'] for job in jobs}
        queued = set(self.queued_ids)
        self.jobs = [job for job in self.jobs if job['id'] in queued and job['id'] not in returned] + jobs
        self.auto_continue = result.get('auto_continue', False)
        messages = result.get('messages', [])
        self.message = '\n'.join(messages) if messages else '记录已更新：先创新提示词，再逐张生图；Batch模式分两轮，每5分钟检查。'
        if 'models' in result and self.dialog is not None:
            try: current = credential_identity(request_provider_config(self.context, 'openai'))
            except (ValueError, RuntimeError, OSError): current = None
            if current == result.get('model_credential'):
                self.dialog.set_models(result['models'])
                self.message = '已读取账号模型列表；可下拉选择或直接输入ID。列表不代表所有模型都兼容当前接口／Batch。'
            else:
                self.message = '当前Key已更换，忽略旧账号的模型列表；请重新刷新。'
        self.refresh()

    def item_stage(self, identifier, stage):
        job = next((j for j in self.jobs if j['id'] == identifier and j['spec'].get('mode', 'batch') == 'instant'), None)
        if job is None:
            return
        if stage == 'instant:running':
            job['status'] = 'running'
            self.message = '正在即时生成，已完成图片会逐张保存；可停止后续图片。'
        elif stage.startswith('instant:saved:'):
            try: index = int(stage.rsplit(':', 1)[1])
            except ValueError: return
            item = next((i for i in job['items'] if i['index'] == index), None)
            if item is None: return
            from pathlib import Path
            item.update(status='done', error='', path=str(Path(job['output']) / f'{index + 1:04d}.png'))
            count = sum(i['status'] == 'done' for i in job['items'])
            self.message = f'即时生成 · 已保存 {count}/{len(job["items"])}'
        else:
            return
        self.refresh()

    def failed(self, message):
        from model.SensitiveData import redact_sensitive_text
        self.message = redact_sensitive_text(message)
        self.auto_continue = False
        self.refresh()

    def finished(self, handle):
        if self.handle is not handle:
            return
        # finished is emitted only after the host has released its worker.
        self.handle = None
        self.watch.stop()
        self.refresh()
        if self.queued_ids and not self.stopping:
            QtCore.QTimer.singleShot(0, self.check)
        elif self.auto_continue and not self.stopping:
            self.auto_continue = False
            QtCore.QTimer.singleShot(0, lambda: self.check(instant_only=True))

    def refresh(self):
        if self.dialog is not None:
            self.dialog.refresh(self.jobs, self.message, self.handle is not None)

    def apply_settings(self, _config):
        return True

    def can_close(self):
        self.reclaim()
        if self.handle is not None:
            self.handle.requestInterruption()
            return False, '图片翻版正在保存／结束当前网络请求，请稍候再退出；即时生图读取超时180秒，不会等待云端24小时。'
        return True, ''

    def stop(self):
        self.stopping = True
        self.poll.stop()
        allowed, _ = self.can_close()
        if not allowed:
            return False
        self.watch.stop()
        if self.dialog is not None:
            self.dialog.close()
        return True
