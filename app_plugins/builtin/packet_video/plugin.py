from functools import partial

from app_plugins.api import PluginCommand, TOOLS_MENU
from model.BackgroundTasks import directory_resource
from .jobs import connection_check, run_job


class PacketVideoPlugin:
    plugin_id = "packet_video"
    display_name = "Packet.ai 云端视频"
    version = "1.0"
    required_api_version = 1

    def __init__(self):
        self.dialog = self.task = None

    def register(self, context):
        self.context = context
        context.register_command(PluginCommand("open", "Packet.ai 云端视频…", lambda _: self.open(),
                                               frozenset({TOOLS_MENU}), order=97))

    @property
    def receipt(self):
        return self.context.storage.file("pending.json")

    def open(self):
        from .ui import PacketDialog
        if self.dialog is None:
            self.dialog = PacketDialog(self, self.context.parent_widget)
        self.dialog.show()
        self.dialog.raise_()
        self.dialog.activateWindow()
        return self.dialog

    def submit(self, action, payload):
        if self.task is not None or self.dialog.gpu.busy:
            raise RuntimeError("请等当前后台操作结束。")
        resources = {"packet-video:operation"}
        runner = connection_check
        if action != "check":
            resources.add(directory_resource(payload.get("receipt", payload)["directory"]))
            runner = partial(run_job, receipt=self.receipt)
        title = {"check": "Packet.ai · 测试 SSH 连接", "generate": "Packet.ai · 云端生成视频",
                 "resume": "Packet.ai · 继续收取成片"}[action]
        self.task = self.context.submit_background_task(title=title, runner=runner, payload=payload,
                                                        kind="network", resources=resources, retryable=False)
        self.dialog.gpu.note_video_activity()
        self.task.progressChanged.connect(self.dialog.show_progress)
        self.task.completed.connect(self.dialog.show_result)
        self.task.failed.connect(self.dialog.show_error)
        self.task.finished.connect(self._finished)
        self.dialog.refresh()

    def _finished(self):
        self.task = None
        self.dialog.refresh()

    def stop(self):
        if self.task is not None or (self.dialog is not None and self.dialog.gpu.busy):
            return False
        if self.dialog is not None:
            self.dialog.gpu.stop_policy()
            self.dialog.close()
            self.dialog.deleteLater()
            self.dialog = None
        return True
