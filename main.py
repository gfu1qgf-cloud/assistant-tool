import os
import sys
import gc


def prepare_source_entrypoint():
    """Configure media tools for direct source startup, without switching Python."""
    if os.name != 'nt' or getattr(sys, 'frozen', False):
        return
    from pathlib import Path

    root = Path(__file__).resolve().parent
    if (root / 'runtime/ffmpeg/ffmpeg.exe').is_file():
        ffmpeg_dir = str(root / 'runtime/ffmpeg')
        path = os.environ.get('PATH', '')
        if os.path.normcase(path.split(os.pathsep, 1)[0]) != os.path.normcase(ffmpeg_dir):
            os.environ['PATH'] = ffmpeg_dir + os.pathsep + path


def install_windows_no_window_default():
    """Default Windows child processes to CREATE_NO_WINDOW so detached GUI runs never flash CMD boxes."""
    if os.name != 'nt':
        return
    import subprocess
    create_no_window = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    if not create_no_window:
        return
    if getattr(subprocess.Popen.__init__, '_no_window_default_installed', False):
        return
    skip_mask = (
        create_no_window
        | getattr(subprocess, 'DETACHED_PROCESS', 0x00000008)
        | getattr(subprocess, 'CREATE_NEW_CONSOLE', 0x00000010)
    )
    orig_init = subprocess.Popen.__init__

    def _patched_init(self, *args, **kwargs):
        if len(args) <= 13:
            flags = int(kwargs.get('creationflags', 0) or 0)
            if not (flags & skip_mask):
                kwargs['creationflags'] = flags | create_no_window
        return orig_init(self, *args, **kwargs)

    _patched_init._no_window_default_installed = True
    subprocess.Popen.__init__ = _patched_init


if __name__ == '__main__':
    prepare_source_entrypoint()
    install_windows_no_window_default()
    if getattr(sys, 'frozen', False) and os.name == 'nt':
        from model.ExternalFFmpeg import configure_static_cli_path
        configure_static_cli_path()

# Dispatch without private storage/configuration initialization or Qt imports.
if len(sys.argv) == 2 and sys.argv[1] == '--lex-worker':
    from model.node_workflow.lex_worker import main as lex_main
    sys.exit(lex_main())

if len(sys.argv) == 2 and sys.argv[1] == '--node-python-worker':
    from model.node_workflow.code_worker import main as node_code_main
    sys.exit(node_code_main())

if len(sys.argv) >= 2 and sys.argv[1] == '--drive-sync-worker':
    from model.DriveSyncWorker import main as drive_sync_main
    sys.exit(drive_sync_main(sys.argv[2:]))

if len(sys.argv) >= 2 and sys.argv[1] == '--workbench-companion':
    from app_plugins.builtin.quick_workbench.companion_app import main as workbench_companion_main
    sys.exit(workbench_companion_main(sys.argv[2:]))

from app_paths import APP_ROOT
from model.OfflineMode import configure_offline, is_offline, install_qt_network_guard

# Install before Qt, cloud SDKs, models and plugins (also in Resolve workers).
# Apply forced offline settings before Qt; load persistent settings only
# after a verified encrypted store has been bound.
configure_offline(None)

# The frozen executable doubles as the isolated Resolve worker. Dispatch
# before importing Qt/ML modules so one worker never starts the GUI.
if len(sys.argv) >= 3 and sys.argv[1] == "--davinci-worker":
    from davinci_remote_worker import main as davinci_worker_main

    sys.exit(davinci_worker_main(sys.argv[2:]))

# Keep legacy relative paths stable in source runs and PyInstaller builds.
os.chdir(APP_ROOT)

# 1. 解决 OpenMP 冲突 (常见于 PyTorch/Whisper)
os.environ["KMP_DUPLICATE_LIB_OK"] = "TRUE"

from qt_compat import QtCore, QtGui, QtNetwork, QtWidgets

install_qt_network_guard(QtCore, QtGui, QtNetwork)

def main():
    from model.ComboBoxWheelGuard import ComboBoxWheelGuard

    app = QtWidgets.QApplication(sys.argv)
    app.combo_box_wheel_guard = ComboBoxWheelGuard(app)
    app.installEventFilter(app.combo_box_wheel_guard)
    try:
        from PYUI.protected_storage_pyui import configure_startup
        storage = configure_startup(APP_ROOT, force=True)
    except Exception as error:
        # No private logger, old config or plugin has been initialized yet.
        QtWidgets.QMessageBox.critical(None, '加密存储未就绪', str(error))
        return 2
    if storage is None:
        return 0
    from app_paths import DATA_ROOT
    configure_offline(DATA_ROOT / 'config.json')
    # The first-use wizard / selected VC may have enabled offline mode after
    # the early guard was installed. This call is idempotent.
    install_qt_network_guard(QtCore, QtGui, QtNetwork)
    from model.AppLogger import (configure_application_logging, install_exception_hooks,
        install_qt_message_logging, shutdown_application_logging, remove_qt_message_logging)
    from model.AppTheme import apply_configured_ui_theme
    from model.AppIcon import application_icon
    from globalValue import globalValue
    from PYUI.main_pyui import MainDialog
    app_logger, app_log_file = configure_application_logging()
    install_exception_hooks()
    app_logger.info('程序启动，Python：%s', sys.version.replace('\n', ' '))
    model_error = None
    try:
        globalValue.get_whisper_model()
    except Exception as error:
        if not is_offline():
            app_logger.exception('[启动] Whisper 字幕模型初始化失败')
            from PYUI.startup_failure import exit_after_whisper_failure
            return exit_after_whisper_failure(error, app=app, storage=storage,
                config_path=DATA_ROOT / 'config.json', log_path=app_log_file)
        model_error = str(error)
        app_logger.exception("[离线模式] 本地字幕模型未就绪")

    app.setWindowIcon(application_icon(APP_ROOT))
    install_qt_message_logging()
    apply_configured_ui_theme(app, DATA_ROOT / "config.json")
    Dialog = MainDialog()
    if storage:
        from PYUI.protected_storage_pyui import StorageMonitor
        Dialog.storage_monitor = StorageMonitor(Dialog, storage)
    Dialog.show()
    if getattr(sys, 'frozen', False) and os.name == 'nt':
        from model.ExternalFFmpeg import check_cli, DOWNLOAD_URL
        def remind_external_cli():
            problem = check_cli()
            if problem:
                QtWidgets.QMessageBox.information(Dialog, "外部 FFmpeg", problem +
                    "\n\n本软件不附带独立 FFmpeg。请从 " + DOWNLOAD_URL +
                    " 下载 Windows 9.1 release essentials 静态版，解压 bin 文件夹里的三个 EXE 到程序目录 runtime/ffmpeg，或安装到系统 PATH。其他功能仍可使用。")
        QtCore.QTimer.singleShot(0, remind_external_cli)
    if model_error:
        QtCore.QTimer.singleShot(0, lambda: QtWidgets.QMessageBox.warning(
            Dialog, "离线模式：字幕模型不可用",
            "离线模式不会下载模型。本地字幕模型未就绪，其他本地功能仍可使用。\n"
            "请联网下载所选模型后，再使用离线模式。\n\n" + model_error,
        ))
    exit_code = app.exec()
    shutdown_requested = bool(getattr(getattr(Dialog, 'completion_shutdown', None), 'requested', False))
    # Keep QApplication alive until the window and installed event filter have
    # been destroyed. Otherwise the Python binding may finalize wrappers in the opposite
    # order during interpreter shutdown, after the Qt application is gone.
    app.removeEventFilter(app.combo_box_wheel_guard)
    if not Dialog.isVisible():
        Dialog.deleteLater()
    app.combo_box_wheel_guard.deleteLater()
    QtCore.QCoreApplication.sendPostedEvents(
        None, QtCore.QEvent.Type.DeferredDelete
    )
    del Dialog
    del app.combo_box_wheel_guard
    gc.collect()
    # Explicitly tear down Qt while Python and logging are still usable,
    # rather than leaving QApplication to interpreter/module destruction.
    from qt_compat import delete_qobject
    delete_qobject(app)
    remove_qt_message_logging()
    shutdown_application_logging(close=bool(storage))
    if storage: storage.close()
    if shutdown_requested:
        from model.CompletionShutdown import request_windows_shutdown, report_shutdown_failure
        try:
            request_windows_shutdown()
        except Exception as error:
            report_shutdown_failure(error)
            return 3
    return exit_code


if __name__ == "__main__":
    sys.exit(main())

