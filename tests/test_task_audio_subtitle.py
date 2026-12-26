import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from qt_compat import QtCore, QtWidgets

from PYUI.main_setting_pyui import _write_config_with_rolling_backups

from app_plugins.builtin.task_audio_subtitle import (
    TASK_AUDIO_SUBTITLE_CONFIG_KEY,
    TaskAudioSubtitlePlugin,
    TaskAudioSubtitleSettingsPage,
    find_task_audio_file,
    settings_from_config,
)
from app_plugins.host import PluginHost
from model.SpokenDateCheck import review_task_dates


class _MainWindow(QtWidgets.QWidget):
    def __init__(self, config=None):
        super().__init__()
        self.config = dict(config or {})
        self.logs = []

    def load_config(self):
        return dict(self.config)

    def saveCurrentConfig(self):
        return True

    def appendLog(self, message, end="", level=None):
        self.logs.append(str(message))

    def showDesktopNotification(self, title, message, critical=False):
        pass

    def selectedTaskRows(self):
        return []

    def taskTargetsForRows(self, rows, require_loaded=True):
        return []


class TaskAudioSubtitlePluginTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def test_legacy_subtitle_values_are_used_as_plugin_defaults(self):
        settings = settings_from_config({
            "subtitle_include_line_breaks": True,
            "subtitle_max_words_per_block": 4,
            "subtitle_block_gap_ms": 0,
        })
        self.assertTrue(settings["subtitle_include_line_breaks"])
        self.assertEqual(settings["subtitle_max_words_per_block"], 4)
        self.assertEqual(settings["subtitle_block_gap_ms"], 0)

    def test_settings_page_round_trips_menu_visibility_and_audio_profiles(self):
        page = TaskAudioSubtitleSettingsPage()
        try:
            page.load_config({
                TASK_AUDIO_SUBTITLE_CONFIG_KEY: {
                    "show_audio_only": False,
                    "subtitle_max_words_per_block": 3,
                },
                "audio_settings": {
                    "demo": {
                        "model": "edge",
                        "sex": "女声",
                        "speed": 1.1,
                        "pitch": "+0Hz",
                    }
                },
            })
            saved = {}
            page.update_config(saved)
            self.assertFalse(saved[TASK_AUDIO_SUBTITLE_CONFIG_KEY]["show_audio_only"])
            self.assertEqual(
                saved[TASK_AUDIO_SUBTITLE_CONFIG_KEY]["subtitle_max_words_per_block"],
                3,
            )
            self.assertIn("demo", saved["audio_settings"])
            self.assertEqual(page.profile_table.rowCount(), 1)
        finally:
            page.widget.deleteLater()

    def test_filtered_host_config_does_not_erase_audio_profiles(self):
        page = TaskAudioSubtitleSettingsPage()
        try:
            page.load_config({
                TASK_AUDIO_SUBTITLE_CONFIG_KEY: {
                    "show_audio_only": False,
                },
            })
            saved = {"keep": "unrelated"}
            page.update_config(saved)
            self.assertNotIn("audio_settings", saved)
            self.assertEqual(saved["keep"], "unrelated")
        finally:
            page.widget.deleteLater()

    def test_config_writer_keeps_recovery_backup_and_replaces_atomically(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.json"
            original = {
                "audio_settings": {"voice": {"model": "edge"}},
                "marker": "before",
            }
            path.write_text(json.dumps(original), encoding="utf-8")
            updated = dict(original, marker="after")

            _write_config_with_rolling_backups(path, updated)

            self.assertEqual(
                json.loads(path.read_text(encoding="utf-8")),
                updated,
            )
            backups = list(path.parent.glob("config.json.bak-settings-*"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(
                json.loads(backups[0].read_text(encoding="utf-8")),
                original,
            )
            self.assertFalse(path.with_name("config.json.settings.tmp").exists())

    def test_hidden_context_commands_are_absent_and_visible_ones_share_submenu(self):
        main = _MainWindow({
            TASK_AUDIO_SUBTITLE_CONFIG_KEY: {
                "show_audio_only": False,
                "show_audio_with_subtitle": True,
                "show_audio_task_name": False,
                "show_subtitle_default": True,
                "show_subtitle_custom": False,
            }
        })
        try:
            host = PluginHost(main)
            host.install(TaskAudioSubtitlePlugin())
            menu = QtWidgets.QMenu(main)
            actions = host.populate_task_context_menu(menu, [1])
            self.assertEqual(
                [action.text() for action in actions],
                ["生成任务音频【带字幕】", "生成任务字幕"],
            )
            self.assertEqual(len(menu.actions()), 1)
            self.assertEqual(menu.actions()[0].menu().title(), "音频与字幕")
        finally:
            main.deleteLater()

    def test_audio_lookup_supports_task_name_outputs_after_default_name(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            named = root / "My Task.mp3"
            named.write_bytes(b"named")
            self.assertEqual(find_task_audio_file(root, "My Task"), named)
            default = root / "task_audio.wav"
            default.write_bytes(b"default")
            self.assertEqual(find_task_audio_file(root, "My Task"), default)

    def test_non_slovak_audio_warning_can_cancel_or_mute_only_this_run(self):
        with tempfile.TemporaryDirectory() as temporary:
            parent = QtWidgets.QWidget()
            plugin = TaskAudioSubtitlePlugin()
            plugin.context = SimpleNamespace(parent_widget=parent)
            task = SimpleNamespace(task_name="English task", task_audio_text="Hello world")
            jobs = [{
                "label": "7 | English task", "target_dir": temporary,
                "task": task, "language": "en", "detected_language": "en",
            }]
            seen = []

            def answer(choice, mute=False):
                def respond():
                    dialog = QtWidgets.QApplication.activeModalWidget()
                    seen.append(dialog.text())
                    if mute:
                        dialog.checkBox().setChecked(True)
                    dialog.button(choice).click()
                QtCore.QTimer.singleShot(0, respond)
                return plugin._confirm_audio_language(jobs, {"use_task_name": False})

            try:
                self.assertFalse(answer(QtWidgets.QMessageBox.StandardButton.No, mute=True))
                self.assertFalse(plugin._suppress_language_warning_this_run)
                self.assertTrue(answer(QtWidgets.QMessageBox.StandardButton.Yes, mute=True))
                self.assertTrue(plugin._suppress_language_warning_this_run)
                self.assertTrue(plugin._confirm_audio_language(jobs, {}))
                self.assertEqual(len(seen), 2)
                self.assertIn("斯洛伐克语", seen[0])
                self.assertFalse(TaskAudioSubtitlePlugin()._suppress_language_warning_this_run)
            finally:
                parent.deleteLater()

    def test_audio_language_warning_skips_existing_outputs(self):
        with tempfile.TemporaryDirectory() as temporary:
            parent = QtWidgets.QWidget()
            plugin = TaskAudioSubtitlePlugin()
            plugin.context = SimpleNamespace(parent_widget=parent)
            Path(temporary, "task_audio.mp3").write_bytes(b"already generated")
            jobs = [{
                "label": "English", "target_dir": temporary,
                "task": SimpleNamespace(task_audio_text="Hello world", task_name="English"),
                "language": "en", "detected_language": "en",
            }]
            try:
                self.assertTrue(plugin._confirm_audio_language(jobs, {}))
                with patch.object(plugin, "_target_jobs", return_value=jobs), \
                     patch.object(plugin, "_confirm_audio_language", return_value=False), \
                     patch("app_plugins.builtin.task_audio_subtitle.TaskAudioSubtitleWorker") as worker:
                    plugin.context.log = lambda *_args: None
                    plugin.start_audio([0])
                    worker.assert_not_called()
            finally:
                parent.deleteLater()

    def test_preflight_preferences_default_on_and_whitelist_is_independent(self):
        page = TaskAudioSubtitleSettingsPage()
        plugin = TaskAudioSubtitlePlugin()
        try:
            page.load_config({})
            self.assertTrue(page.check_language.isChecked())
            self.assertTrue(page.check_dates.isChecked())
            self.assertFalse(page.auto_fix_dates.isChecked())
            self.assertEqual(page.current_settings()["accepted_audio_languages"], ["sk"])
            page.load_config({TASK_AUDIO_SUBTITLE_CONFIG_KEY: {
                "accepted_audio_languages": ["en-US", "zh-cn", "sw"], "check_script_dates": False,
            }})
            self.assertFalse(page.auto_fix_dates.isEnabled())
            saved = {}
            page.update_config(saved)
            plugin.apply_settings(saved)
            self.assertEqual(plugin.settings["accepted_audio_languages"], ["en", "sw", "zh"])
            self.assertFalse(plugin.settings["check_script_dates"])
            with tempfile.TemporaryDirectory() as root:
                jobs = [dict(label=code, target_dir=root, detected_language=code,
                             task=SimpleNamespace(task_audio_text="nonempty"))
                        for code in ("en-US", "zh-tw", "sw")]
                with patch("app_plugins.builtin.task_audio_subtitle.QtWidgets.QMessageBox") as dialog:
                    self.assertTrue(plugin._confirm_audio_language(jobs, {}))
                    dialog.assert_not_called()
                page.check_language.setChecked(False)
                page.update_config(saved)
                plugin.apply_settings(saved)
                jobs[0]["detected_language"] = "ru"
                with patch("app_plugins.builtin.task_audio_subtitle.QtWidgets.QMessageBox") as dialog:
                    self.assertTrue(plugin._confirm_audio_language(jobs, {}))
                    self.assertIs(plugin._date_preflight(jobs, {}), jobs)
                    dialog.assert_not_called()
        finally:
            page.widget.deleteLater()

    def test_real_date_dialog_default_skips_affected_rows(self):
        with tempfile.TemporaryDirectory() as root:
            parent = QtWidgets.QWidget()
            plugin = TaskAudioSubtitlePlugin()
            plugin.context = SimpleNamespace(parent_widget=parent, log=lambda *_args, **_kwargs: None)
            normal = dict(label="good", target_dir=Path(root)/"good", language="sk",
                          task=SimpleNamespace(task_audio_type="voice", task_audio_text="Vitajte."))
            blocked = dict(label="late", target_dir=Path(root)/"late", language="zh",
                           task=SimpleNamespace(task_audio_type="voice", task_audio_text="今天是11月24日。"))
            def respond():
                dialog = QtWidgets.QApplication.activeModalWidget()
                dialog.defaultButton().click()
            try:
                QtCore.QTimer.singleShot(0, respond)
                with patch("app_plugins.builtin.task_audio_subtitle.review_task_dates",
                           side_effect=lambda *args: review_task_dates(*args, now=datetime(2026, 11, 25))):
                    self.assertEqual(plugin._date_preflight([blocked, normal], {}), [normal])
            finally:
                parent.deleteLater()

    def test_fixes_audio_job_snapshot_and_never_queues_stale_deadline(self):
        with tempfile.TemporaryDirectory() as root:
            plugin = TaskAudioSubtitlePlugin()
            plugin.settings["auto_fix_script_dates"] = True
            plugin.settings["check_audio_language"] = False
            plugin.context = SimpleNamespace(log=lambda *_args, **_kwargs: None, load_config=lambda: {},
                loaded_whisper_model_name=lambda: "base", parent_widget=SimpleNamespace())
            jobs = [
                dict(label="normal", target_dir=Path(root)/"normal", language="zh",
                     task=SimpleNamespace(task_audio_type="voice", task_audio_text="今天为你祷告。")),
                dict(label="fix", target_dir=Path(root)/"fix", language="zh",
                     task=SimpleNamespace(task_audio_type="voice", task_audio_text="今天是11月24日。")),
                dict(label="expired", target_dir=Path(root)/"expired", language="zh",
                     task=SimpleNamespace(task_audio_type="voice", task_audio_text="报名截止11月24日。")),
            ]
            with patch.object(plugin, "_target_jobs", return_value=jobs), \
                 patch.object(plugin, "_confirm_audio_dates", return_value="skip") as confirm, \
                 patch("app_plugins.builtin.task_audio_subtitle.review_task_dates",
                       side_effect=lambda *args: review_task_dates(*args, now=datetime(2026, 11, 25))), \
                 patch.object(plugin.context, "submit_background_task", create=True) as submit:
                plugin.start_audio([0, 1, 2], with_subtitles=True)
            self.assertEqual(confirm.call_args.args[0][0][0]["label"], "expired")
            payload = submit.call_args.kwargs["payload"]
            self.assertEqual([job["label"] for job in payload["jobs"]], ["normal", "fix"])
            self.assertEqual(payload["jobs"][1]["task"]["task_audio_text"], "今天是11月25日。")
            self.assertEqual(jobs[1]["task"].task_audio_text, "今天是11月24日。")
            self.assertTrue(payload["options"]["with_subtitles"])

    def test_worker_rechecks_when_a_queued_script_goes_stale(self):
        with tempfile.TemporaryDirectory() as root:
            plugin = TaskAudioSubtitlePlugin()
            late = dict(label="late", target_dir=Path(root)/"late", language="zh",
                        task=SimpleNamespace(task_audio_type="voice", task_audio_text="今天是11月25日。"))
            ok = dict(label="ok", target_dir=Path(root)/"ok", language="zh",
                      task=SimpleNamespace(task_audio_type="voice", task_audio_text="今天是11月26日。"))
            with patch.object(plugin, "_create_audio", return_value=True) as create, \
                 patch("app_plugins.builtin.task_audio_subtitle.review_task_dates",
                       side_effect=lambda *args: review_task_dates(*args, now=datetime(2026, 11, 26))):
                result = plugin._execute_jobs("audio", [late, ok], {"check_script_dates": True}, lambda *_: None)
            self.assertEqual(result["skipped_date_review"], 1)
            self.assertEqual(result["failed"], 0)
            self.assertIn("待核对日期", result["summary"])
            self.assertFalse(late["target_dir"].exists())
            self.assertEqual(create.call_args.args[0].task_audio_text, ok["task"].task_audio_text)

    def test_audio_operation_uses_requested_filename_and_optional_subtitle(self):
        with tempfile.TemporaryDirectory() as temporary:
            plugin = TaskAudioSubtitlePlugin()
            created_audio = []
            created_subtitles = []

            def create_audio(_task, path, _progress):
                path.write_bytes(b"audio")
                created_audio.append(path)
                return True

            def create_subtitle(path, _task, _language, _options):
                subtitle = Path(path).with_suffix(".srt")
                subtitle.write_text("demo", encoding="utf-8")
                created_subtitles.append(subtitle)
                return "generated", subtitle

            plugin._create_audio = create_audio
            plugin._create_subtitle = create_subtitle
            task = SimpleNamespace(
                task_id="1",
                task_name="Friendly name",
                task_audio_type="demo",
                task_audio_text="hello",
            )
            jobs = [{
                "label": "1 | Friendly name",
                "target_dir": temporary,
                "task": task,
                "language": "en",
            }]
            result = plugin._execute_jobs(
                "audio",
                jobs,
                {"use_task_name": True, "with_subtitles": True},
                lambda *_args: None,
            )

            self.assertEqual(created_audio[0].name, "Friendly name.mp3")
            self.assertEqual(created_subtitles[0].name, "Friendly name.srt")
            self.assertEqual(result["audio_generated"], 1)
            self.assertEqual(result["subtitle_generated"], 1)
            self.assertEqual(result["failed"], 0)
            self.assertEqual(result["failures"], [])

    def test_empty_voice_and_text_are_normal_skips_not_failures(self):
        with tempfile.TemporaryDirectory() as temporary:
            plugin = TaskAudioSubtitlePlugin()
            jobs = []
            for index, (voice, text) in enumerate((("", "hello"), ("demo", ""))):
                jobs.append({"label": str(index), "target_dir": str(Path(temporary) / str(index)),
                             "task": SimpleNamespace(task_audio_type=voice, task_audio_text=text)})
            messages = []
            with patch.object(plugin, "_create_audio") as create, patch.object(plugin, "_create_subtitle") as subtitle:
                result = plugin._execute_jobs("audio", jobs, {"with_subtitles": True}, lambda *args: messages.append(args))
            create.assert_not_called()
            subtitle.assert_not_called()
            self.assertEqual(result["failed"], 0)
            self.assertEqual(result["skipped_no_voice"], 1)
            self.assertEqual(result["skipped_no_text"], 1)
            self.assertEqual(result["failures"], [])
            self.assertTrue(all(len(args) == 1 for args in messages))

    def test_existing_audio_without_voice_still_generates_requested_subtitle(self):
        with tempfile.TemporaryDirectory() as temporary:
            plugin = TaskAudioSubtitlePlugin()
            audio = Path(temporary) / "task_audio.mp3"
            audio.write_bytes(b"existing")
            job = {"target_dir": temporary, "task": SimpleNamespace(task_audio_type="", task_audio_text="hello")}
            with patch.object(plugin, "_create_audio") as create, \
                 patch.object(plugin, "_create_subtitle", return_value=("generated", audio.with_suffix(".srt"))) as subtitle:
                result = plugin._execute_jobs("audio", [job], {"with_subtitles": True}, lambda *_args: None)
            create.assert_not_called()
            subtitle.assert_called_once()
            self.assertEqual(result["audio_existing"], 1)
            self.assertEqual(result["subtitle_generated"], 1)
            self.assertEqual(result["failed"], 0)

    def test_real_errors_remain_failures_and_missing_audio_is_informational(self):
        with tempfile.TemporaryDirectory() as temporary:
            plugin = TaskAudioSubtitlePlugin()
            job = {"label": "demo", "target_dir": temporary,
                   "task": SimpleNamespace(task_audio_type="unknown", task_audio_text="hello")}
            with patch.object(plugin, "_create_audio", side_effect=RuntimeError("API failed")):
                result = plugin._execute_jobs("audio", [job], {}, lambda *_args: None)
            self.assertEqual(result["failed"], 1)
            self.assertIn("API failed", result["failures"][0])
            messages = []
            result = plugin._execute_jobs("subtitle", [job], {}, lambda *args: messages.append(args))
            self.assertEqual(result["missing_audio"], 1)
            self.assertEqual(result["failed"], 0)
            self.assertTrue(all(len(args) == 1 for args in messages))

    def test_partial_batch_keeps_good_files_and_surfaces_failed_task_number(self):
        from model.ElevenLabsSpeech import SpeechTransportFailure
        from model.BackgroundTasks import BackgroundTaskResultError
        from app_plugins.builtin.task_audio_subtitle import run_task_audio_job
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            msg = '配音：ElevenLabs 连不上（ConnectError，已自动重试 2 次）'
            def create(_text, dest, **_kwargs):
                path = Path(dest)
                if path.parent.name == '164':
                    raise SpeechTransportFailure(msg)
                path.write_bytes(b'audio')
                return True
            payload = {'operation': 'audio', 'options': {'with_subtitles': False},
                       'config': {}, 'config_path': '', 'audio_settings': {},
                       'jobs': [{'task': {'task_id': identifier, 'task_audio_voice_id': 'fixture',
                                           'task_audio_text': 'test'}, 'target_dir': str(root / identifier)}
                                for identifier in ('163', '164', '165')]}
            context = SimpleNamespace(is_canceled=lambda: False, log=lambda *_: None, report=lambda *_: None)
            with patch('app_plugins.builtin.task_audio_subtitle.CreateAudioLatest', side_effect=create), \
                    self.assertRaises(BackgroundTaskResultError) as caught:
                run_task_audio_job(payload, context)
            self.assertIn(f'任务 164：{msg}', str(caught.exception))
            result = caught.exception.result
            self.assertEqual(result['audio_generated'], 2)
            self.assertEqual(result['failed'], 1)
            self.assertTrue((root/'163'/'task_audio.mp3').is_file())
            self.assertTrue((root/'165'/'task_audio.mp3').is_file())
            self.assertFalse((root/'164'/'task_audio.mp3').exists())


if __name__ == "__main__":
    unittest.main()
