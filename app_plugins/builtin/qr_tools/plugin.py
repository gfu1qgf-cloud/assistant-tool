from app_plugins.api import MAIN_MENU, PluginCommand, TOOLS_MENU


class QRToolsPlugin:
    plugin_id = 'qr_tools'
    display_name = '二维码工具'
    version = '1.0'
    required_api_version = 1

    def __init__(self):
        self.dialog = None

    def register(self, context):
        self.context = context
        context.register_command(PluginCommand('open','二维码识别与生成…',lambda _:self.open(),
            frozenset({MAIN_MENU, TOOLS_MENU}),order=94))

    def open(self):
        from .ui import QRDialog
        if self.dialog is None:
            self.dialog=QRDialog(self.context,self.context.parent_widget)
        self.dialog.show()
        self.dialog.raise_()
        self.dialog.activateWindow()
        return self.dialog

    def start(self):
        pass

    def can_close(self):
        return True,''

    def stop(self):
        if self.dialog is not None:
            self.dialog.close()
            self.dialog.deleteLater()
            self.dialog=None
        return True
