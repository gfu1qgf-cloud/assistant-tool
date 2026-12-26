"""Reload real enabled plugins while preserving running tasks and cached node drafts."""
from copy import deepcopy
from importlib import import_module
from pathlib import Path
from shutil import copy2, copytree, ignore_patterns
import sys
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from qt_compat import QtCore, QtGui, QtTest, QtWidgets, is_qobject_deleted
from app_plugins import dev_reload
from app_plugins.host import PluginHost
from app_plugins.builtin.batch_text_video import BatchTextVideoPlugin
from app_plugins.builtin.batch_text_video.ui import BatchTextVideoDialog
from app_plugins.builtin.video_prompt_assistant import VideoPromptAssistantPlugin
from app_plugins.builtin.video_stitch import VideoStitchPlugin
from PYUI.node_workspace import NodeWindowController
from PYUI.plugin_manager_pyui import PluginManagerDialog
from test_plugin_manager import Window


class MediaReloadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.window = Window()
        self.host = self.window.plugin_host = PluginHost(self.window)
        self.window.main_menu_bar = QtWidgets.QMenuBar(self.window)
        self.plugin = self.window.batch_text_video_plugin = self.host.install(BatchTextVideoPlugin())
        self.stitch = self.window.video_stitch_plugin = self.host.install(VideoStitchPlugin())
        self.prompt = self.window.video_prompt_assistant_plugin = self.host.install(VideoPromptAssistantPlugin())
        self.host.start_all()
        self.host.attach_main_menu(self.window.main_menu_bar)
        self.addCleanup(self.cleanup_host)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.sources = Path(temp.name)
        redirect = patch.object(dev_reload, "_source_directory", side_effect=self.snapshot)
        redirect.start()
        self.addCleanup(redirect.stop)

    def cleanup_host(self):
        self.host.stop_all()
        self.window.deleteLater()
        self.app.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
        for gen in getattr(self.host, "_development_generations", {}).values():
            gen.release()

    def snapshot(self, package):
        module = import_module(package)
        source = self.sources / package.rsplit(".", 1)[-1]
        if not source.exists():
            copytree(Path(module.__file__).parent, source, ignore=ignore_patterns("__pycache__", "*.pyc"))
            overlay = Path(dev_reload.__file__).parent.parent.joinpath(*package.split("."))
            if overlay.is_dir() and overlay != Path(module.__file__).parent:
                for file in overlay.glob("*.py"):
                    copy2(file, source / file.name)
        return source

    def edit(self, plugin, file, old, new):
        source = self.snapshot(dev_reload._PILOTS[plugin].package)
        path = source / file
        content = path.read_text(encoding="utf-8")
        self.assertIn(old, content)
        path.write_text(content.replace(old, new, 1), encoding="utf-8")

    def wait_for(self, check):
        for _ in range(200):
            if check():
                return
            QtTest.QTest.qWait(10)
        self.fail("Qt condition did not settle")

    def test_running_and_finishing_jobs_are_not_canceled_or_touched(self):
        manager = self.host.background_tasks
        allow_finish = Event()
        results = []

        def runner(_payload, run):
            self.assertTrue(allow_finish.wait(5))
            run.check_canceled()
            return "rendered"

        task = manager.submit(owner="batch_text_video", title="后台渲染其他项目", runner=runner, kind="media")
        task.completed.connect(results.append)
        callback_status = []

        def finishing():
            try:
                self.host.reload_plugin_for_development("batch_text_video")
            except RuntimeError as error:
                callback_status.append(str(error))

        task.finished.connect(finishing)
        with patch.object(manager, "cancel", wraps=manager.cancel) as cancel, patch.object(self.plugin, "stop") as stop:
            try:
                self.wait_for(lambda: manager.get(task.task_id)["status"] == "running")
                with self.assertRaisesRegex(RuntimeError, "没有取消任务"):
                    self.host.reload_plugin_for_development("batch_text_video")
                dialog = PluginManagerDialog(self.host, self.window)
                dialog.reload()
                row = next(i for i in range(dialog.table.rowCount())
                           if dialog.table.item(i, 0).data(QtCore.Qt.ItemDataRole.UserRole) == "batch_text_video")
                dialog.table.selectRow(row)
                self.assertTrue(dialog.reload_button.isEnabled())
                dialog.reload_button.click()
                self.assertIn("没有取消任务", dialog.status.text())
                self.assertEqual(manager.get(task.task_id)["status"], "running")
                stop.assert_not_called()
                cancel.assert_not_called()
            finally:
                allow_finish.set()
                self.wait_for(manager.is_settled)
        self.assertEqual(results, ["rendered"])
        self.assertIn("收尾", callback_status[0])
        self.assertEqual(manager.get(task.task_id)["status"], "succeeded")
        self.assertIsNot(self.host.reload_plugin_for_development("batch_text_video"), self.plugin)

    def test_foreign_profile_bookkeeping_and_local_work_are_checked_before_retire(self):
        fake = SimpleNamespace(_host_plans={"different-profile": object()}, worker=None,
            has_local_work=Mock(return_value=False), isHidden=lambda: True, findChildren=lambda _cls: [],
            cancel_work=Mock(), close=Mock(), deleteLater=Mock())
        fake.reload_status = lambda: BatchTextVideoDialog.reload_status(fake)
        try:
            self.plugin.dialog = fake
            with self.assertRaisesRegex(RuntimeError, "仍在渲染"):
                self.host.reload_plugin_for_development("batch_text_video")
            fake._host_plans.clear()
            fake.has_local_work.return_value = True
            with self.assertRaisesRegex(RuntimeError, "载入素材"):
                self.host.reload_plugin_for_development("batch_text_video")
            fake.deleteLater.assert_not_called()
            fake.cancel_work.assert_not_called()
            fake.close.assert_not_called()
        finally:
            self.plugin.dialog = None

    def test_menu_and_nodes_use_same_new_generation_and_preserve_node_draft(self):
        key = "batch_text_video.caption"
        command = "batch_text_video.open"
        old_action = self.host._main_actions[command]
        old_node = self.host.node_registry.definitions[key]
        controller = self.window.node_workspace = NodeWindowController(self.window)
        controller.create()
        panel = controller.panel
        panel.add_node(key)
        old_graph = deepcopy(panel.graph)
        position = panel.history.stack.index()
        controller.frame.show()
        with self.assertRaisesRegex(RuntimeError, "关闭节点工作流"):
            self.host.reload_plugin_for_development("batch_text_video")
        controller.frame.hide()
        self.edit("batch_text_video", "workflow_nodes.py", "添加字幕 · 全部样式", "新版字幕节点")
        self.edit("batch_text_video", "pool_controller.py", 'self.setWindowTitle("批量文案视频 · "+profile["name"])',
                  'self.setWindowTitle("文案视频开发验证")')
        new = self.host.reload_plugin_for_development("batch_text_video")
        self.assertIs(self.window.batch_text_video_plugin, new)
        self.assertIs(self.host._main_actions[command], old_action)
        definition = self.host.node_registry.definitions[key]
        self.assertIsNot(old_node, definition)
        self.assertEqual(definition.title, "新版字幕节点")
        self.assertEqual(definition.build.__module__.rsplit(".", 1)[0], type(new).__module__.rsplit(".", 1)[0])
        controller.frame.show()
        self.app.processEvents()
        self.assertIs(panel.scene.registry.definitions[key], definition)
        self.assertEqual(panel.graph, old_graph)
        self.assertEqual(panel.history.stack.index(), position)
        controller.frame.hide()

        generation = self.host._development_generations["batch_text_video"]
        ui = sys.modules[generation.name + ".ui"]
        with (patch.object(ui.BatchTextVideoDialog, "update_preview"), patch.object(ui.BatchTextVideoDialog, "refresh_preview"),
              patch.object(QtGui.QFontDatabase, "addApplicationFont", return_value=1)):
            dialog = self.host.invoke(command)
            self.assertEqual(dialog.windowTitle(), "文案视频开发验证")
            with self.assertRaisesRegex(RuntimeError, "关闭文案视频"):
                self.host.reload_plugin_for_development("batch_text_video")
            dialog.close()
            self.wait_for(lambda: dialog.reload_status()[0])
            self.host.reload_plugin_for_development("batch_text_video")
            self.app.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
            self.assertTrue(is_qobject_deleted(dialog))

    def test_faulty_node_registration_keeps_original_working_generation(self):
        key = "batch_text_video.caption"
        command = "batch_text_video.open"
        original = self.host.node_registry.definitions[key]
        command_row = self.host._commands[command]
        self.edit("batch_text_video", "workflow_nodes.py", 'NodeDefinition("batch_text_video.caption"',
                  'NodeDefinition("wrong_owner.caption"')
        with self.assertRaises(ValueError):
            self.host.reload_plugin_for_development("batch_text_video")
        self.assertIs(self.host.node_registry.definitions[key], original)
        self.assertIs(self.host._commands[command], command_row)
        self.assertIs(self.host.plugin("batch_text_video"), self.plugin)

    def test_hidden_node_work_is_not_mistaken_for_an_idle_editor(self):
        manager = self.host.background_tasks
        allow_finish = Event()
        task = manager.submit(owner="node_workflow", title="节点预览", runner=lambda _p, _r: allow_finish.wait(5))
        try:
            self.wait_for(lambda: manager.get(task.task_id)["status"] == "running")
            with self.assertRaisesRegex(RuntimeError, "节点工作流.*没有取消"):
                self.host.reload_plugin_for_development("batch_text_video")
            self.assertEqual(manager.get(task.task_id)["status"], "running")
        finally:
            allow_finish.set()
            self.wait_for(manager.is_settled)
        self.assertEqual(manager.get(task.task_id)["status"], "succeeded")

    def test_process_services_are_not_bound_to_retired_modules(self):
        canonical = "app_plugins.builtin.batch_text_video.thumbnails"
        self.host.reload_plugin_for_development("batch_text_video")
        first = self.host._development_generations["batch_text_video"]
        service = import_module(first.name + ".thumbnails")
        self.assertIs(service, import_module(canonical))
        self.host.reload_plugin_for_development("batch_text_video")
        second = self.host._development_generations["batch_text_video"]
        self.assertNotIn(first.name + ".thumbnails", sys.modules)
        self.assertIs(import_module(second.name + ".thumbnails"), service)

    def test_other_plugins_can_reload_without_blocking_unrelated_jobs(self):
        manager = self.host.background_tasks
        allow_finish = Event()
        task = manager.submit(owner="other", title="其他下载", runner=lambda _p, _run: allow_finish.wait(5), kind="network")
        try:
            self.wait_for(lambda: manager.get(task.task_id)["status"] == "running")
            self.assertIsNot(self.host.reload_plugin_for_development("video_stitch"), self.stitch)
            self.assertIsNot(self.host.reload_plugin_for_development("video_prompt_assistant"), self.prompt)
            self.assertEqual(manager.get(task.task_id)["status"], "running")
        finally:
            allow_finish.set()
            self.wait_for(manager.is_settled)

    def test_stitch_history_opens_original_result_after_dialog_is_destroyed(self):
        manager = self.host.background_tasks
        dialog = self.stitch.open_dialog()
        output = self.sources / "rendered.mp4"
        handle = manager.submit(owner="video_stitch", title="拼接结果",
                                runner=lambda _p, _r: {"output": str(output)}, kind="media")
        handle.completed.connect(dialog._host_completed)
        self.wait_for(manager.is_settled)
        self.assertTrue(handle.has_result_handler())
        dialog.close()
        self.host.reload_plugin_for_development("video_stitch")
        self.app.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
        self.assertTrue(is_qobject_deleted(dialog))
        with patch.object(QtGui.QDesktopServices, "openUrl", return_value=True) as open_url:
            self.assertTrue(handle.show_result())
        self.assertEqual(Path(open_url.call_args.args[0].toLocalFile()), output.parent)
