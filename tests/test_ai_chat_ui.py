"""Regression checks for visible text, message cards and reading position."""
import re
import unittest
from pathlib import Path
from unittest.mock import patch
from qt_compat import QtCore, QtGui, QtTest
from tests import test_ai_model_client as base
from app_plugins.builtin.ai_model_client.rendering import message_html
from app_plugins.builtin.ai_model_client.rendering import _qt_markdown
from app_plugins.builtin.ai_model_client.ui import StreamBuffer


class ChatUITests(unittest.TestCase):
    setUpClass = base.UITests.__dict__['setUpClass']
    setUp = base.UITests.setUp
    tearDown = base.UITests.tearDown
    wait = base.UITests.wait
    result = base.UITests.result

    def answer(self, text, prompt='测试问题'):
        request = self.store.begin_request(self.dialog.current_id, prompt, [], 'mistral', 'test-model')
        self.store.complete_request(self.dialog.current_id, request, {**self.result(), 'text': text})
        self.dialog.render_transcript()
        for _ in range(8):
            self.app.processEvents()
        return self.dialog.transcript.cards[self.store.messages(self.dialog.current_id)[-1]['id']]

    def test_thematic_breaks_do_not_consume_the_answer_as_front_matter(self):
        for prefix in ('---\n', '\n---\n', '\ufeff---\r\n'):
            original = prefix + '\n第一段正文。\n\n**第二段正文。**\n\n---\n\n后记。'
            doc = QtGui.QTextDocument()
            doc.setHtml(message_html(original))
            self.assertEqual(''.join(re.findall('[\u4e00-\u9fff]', doc.toPlainText())), '第一段正文第二段正文后记')
        for literal in ('    ---\n    正文', '\t---\n\t正文', '```\n---\n正文\n---\n```'):
            self.assertEqual(_qt_markdown(literal), literal)

    def test_raw_view_and_copy_preserve_every_character(self):
        raw = '---\n\n## 标题\n\n**这是正文**\n\n---\n\n最后一段。'
        card = self.answer(raw)
        self.assertIn('这是正文', card.body.toPlainText())
        card.raw_button.setChecked(True)
        self.assertEqual(card.body.toPlainText(), raw)
        with patch('app_plugins.builtin.ai_model_client.chat_view.set_internal_clipboard_text') as copied:
            card.copy_text()
            copied.assert_called_once_with(raw)
        self.assertEqual(self.store.messages(self.dialog.current_id)[-1]['text'], raw)

    def test_clipboard_export_uses_the_complete_current_branch(self):
        dialog = self.dialog
        original = self.answer('原分支回答', prompt='当前问题')
        identifier = dialog.current_id
        prompt = self.store.begin_request(identifier, '', [], 'mistral', 'test', regenerate_id=original.row['id'])
        raw = '**新分支回答**\n\n```python\nprint(123)\n```'
        self.store.complete_request(identifier, prompt, {**self.result(), 'text': raw})
        action = next(action for action in dialog.conversation_menu.actions() if action.text() == '导出到剪贴板')
        with patch('app_plugins.builtin.ai_model_client.ui.set_internal_clipboard_text') as copy:
            action.trigger()
        copy.assert_called_once_with(self.store.export_text(identifier))
        exported = copy.call_args.args[0]
        self.assertIn('当前问题', exported)
        self.assertIn(raw, exported)
        self.assertNotIn('原分支回答', exported)
        self.assertIn('已复制到剪贴板', dialog.status.text())

    def test_private_clipboard_export_writes_no_file(self):
        dialog = self.dialog.open_private_chat()
        store = dialog.store
        identifier = dialog.current_id
        prompt = store.begin_request(identifier, '无痕问题', [], 'mistral', 'test')
        store.complete_request(identifier, prompt, {**self.result(), 'text': '无痕回答'})
        action = next(action for action in dialog.conversation_menu.actions() if action.text() == '导出到剪贴板')
        with patch('app_plugins.builtin.ai_model_client.ui.data_file') as write_file, \
             patch('app_plugins.builtin.ai_model_client.ui.set_internal_clipboard_text') as copy:
            action.trigger()
        copy.assert_called_once_with(store.export_text(identifier))
        write_file.assert_not_called()
        self.assertIn('系统剪贴板可能保留', dialog.status.text())
        dialog.close()
        self.assertTrue(store.closed)

    def test_card_content_grows_and_last_line_remains_visible(self):
        card = self.answer('\n\n'.join('第%d段的正文。' % i for i in range(100)) + '\n\n这是最后一句。')
        self.app.processEvents()
        body = card.body
        last = body.document().find('这是最后一句。')
        self.assertFalse(last.isNull())
        rect = body.cursorRect(last)
        self.assertGreater(body.height(), 1000)
        self.assertLessEqual(rect.bottom(), body.viewport().height())
        self.assertEqual(body.verticalScrollBar().maximum(), 0)

    def test_stream_does_not_jump_when_reading_history(self):
        self.answer('\n\n'.join('历史段落%d。' % i for i in range(60)))
        prompt = self.store.begin_request(self.dialog.current_id, '继续', [], 'mistral', 'test')
        self.dialog.stream = StreamBuffer()
        self.dialog.operation = {'conversation': self.dialog.current_id, 'prompt_id': prompt}
        self.dialog.render_transcript()
        self.app.processEvents()
        self.dialog.started = __import__('time').monotonic()
        bar = self.dialog.transcript.verticalScrollBar()
        bar.setValue(100)
        before = bar.value()
        self.dialog.stream.append('新回答。\n\n' * 50)
        self.dialog.show_stream()
        for _ in range(4):
            self.app.processEvents()
        self.assertLessEqual(abs(bar.value() - before), 2)
        self.assertIn('新回答。', self.dialog.transcript.cards['stream'].body.toPlainText())
        self.dialog.jump_to_latest()
        self.assertEqual(bar.value(), bar.maximum())
        self.dialog.stream = self.dialog.operation = None

    def test_search_filters_titles_without_touching_messages(self):
        first = self.dialog.current_id
        self.store.update(first, title='可检索的对话')
        self.dialog.new_conversation()
        self.dialog.history_search.setText('可检索')
        self.dialog.reload_history()
        visible = [self.dialog.history.item(i).data(QtCore.Qt.ItemDataRole.UserRole)
                   for i in range(self.dialog.history.count()) if not self.dialog.history.item(i).isHidden()]
        self.assertEqual(visible, [first])
        self.assertEqual(self.store.get(first)['title'], '可检索的对话')

    def test_history_search_matches_saved_body_and_jumps_between_messages(self):
        dialog = self.dialog
        original = dialog.current_id
        earlier = self.answer('第一处单元测试关键词。 ' + '\n\n'.join(f'段落{i}' for i in range(90)))
        earlier_id = earlier.row['id']
        later = self.answer('**单元测试关键词**出现在第二条。')
        later_id = later.row['id']
        dialog.new_conversation()
        other = dialog.current_id
        dialog.input.setPlainText('这段要保留在草稿里')
        dialog.sidebar.hide()
        dialog.input.setFocus()
        QtTest.QTest.keyClick(dialog.input, QtCore.Qt.Key.Key_F, QtCore.Qt.KeyboardModifier.ControlModifier)
        self.wait(lambda: dialog.history_search.hasFocus())
        dialog.history_search.setText('单元测试关键词')
        self.wait(lambda: not dialog.history_search_timer.isActive())
        self.assertEqual(dialog.current_id, other)
        visible = [dialog.history.item(i).data(QtCore.Qt.ItemDataRole.UserRole)
                   for i in range(dialog.history.count()) if not dialog.history.item(i).isHidden()]
        self.assertEqual(visible, [original])
        QtTest.QTest.keyClick(dialog.history_search, QtCore.Qt.Key.Key_Return)
        view = dialog.transcript
        self.wait(lambda: view._highlighted_match == later_id)
        highlighted = view.cards[later_id].body.extraSelections()
        self.assertEqual(highlighted[0].cursor.selectedText(), '单元测试关键词')
        at_later = view.verticalScrollBar().value()
        self.assertIn('1/2', dialog.history_find_status.text())
        dialog.history_older.click()
        self.wait(lambda: view._highlighted_match == earlier_id)
        self.assertLess(view.verticalScrollBar().value(), at_later)
        self.assertEqual(self.store.get(other)['draft'], '这段要保留在草稿里')
        self.assertFalse(dialog.history_older.isEnabled())
        dialog.history_newer.click()
        self.wait(lambda: view._highlighted_match == later_id)
        dialog.history_search.clear()
        self.assertFalse(view.cards[later_id].body.extraSelections())
        self.assertTrue(dialog.history_find_bar.isHidden())
        self.assertTrue(all(not dialog.history.item(i).isHidden() for i in range(dialog.history.count())))

    def test_search_follows_active_branch_until_switched(self):
        dialog = self.dialog
        old = self.answer('原回答包含 Straße 和旧答案独有词。')
        old_prompt = old.row['parent_id']
        new_prompt = self.store.begin_request(dialog.current_id, '新问题', [], 'mistral', 'test-model',
                                              edit_id=old_prompt)
        self.store.complete_request(dialog.current_id, new_prompt, {**self.result(), 'text': '新答案独有词'})
        dialog.render_transcript()
        dialog.history_search.setText('STRASSE')
        self.wait(lambda: not dialog.history_search_timer.isActive())
        self.assertIn('没有匹配', dialog.history_find_status.text())
        current = dialog.current_id
        dialog.switch_branch(old_prompt)
        self.assertEqual(dialog.current_id, current)
        self.assertIn('1 条消息', dialog.history_find_status.text())
        self.assertNotIn('没有匹配', dialog.history_find_status.text())
        dialog.history_search.setText('旧答案独有词')
        dialog.first_history_match()
        self.wait(lambda: dialog.transcript._highlighted_match == old.row['id'])

    def test_private_search_has_no_cross_chat_content_and_clears_on_close(self):
        self.answer('普通窗口中的检索词')
        private = self.dialog.open_private_chat()
        identifier = private.current_id
        prompt = private.store.begin_request(identifier, '只存在于无痕聊天的词', [], 'mistral', 'test')
        private.store.complete_request(identifier, prompt, {**self.result(), 'text': '无痕回答可检索'})
        private.render_transcript()
        private.history_search.setText('普通窗口中的检索词')
        self.wait(lambda: not private.history_search_timer.isActive())
        self.assertIn('没有匹配', private.history_find_status.text())
        private.history_search.setText('无痕回答可检索')
        private.first_history_match()
        self.wait(lambda: private.transcript._highlighted_match is not None)
        self.assertEqual(self.store.search_messages('无痕回答可检索'), {})
        private.close()
        self.assertTrue(private.store.closed)

    def test_group_search_stays_in_the_group_tab(self):
        group = self.dialog.open_group_chat()
        prompt = group.store.begin_request(group.current_id, '群聊专属检索词', [], 'mistral', 'test')
        group.render_transcript()
        group.history_search.setText('群聊专属检索词')
        group.first_history_match()
        self.wait(lambda: group.transcript._highlighted_match == prompt)
        self.assertIs(self.dialog.tabs.currentWidget(), self.dialog.tab_pages['group'])
        self.assertEqual(self.store.search_messages('群聊专属检索词'), {})

    def test_visible_cards_block_external_resources(self):
        card = self.answer('![image](https://example.com/track.png)\n\n<script>literal</script>')
        self.assertIn('<script>literal</script>', card.body.toPlainText())
        for url in ('https://example.com/track.png', 'file:///C:/private.png', 'data:image/png;base64,AA'):
            self.assertIsNone(card.body.loadResource(2, QtCore.QUrl(url)))

    def test_user_bubble_is_on_right_and_assistant_on_left(self):
        assistant = self.answer('这是助手的回复。', prompt='你好')
        for _ in range(8):
            self.app.processEvents()
        view = self.dialog.transcript
        user = next(card for card in view.cards.values() if card.row['role'] == 'user')
        self.assertGreater(user.geometry().left(), assistant.geometry().left())
        self.assertEqual(assistant.geometry().left(), 0)
        self.assertLess(user.width(), view.column.width())


if __name__ == '__main__':
    unittest.main()
