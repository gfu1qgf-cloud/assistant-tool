from app_plugins.api import TOOLS_MENU, PluginCommand


class VideoStitchPlugin:
    plugin_id = "video_stitch"
    display_name = "视频拼接"
    version = "1.2"
    required_api_version = 1

    def __init__(self):
        self.context = None
        self.dialog = None

    def register(self, context):
        self.context = context
        from .workflow_nodes import stitch_node
        context.register_node(stitch_node())
        context.register_command(PluginCommand(
            command_id="open", title="视频拼接…", callback=lambda _rows: self.open_dialog(),
            locations=frozenset({TOOLS_MENU}), order=45,
            tooltip="原尺寸左右拼接；选择时长基准，另一侧自动循环或截断，源视频不改动",
        ))

    def open_dialog(self):
        if self.dialog is None:
            from .ui import VideoStitchDialog
            self.dialog = VideoStitchDialog(self.context, self.context.parent_widget)
        self.dialog._close_after = False
        self.dialog.show()
        self.dialog.showNormal()
        self.dialog.raise_()
        self.dialog.activateWindow()
        return self.dialog

    def start(self):
        pass

    def apply_settings(self, _config):
        return True

    def can_close(self):
        from model.BackgroundTasks import BackgroundTaskHandle
        if self.dialog is not None and isinstance(self.dialog._worker, BackgroundTaskHandle):
            return True, ""
        if self.dialog is not None and self.dialog.is_busy():
            self.dialog.cancel_work()
            return False, "视频拼接正在取消，请稍候再退出；源视频不会改变。"
        return True, ""

    def stop(self):
        if self.dialog is not None:
            self.dialog.close()

    def can_reload(self):
        if self.dialog is not None:
            if self.dialog.is_busy() or self.dialog.timer.isActive():
                return False, "视频拼接仍在处理，请等结束后再重载。没有取消任务。"
            if not self.dialog.isHidden():
                return False, "请先关闭视频拼接窗口，再重载插件。"
        return True, ""

    def stop_for_reload(self):
        if not self.can_reload()[0]:
            return False
        if self.dialog is not None:
            self.dialog.deleteLater()
            self.dialog = None
        return True
