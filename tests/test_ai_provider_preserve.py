"""Regression for the main settings dialog's fresh/partial config projection."""
import copy
import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch

from qt_compat import QtWidgets
from model.AIProviderKeys import KEYS_CONFIG_KEY, protect_key, read_provider_key
from model.ConfigHotReload import merge_runtime_changes
from PYUI.ai_service_keys_pyui import AIServiceKeysPage


class ProviderPreservationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def page(self, config):
        page = AIServiceKeysPage()
        page.load_config(config)
        self.addCleanup(page.deleteLater)
        return page

    def fixture(self):
        return {KEYS_CONFIG_KEY: {p: protect_key('synthetic-' + p + '-original')
                                 for p in ('openai', 'openrouter', 'groq', 'mistral', 'cloudflare')},
                'unrelated': {'business': 'unchanged'}}

    def test_fresh_projection_keeps_all_existing_providers_even_when_untouched(self):
        config = self.fixture(); page = self.page(config); projected = {}
        page.update_config(projected)
        self.assertEqual(projected[KEYS_CONFIG_KEY], config[KEYS_CONFIG_KEY])

    def test_adding_openrouter_to_fresh_projection_does_not_delete_gpt(self):
        config = self.fixture(); config[KEYS_CONFIG_KEY].pop('openrouter')
        page = self.page(config); page.editors['openrouter'].add_key('synthetic-new-router', '新 Router')
        projected = {}; page.update_config(projected)
        self.assertEqual(projected[KEYS_CONFIG_KEY]['openai'], config[KEYS_CONFIG_KEY]['openai'])
        self.assertEqual(read_provider_key(projected, 'openrouter'), 'synthetic-new-router')

    def test_adding_gpt_to_fresh_projection_does_not_delete_router(self):
        config = self.fixture(); config[KEYS_CONFIG_KEY].pop('openai')
        page = self.page(config); page.editors['openai'].add_key('synthetic-new-gpt', '新 GPT')
        projected = {}; page.update_config(projected)
        self.assertEqual(projected[KEYS_CONFIG_KEY]['openrouter'], config[KEYS_CONFIG_KEY]['openrouter'])

    def test_edit_and_delete_only_change_the_selected_provider(self):
        for operation in ('add', 'delete'):
            with self.subTest(operation=operation):
                config = self.fixture(); page = self.page(config); editor = page.editors['openrouter']
                if operation == 'add': editor.add_key('synthetic-router-second', '第二个')
                else: editor.remove_keys([editor.pool['items'][0]['id']])
                projected = {}; page.update_config(projected)
                for provider in ('openai', 'groq', 'cloudflare', 'mistral'):
                    self.assertEqual(projected[KEYS_CONFIG_KEY][provider], config[KEYS_CONFIG_KEY][provider])
                if operation == 'delete': self.assertNotIn('openrouter', projected[KEYS_CONFIG_KEY])
                else: self.assertEqual(len(projected[KEYS_CONFIG_KEY]['openrouter']['items']), 2)

    def test_main_settings_merge_then_reopen_both_providers_survive(self):
        disk = self.fixture()
        for sequence, provider in enumerate(('openrouter', 'openai', 'openrouter')):
            page = self.page(disk)
            baseline = {}; page.update_config(baseline)
            page.editors[provider].add_key('synthetic-' + provider + '-' + str(sequence), '追加')
            projected = {}; page.update_config(projected)
            merged, conflicts = merge_runtime_changes(baseline, projected, disk, disk)
            self.assertEqual(conflicts, [])
            self.assertIn('openai', merged[KEYS_CONFIG_KEY])
            self.assertIn('openrouter', merged[KEYS_CONFIG_KEY])

    def test_gemini_merged_into_ai_service_keys_preserves_legacy_configs_and_statuses(self):
        legacy = {
            **self.fixture(),
            'gemini_api_key': 'synthetic-legacy-single-gemini',
            'gemini_api_key_statuses': {},
        }
        page = self.page(legacy)
        page.select_provider('gemini')
        self.assertEqual(page.service.currentData(), 'gemini')
        self.assertEqual(page.gemini_editor.keys(), ['synthetic-legacy-single-gemini'])
        projected = {}
        page.update_config(projected)
        self.assertEqual(projected['gemini_api_keys'], ['synthetic-legacy-single-gemini'])
        self.assertIn('gemini_api_key_statuses', projected)
        self.assertEqual(projected[KEYS_CONFIG_KEY], legacy[KEYS_CONFIG_KEY])

        cleared = {
            **self.fixture(),
            'gemini_api_keys': [],
            'gemini_api_key': 'synthetic-legacy-single-gemini',
            'gemini_api_key_statuses': {},
        }
        cleared_page = self.page(cleared)
        self.assertEqual(cleared_page.gemini_editor.keys(), [])
        cleared_projected = {}
        cleared_page.update_config(cleared_projected)
        self.assertEqual(cleared_projected['gemini_api_keys'], [])

    def test_editing_gemini_keys_in_ai_service_keys_does_not_disturb_other_providers(self):
        config = {**self.fixture(), 'gemini_api_keys': ['synthetic-gemini-1']}
        page = self.page(config)
        page.gemini_editor.key_edit.setText('synthetic-gemini-2')
        page.gemini_editor.add_keys()
        projected = {}
        page.update_config(projected)
        self.assertEqual(projected['gemini_api_keys'], ['synthetic-gemini-1', 'synthetic-gemini-2'])
        self.assertEqual(projected[KEYS_CONFIG_KEY], config[KEYS_CONFIG_KEY])

    def test_external_other_provider_change_is_preserved_by_main_settings_merge(self):
        disk = self.fixture(); page = self.page(disk); baseline = {}; page.update_config(baseline)
        page.editors['openrouter'].add_key('synthetic-router-second', '第二个')
        projected = {}; page.update_config(projected)
        external = copy.deepcopy(disk); external[KEYS_CONFIG_KEY]['openai'] = protect_key('synthetic-external-gpt')
        merged, conflicts = merge_runtime_changes(baseline, projected, disk, external)
        self.assertEqual(conflicts, [])
        self.assertEqual(merged[KEYS_CONFIG_KEY]['openai'], external[KEYS_CONFIG_KEY]['openai'])

    def test_existing_unknown_provider_is_not_dropped(self):
        config = self.fixture(); config[KEYS_CONFIG_KEY]['future-provider'] = {'opaque': 'preserve'}
        page = self.page(config); projected = {}; page.update_config(projected)
        self.assertEqual(projected[KEYS_CONFIG_KEY], config[KEYS_CONFIG_KEY])

    def test_empty_untouched_settings_do_not_create_a_key_collection(self):
        page = self.page({}); projected = {}; page.update_config(projected)
        self.assertNotIn(KEYS_CONFIG_KEY, projected)

    def test_invalid_saved_slot_does_not_block_or_overwrite_other_providers(self):
        bad_slot = {'version': 200, 'future': 'preserve'}
        config = {KEYS_CONFIG_KEY: {'groq': bad_slot}}
        page = self.page(config)
        self.assertFalse(page.editors['groq'].isEnabled())
        page.editors['openai'].add_key('synthetic-openai', 'GPT')
        projected = {}
        page.update_config(projected)
        self.assertEqual(projected[KEYS_CONFIG_KEY]['groq'], bad_slot)
        self.assertEqual(read_provider_key(projected, 'openai'), 'synthetic-openai')

    def test_removing_last_key_survives_the_settings_merge(self):
        disk = {KEYS_CONFIG_KEY: {'openai': protect_key('synthetic-gpt')}}
        page = self.page(disk)
        before, after = {}, {}
        page.update_config(before)
        editor = page.editors['openai']
        editor.remove_keys([editor.pool['active']])
        page.update_config(after)
        merged, conflicts = merge_runtime_changes(before, after, disk, disk)
        self.assertEqual(merged[KEYS_CONFIG_KEY], {})
        self.assertEqual(conflicts, [])

    def test_real_program_settings_save_keeps_other_keys_on_disk(self):
        from PYUI.main_setting_pyui import MainSettingDialog
        from model.AppDataStorage import data_file
        config = self.fixture()
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'config.json'; data_file(path).write_json(config)
            with patch('PYUI.main_setting_pyui.CONFIG_PATH', str(path)):
                dialog = MainSettingDialog()
                try:
                    self.assertIsNone(dialog.plugin_host)
                    dialog.focus_ai_service_keys('openrouter')
                    page = dialog.ai_service_keys
                    self.assertIs(dialog.settingTabWidget.currentWidget(), page)
                    self.assertEqual(page.service.currentData(), 'openrouter')
                    self.assertEqual(page.editors['openai'].pool['items'][0]['encrypted'],
                                     config[KEYS_CONFIG_KEY]['openai'])
                    page.editors['openrouter'].add_key('synthetic-added-router', '新增')
                    self.assertTrue(dialog.save_config())
                    saved = data_file(path).read_json()
                    self.assertEqual(saved[KEYS_CONFIG_KEY]['openai'], config[KEYS_CONFIG_KEY]['openai'])
                    self.assertEqual(len(saved[KEYS_CONFIG_KEY]['openrouter']['items']), 2)
                finally:
                    dialog.deleteLater()
