import unittest
from unittest.mock import patch

from tests import test_ai_model_client as base
from tests import test_ai_openrouter_video as video_cases
from app_plugins.builtin.ai_model_client.settings import ClientSettingsPage
from app_plugins.builtin.ai_model_client.video_service import VideoJobs
from app_plugins.builtin.ai_model_client.video_ui import VideoDialog


class SettingsPersistenceTests(unittest.TestCase):
    setUpClass = base.UITests.__dict__['setUpClass']
    setUp = base.UITests.setUp
    tearDown = base.UITests.tearDown
    wait = base.UITests.wait

    def test_chat_close_reopen_and_new_chat_keep_parameters(self):
        dialog = self.dialog
        dialog.provider.setCurrentIndex(dialog.provider.findData('mistral'))
        dialog.model.setCurrentText('mistral-small-latest')
        dialog.rounds.setValue(7)
        dialog.maximum.setValue(2048)
        dialog.streaming.setChecked(False)
        dialog.advanced.search_limit.setValue(4)
        dialog.options_button.setChecked(True)
        dialog.system.setPlainText('Only this conversation has this instruction')
        dialog.input.setPlainText('Personal draft')
        dialog.close()
        reopened = base.AIClientDialog(self.context, base.ChatStore(self.store.root))
        try:
            self.assertEqual(reopened.current_id, dialog.current_id)
            self.assertEqual(reopened.input.toPlainText(), 'Personal draft')
            self.assertTrue(reopened.options_button.isChecked())
            reopened.new_conversation()
            self.assertEqual(reopened.model_id(), 'mistral-small-latest')
            self.assertEqual(reopened.rounds.value(), 7)
            self.assertEqual(reopened.maximum.value(), 2048)
            self.assertEqual(reopened.advanced.search_limit.value(), 4)
            self.assertFalse(reopened.streaming.isChecked())
            self.assertEqual(reopened.system.toPlainText(), '')
            self.assertEqual(reopened.input.toPlainText(), '')
        finally:
            reopened.close()

    def test_empty_history_keeps_controls_without_conversation_content(self):
        dialog = self.dialog
        dialog.provider.setCurrentIndex(dialog.provider.findData('mistral'))
        dialog.model.setCurrentText('mistral-small-latest')
        dialog.maximum.setValue(2048)
        dialog.system.setPlainText('Erase this system prompt')
        dialog.input.setPlainText('Erase this draft')
        dialog.save_draft()
        identifier = dialog.current_id
        dialog.close()
        self.store.purge_conversation(identifier)
        dialog.current_id = None
        reopened = base.AIClientDialog(self.context, base.ChatStore(self.store.root))
        try:
            self.assertEqual(reopened.model_id(), 'mistral-small-latest')
            self.assertEqual(reopened.maximum.value(), 2048)
            self.assertEqual(reopened.system.toPlainText(), '')
            self.assertEqual(reopened.input.toPlainText(), '')
            prefs = (self.store.root / 'panel-preferences.json').read_text(encoding='utf-8')
            self.assertNotIn('Erase this', prefs)
            self.assertNotIn(identifier, prefs)
        finally:
            reopened.close()

    def test_group_inherits_roster_without_changing_ordinary_chat_defaults(self):
        self.dialog.rounds.setValue(11)
        group = self.dialog.open_group_chat()
        group.group_config['round_limit'] = 3
        group.group_config['members'][0]['name'] = '观察员'
        group.maximum.setValue(3072)
        group.new_conversation()
        self.assertEqual(group.group_config['round_limit'], 3)
        self.assertEqual(group.group_config['members'][0]['name'], '观察员')
        self.assertEqual(group.maximum.value(), 3072)
        self.assertEqual(self.dialog.rounds.value(), 11)

    def test_regular_video_restores_selection_and_budget_from_catalog(self):
        dialog = self.dialog.open_video()
        models = video_cases.catalog()
        dialog.fill_models(models)
        dialog.model_table.selectRow(1)
        dialog.duration.setCurrentIndex(dialog.duration.findData(8))
        dialog.resolution.setCurrentText('720p')
        dialog.audio.setChecked(False)
        dialog.budget.setValue(2.75)
        dialog.auto.setChecked(False)
        dialog.prompt.setPlainText('This prompt is not a preference')
        params = dialog.params()
        dialog.close()
        reopened = VideoDialog(self.context, VideoJobs(base.ChatStore(dialog.jobs.store.root)))
        try:
            reopened.fill_models(models)
            self.assertEqual(reopened.selected_model()['id'], models[1]['id'])
            self.assertEqual(reopened.params(), params)
            self.assertEqual(reopened.budget.value(), 2.75)
            self.assertFalse(reopened.auto.isChecked())
            self.assertEqual(reopened.prompt.toPlainText(), '')
        finally:
            reopened.close()

    def test_private_windows_skip_preference_files(self):
        private = self.dialog.open_private_chat()
        with patch('app_plugins.builtin.ai_model_client.preferences.data_file') as open_file:
            private.rounds.setValue(4)
            private.save_draft()
            private.options_button.setChecked(True)
            video = private.open_video()
            video.budget.setValue(3)
            video.close()
            private.close()
        open_file.assert_not_called()

    def test_main_settings_projection_retains_font_and_other_plugin_preferences(self):
        page = ClientSettingsPage(self.context)
        page.load_config({'ai_model_client': {'chat_font_px': 21, 'unrelated_setting': 'preserve'}})
        projected = {}
        page.update_config(projected)
        self.assertEqual(projected['ai_model_client']['chat_font_px'], 21)
        self.assertEqual(projected['ai_model_client']['unrelated_setting'], 'preserve')
