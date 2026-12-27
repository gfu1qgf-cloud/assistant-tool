from app_plugins.api import TOOLS_MENU, PluginCommand

class VideoStylePlugin:
    plugin_id="video_style"
    display_name="视频风格化与调色"
    version="1.0"
    required_api_version=1

    def __init__(self):
        self.dialog=None
        self.context=None

    def register(self, context):
        self.context=context
        context.register_command(PluginCommand(command_id="open", title="视频风格化与调色…",
            callback=lambda _rows: self.open_dialog(), locations=frozenset({TOOLS_MENU}), order=46,
            tooltip="原尺寸LUT及本地高清AI风格化；支持批量与绿幕保护，源文件不变。"))

    def open_dialog(self):
        if self.dialog is None:
            from .ui import StyleDialog
            self.dialog=StyleDialog(self.context, self.context.parent_widget)
        self.dialog.show(); self.dialog.raise_(); self.dialog.activateWindow()
        return self.dialog

    def start(self): pass
    def apply_settings(self, _config): return True
    def can_close(self): return True, ""
    def stop(self):
        if self.dialog is not None: self.dialog.hide()
    def can_reload(self):
        if self.dialog is not None and (self.dialog.worker is not None or not self.dialog.isHidden()):
            return False, "请等待风格化任务完成并关闭窗口后再重载。"
        return True, ""
    def stop_for_reload(self):
        if not self.can_reload()[0]: return False
        if self.dialog is not None:
            self.dialog.deleteLater(); self.dialog=None
        return True
