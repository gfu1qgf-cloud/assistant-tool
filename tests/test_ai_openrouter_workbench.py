import threading
import unittest
from decimal import Decimal
from unittest.mock import patch

from qt_compat import QtCore, QtWidgets
from model.OpenRouterCatalog import endpoint_quotes, estimate_text, priced_route, text_models
from tests import test_ai_model_client as base
from tests import test_ai_openrouter_video as video_cases
from app_plugins.builtin.ai_model_client.video_pricing import comparable_price
from app_plugins.builtin.ai_model_client.video_service import VideoJobs
from app_plugins.builtin.ai_model_client.video_ui import VideoDialog


def sample_chat():
    return text_models([{
        'id': 'google/example', 'name': 'Example', 'context_length': 9000,
        'architecture': {'input_modalities': ['text'], 'output_modalities': ['text']},
        'endpoints': ['/api/v1/chat/completions'],
        'pricing': {'prompt': '0.000001', 'completion': '0.000002'},
    }])[0]


class CatalogTests(unittest.TestCase):
    def test_endpoint_rates_are_already_discounted_and_routing_uses_per_million(self):
        data = {'data': {'endpoints': [{
            'tag': 'provider/fp8', 'pricing': {'prompt': '0.0000005', 'completion': '0.000001', 'discount': 0.5}
        }]}}
        with patch('model.OpenRouterCatalog.get_public', return_value=data):
            offer = endpoint_quotes('google/example', base.Job())[0]
        self.assertEqual(offer['discount'], Decimal('.5'))
        self.assertEqual(estimate_text(offer['pricing'], 2000, 1000), Decimal('.002'))
        self.assertEqual(priced_route('google/example', offer),
                         {'only': ['provider/fp8'], 'max_price': {'prompt': .5, 'completion': 1}})
        self.assertEqual(priced_route('google/another', offer), {})

    def test_comparison_preserves_time_shape_sound_and_reference_frames(self):
        veo, grok, seed = video_cases.catalog()
        params = video_cases.parameters()
        self.assertEqual(comparable_price(grok, params, ['first_frame'])[0], Decimal('.562'))
        self.assertEqual(comparable_price(seed, params)[0], Decimal('1.2096'))
        pixels = dict(size='1280x720', duration=8, generate_audio=True)
        self.assertEqual(comparable_price(veo, pixels)[0], Decimal('3.2'))
        for model, values, frames in (
                (seed, {**params, 'aspect_ratio': '1:1'}, []),
                (grok, {**params, 'duration': 5}, []),
                ({**grok, 'audio': False}, params, []),
                ({**grok, 'frames': ['first_frame']}, params, ['last_frame']),
                ({**grok, 'skus': {}}, params, [])):
            with self.subTest(model=model['id'], params=values, frames=frames):
                price, reason = comparable_price(model, values, frames)
                self.assertIsNone(price)
                self.assertTrue(reason)


class WorkbenchTests(unittest.TestCase):
    setUpClass = base.UITests.__dict__['setUpClass']
    setUp = base.UITests.setUp
    tearDown = base.UITests.tearDown
    wait = base.UITests.wait

    def test_video_price_sort_keeps_unknown_last_and_selected_settings(self):
        video = self.dialog.open_video()
        veo, grok, seed = video_cases.catalog()
        unknown = {**grok, 'id': 'x-ai/unpriced', 'skus': {}}
        video.fill_models([veo, grok, seed, unknown])
        video.duration.setCurrentIndex(video.duration.findData(8))
        video.resolution.setCurrentText('720p')
        video.aspect.setCurrentText('16:9')

        def ids():
            return [video.model_table.item(row, 0).data(QtCore.Qt.ItemDataRole.UserRole)
                    for row in range(video.model_table.rowCount())]

        with patch('requests.sessions.Session.request') as request:
            video.model_sort.setCurrentIndex(video.model_sort.findData('low'))
            self.assertEqual(ids(), [m['id'] for m in (grok, seed, veo, unknown)])
            self.assertTrue(video.model_table.item(0, 1).text().startswith('US$0.56'))
            self.assertTrue(video.model_table.item(3, 1).text().startswith('无法估算'))
            video.model_sort.setCurrentIndex(video.model_sort.findData('high'))
            self.assertEqual(ids(), [m['id'] for m in (veo, seed, grok, unknown)])
            self.assertEqual(video.selected_model()['id'], veo['id'])
            self.assertEqual(video.params(), video_cases.parameters())
            video.audio.setChecked(False)
            self.wait(lambda: '无声' in video.comparison_note.text())
            self.assertTrue(video.model_table.item(0, 1).text().startswith('US$1.60'))
            request.assert_not_called()

        video.close()
        reopened = VideoDialog(self.context, VideoJobs(base.ChatStore(video.jobs.store.root)))
        try:
            reopened.fill_models([veo, grok, seed, unknown])
            self.assertEqual(reopened.model_sort.currentData(), 'high')
        finally:
            reopened.close()

    def test_video_compare_supports_both_price_directions_and_handoff_from_sorted_rows(self):
        chat = self.dialog
        veo, grok, seed = video_cases.catalog()
        unknown = {**grok, 'id': 'x-ai/unpriced', 'durations': [4, 6]}
        models = [unknown, veo, grok, seed]
        video = chat.open_video()
        video.fill_models(models)
        video.model_sort.setCurrentIndex(video.model_sort.findData('low'))

        with patch('app_plugins.builtin.ai_model_client.deals_ui.read_catalog',
                   return_value=([], models, {}, 0)):
            compare = chat.open_deals()
            self.wait(lambda: compare.handle is None)
        compare.sort.setCurrentIndex(1)
        compare.kind.setCurrentIndex(1)
        compare.scope.setCurrentIndex(1)
        self.assertEqual(compare.sort.currentIndex(), 1)
        self.assertEqual(compare.table.item(0, 4).text(), 'US$0.56')
        self.assertEqual(compare.table.item(3, 4).text(), '无法估算')
        self.assertIn('8 秒', compare.video_basis.text())
        compare.sort.setCurrentIndex(3)
        self.assertEqual(compare.table.item(0, 4).text(), 'US$3.20')
        self.assertEqual(compare.table.item(3, 4).text(), '无法估算')
        compare.search.setText(seed['id'])
        compare.apply_selected()
        self.assertEqual(video.selected_model()['id'], seed['id'])
        self.assertIs(chat.tabs.currentWidget(), chat.tab_pages['video'])

    def test_tabs_reuse_embedded_pages(self):
        chat = self.dialog
        chat.input.setPlainText('我的草稿')
        group = chat.open_group_chat()
        video = chat.open_video()
        balance = chat.open_balance()
        for page, key in ((group, 'group'), (video, 'video'), (balance, 'balance')):
            self.assertFalse(page.isWindow())
            self.assertIs(page.parentWidget(), chat.tab_pages[key])
        self.assertIs(group, chat.open_group_chat())
        self.assertIs(video, group.open_video())
        self.assertIs(balance, group.open_balance())
        chat.tabs.setCurrentWidget(chat.tab_pages['chat'])
        self.assertEqual(chat.input.toPlainText(), '我的草稿')

    def test_tab_switch_keeps_group_alive(self):
        group = self.dialog.open_group_chat()
        started, release = threading.Event(), threading.Event()
        group._group_consent_signature = None
        group.consent = True
        group.group_config['round_limit'] = 1
        for member in group.group_config['members']:
            member.update(provider='mistral', model='mistral-small-latest')
        group.group_config['members'] = group.group_config['members'][:2]
        group.input.setPlainText('继续处理这条对话')
        calls = []

        def chat_response(*args, **kwargs):
            calls.append(1)
            started.set()
            release.wait(3)
            return base.UITests.result(self)

        try:
            with patch.object(group.client, 'chat', side_effect=chat_response):
                group.send()
                self.wait(started.is_set)
                self.dialog.tabs.setCurrentWidget(self.dialog.tab_pages['chat'])
                release.set()
                self.wait(lambda: group.handle is None and group._group_plan is None)
        finally:
            release.set()
        self.assertEqual(len(calls), 2)

    def test_workbench_menu_stays_visible_and_targets_the_selected_conversation(self):
        chat = self.dialog
        menu = chat.layout().menuBar()
        conversation = menu.actions()[0].menu()
        new = next(action for action in conversation.actions() if action.text() == '新建对话')
        group = chat.open_group_chat()
        self.assertTrue(menu.isVisible())
        self.assertFalse(group.chat_menu.isVisible())
        self.assertEqual(conversation.title(), '群聊对话')
        with patch.object(group, 'new_conversation') as create_group:
            new.trigger()
            create_group.assert_called_once_with()

        with patch('app_plugins.builtin.ai_model_client.ui.is_offline', return_value=True):
            for key in ('video', 'deals', 'balance', 'chat', 'group'):
                chat.tabs.setCurrentWidget(chat.tab_pages[key])
                self.assertTrue(menu.isVisible(), key)
                self.assertIs(chat.layout().menuBar(), menu)

        chat.open_video()
        self.assertEqual(conversation.title(), '聊天对话')
        old_id = chat.current_id
        new.trigger()
        self.assertIs(chat.tabs.currentWidget(), chat.tab_pages['chat'])
        self.assertNotEqual(chat.current_id, old_id)

    def test_compare_applies_model_to_chat_without_sending(self):
        chat = self.dialog
        row = sample_chat()
        offer = {'model': row['id'], 'tag': 'provider/fp8', 'discount': Decimal('.5'),
                 'pricing': {'prompt': Decimal('.0000005'), 'completion': Decimal('.000001'),
                             'request': None, 'image': None}}
        chat.input.setPlainText('保留草稿')
        with patch('app_plugins.builtin.ai_model_client.deals_ui.read_catalog',
                   return_value=([row], [], {row['id']: [offer]}, 0)):
            tab = chat.open_deals()
            self.wait(lambda: tab.handle is None)
        self.assertFalse(tab.isWindow())
        self.assertEqual(tab.table.item(0, 4).text(), '$0.002')
        with patch.object(chat.client, 'chat') as send:
            with patch.object(QtWidgets.QMessageBox, 'question', return_value=QtWidgets.QMessageBox.StandardButton.Yes):
                tab.apply_selected()
            send.assert_not_called()
        self.assertIs(chat.tabs.currentWidget(), chat.tab_pages['chat'])
        self.assertEqual(chat.input.toPlainText(), '保留草稿')
        self.assertEqual(chat.model_id(), row['id'])
        self.assertEqual(chat.request_options()['openrouter_offer']['tag'], 'provider/fp8')
        chat.model.setCurrentText('google/another')
        self.assertIsNone(chat.active_offer())

    def test_video_switch_inherits_compatible_parameters_then_restores_each_model(self):
        video = self.dialog.open_video()
        models = video_cases.catalog()
        video.fill_models(models)
        video.duration.setCurrentIndex(video.duration.findData(8))
        video.resolution.setCurrentText('720p')
        video.aspect.setCurrentText('9:16')
        video.audio.setChecked(False)
        video.model_table.selectRow(1)
        self.assertEqual(video.params(), {'duration': 8, 'resolution': '720p',
                                         'aspect_ratio': '9:16', 'generate_audio': True})
        video.duration.setCurrentIndex(video.duration.findData(6))
        video.model_table.selectRow(0)
        self.assertEqual(video.params()['duration'], 8)
        self.assertFalse(video.params()['generate_audio'])
        video.model_table.selectRow(1)
        self.assertEqual(video.params()['duration'], 6)
        video.model_table.selectRow(2)
        self.assertEqual(video.params()['size'], '720x1280')
        video.close()
        reopened = VideoDialog(self.context, VideoJobs(base.ChatStore(video.jobs.store.root)))
        try:
            reopened.fill_models(models)
            reopened.model_table.selectRow(0)
            self.assertEqual(reopened.params()['duration'], 8)
            reopened.model_table.selectRow(1)
            self.assertEqual(reopened.params()['duration'], 6)
        finally:
            reopened.close()

    def test_video_handoff_adjusts_only_unsupported_duration(self):
        chat = self.dialog
        video = chat.open_video()
        models = video_cases.catalog()
        models[1]['durations'] = [4, 6]
        video.fill_models(models)
        video.duration.setCurrentIndex(video.duration.findData(8))
        video.resolution.setCurrentText('720p')
        video.aspect.setCurrentText('9:16')
        video.audio.setChecked(False)
        video.prompt.setPlainText('在视频分页保留描述')
        with patch('app_plugins.builtin.ai_model_client.deals_ui.read_catalog',
                   return_value=([], models, {}, 0)):
            compare = chat.open_deals()
            self.wait(lambda: compare.handle is None)
        compare.kind.setCurrentIndex(1)
        compare.scope.setCurrentIndex(1)
        compare.search.setText(models[1]['id'])
        compare.apply_selected()
        self.assertIs(chat.tabs.currentWidget(), chat.tab_pages['video'])
        self.assertEqual(video.params(), {'duration': 6, 'resolution': '720p',
                                         'aspect_ratio': '9:16', 'generate_audio': True})
        self.assertIn('时长改为 6 秒', video.parameter_hint.text())
        self.assertEqual(video.prompt.toPlainText(), '在视频分页保留描述')
