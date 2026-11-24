"""High-credit backups never consume credits without timely explicit consent."""
import copy
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from qt_compat import QtCore, QtWidgets
from qt_compat import QtTest

import test_flow_credit_cooldown as fixtures
from flow_reference_fixtures import upload_receipt
from app_plugins.builtin.flow_assistant.credit_cache import with_balance, restore_balance
from app_plugins.builtin.flow_assistant.credit_policy import debit_balance
from app_plugins.builtin.flow_assistant.high_credit import (allowed, is_high, record, note_normal_spend)
from app_plugins.builtin.flow_assistant.high_credit_ui import HighCreditConfirmation
from app_plugins.builtin.flow_assistant.store import QueueStore, choose_client
from app_plugins.builtin.flow_assistant.policy import capable
from app_plugins.builtin.flow_assistant.image_affinity import dispatch_order
from app_plugins.builtin.flow_assistant.plugin import FlowAssistantPlugin
from app_plugins.builtin.flow_assistant.timing import value


class HighCreditTests(unittest.TestCase):
    setUpClass = fixtures.CreditCooldownTests.__dict__['setUpClass']
    setUp = fixtures.CreditCooldownTests.setUp
    service = fixtures.CreditCooldownTests.service
    jobs = fixtures.CreditCooldownTests.jobs
    client = fixtures.CreditCooldownTests.client
    browser = fixtures.CreditCooldownTests.browser
    observe = fixtures.CreditCooldownTests.observe

    def queue(self, service, count=4):
        service.store.enqueue(self.jobs(duration=8, count=count, budget=0))
        service.paused = False
        return service.store.rows()

    def answer(self, service, approved, **updates):
        request = service.high_credit_pending
        self.assertIsNotNone(request)
        if request['phase'] == 'queued': self.display(service)
        service.execute({'action': 'high_credit_decision', 'nonce': request['nonce'],
                         'approved': approved, **updates})

    def display(self, service):
        service.execute({'action': 'high_credit_prompt_shown', 'nonce': service.high_credit_pending['nonce'],
                         'shown_at': time.time()})

    def test_threshold_is_two_tiers_and_exactly_one_hundred_is_protected(self):
        service = self.service()
        for points in (50, 99, 100, 101, 814, 1038):
            client = self.browser(service, 'Profile ' + str(points), points=points)
            self.observe(service, client, points)
            self.assertEqual(is_high(client, service.preferences), points >= 100)
            self.assertEqual(capable(client, self.jobs(duration=8)[0], service.preferences, 12), points < 100)
        self.assertEqual(value(service.preferences, 'high_credit_confirmation_seconds'), 5)

    def test_cached_existing_hundreds_are_migrated_and_cannot_bypass_the_gate(self):
        service = self.service(); rich = self.browser(service, points=814)
        prefs = with_balance(service.preferences, rich, [])
        prefs['profiles'] = [rich['profile']]
        prefs.pop('high_credit_accounts', None); prefs.pop('high_credit_links', None)
        service.commit_preferences(prefs); service.clients.clear(); self.queue(service)
        launched = []; service.launch_requested.connect(launched.append); service._tick()
        self.assertTrue(record(rich, QueueStore(self.namespace).settings()))
        self.assertEqual(service.high_credit_pending['account'], rich['account'])
        self.assertEqual(launched, [])

    def test_retained_rich_account_does_not_outrank_a_fifty_credit_account(self):
        service = self.service(); rich = self.browser(service, 'Rich', points=814)
        small = self.browser(service, 'Small', points=39); rows = self.queue(service)
        service.preferences.update(concurrency=1, account_images={rich['account']:
            {'active': True, 'account': rich['account'], 'image': rows[0]['payload']['image_identity']['sha256']}})
        self.assertLess(dispatch_order(small, service.preferences), dispatch_order(rich, service.preferences))
        service._tick()
        self.assertEqual(service.store.get(rows[0]['id'])['browser'], small['id'])
        self.assertIsNone(service.high_credit_pending)

    def test_four_small_accounts_still_run_parallel_without_asking_for_rich(self):
        service = self.service(); rich = self.browser(service, 'Rich', points=1038)
        small = [self.browser(service, 'Small ' + str(i), points=50 + i * 10) for i in range(4)]
        self.queue(service, 8); service.preferences['concurrency'] = 4
        for _ in range(6): service._tick()
        active = [r for r in service.store.rows() if r['status'] == 'preparing']
        self.assertEqual({r['browser'] for r in active}, {c['id'] for c in small})
        self.assertFalse(allowed(rich, service.preferences)); self.assertIsNone(service.high_credit_pending)

    def test_busy_fifty_credit_account_is_not_considered_exhausted(self):
        service = self.service(); self.browser(service, 'Rich', points=1038)
        small = self.browser(service, 'Small', points=50); rows = self.queue(service)
        service.store.update(rows[0]['id'], 'generating', browser=small['id'],
            remote={'account': small['account'], 'profile': small['profile']})
        service._tick()
        self.assertIsNone(service.high_credit_pending)
        self.assertEqual(service.store.get(rows[1]['id'])['status'], 'queued')

    def test_expired_small_balance_gets_a_refresh_before_backup_question(self):
        service = self.service(); self.browser(service, 'Rich', points=1038)
        small = self.browser(service, 'Small', points=50); self.queue(service)
        small.update(credits_at=time.time() - 7 * 3600, connected=time.time() - 7 * 3600)
        service._tick()
        self.assertIsNone(service.high_credit_pending)
        self.assertTrue(any(p['action'] == 'get_points' and p['client'] == small['id'] for p in service.pending.values()))

    def test_unknown_offline_profile_is_probed_before_any_high_credit_question(self):
        service = self.service(); self.browser(service, 'Rich', points=1038)
        service.preferences.update(profiles=['Unknown'], profile_projects={'Unknown': fixtures.PROJECT})
        rows = self.queue(service); launched = []; service.launch_requested.connect(launched.append)
        service._tick()
        self.assertEqual(launched, ['Unknown']); self.assertIsNone(service.high_credit_pending)
        self.assertEqual(service.store.get(rows[0]['id'])['status'], 'queued')

    def test_restart_rechecks_legacy_probe_failures_and_launches_small_after_high_decline(self):
        from app_plugins.builtin.flow_assistant.browser_slots import recover_legacy_probe_failures
        service = self.service()
        rich = self.browser(service, 'Rich', points=1038)
        self.observe(service, rich, 1038)
        small = self.browser(service, 'Small', points=50)
        self.observe(service, small, 50)
        entries = copy.deepcopy(service.preferences['high_credit_accounts'])
        entries[rich['account']].update(decision='skipped', decision_source='user_declined', asked_cycle=0)
        prefix = '扩展未启用或版本无法确认，请在连接向导修正后恢复；自动调度未打开此配置：'
        prefs = {**service.preferences, 'profiles': ['Rich', 'Small'], 'concurrency': 4,
                 'high_credit_accounts': entries,
                 'browser_launch_failures': {'Small': {'at': time.time(), 'message': prefix + 'Small'},
                    'Broken': {'message': 'Chrome executable missing', 'kind': 'launch'}}}
        prefs.pop('extension_probe_revision', None)
        service.commit_preferences(prefs)
        queued_ids = [row['id'] for row in self.queue(service)]
        service.execute({'action': 'stop'})
        restarted = self.service()
        restarted.paused = False
        launches = []; restarted.launch_requested.connect(launches.append)
        restarted._tick()
        self.assertEqual(launches, ['Small'])
        self.assertIsNone(restarted.high_credit_pending)
        self.assertFalse(allowed(rich, restarted.preferences))
        self.assertEqual(len(restarted.store.rows()), 4)
        self.assertEqual([row['id'] for row in restarted.store.rows()], queued_ids)
        self.assertTrue(all(row['status'] == 'queued' for row in restarted.store.rows()))
        # Launch failures are old observations, not permanent user blocks.
        # Startup rechecks them; explicit account permissions remain intact.
        self.assertNotIn('Broken', restarted.preferences['browser_launch_failures'])
        restarted.preferences['browser_launch_failures']['Small'] = {'message': prefix + 'Small', 'kind': 'extension_probe_v2'}
        self.assertIn('Small', recover_legacy_probe_failures(restarted.preferences)['browser_launch_failures'])

    def test_unknown_online_profile_still_confirming_is_not_skipped_early(self):
        service = self.service(); self.browser(service, 'Rich', points=1038)
        small = self.browser(service, 'Small', points=50)
        small.update(account='', credits=None, credits_local=False, page_ready=False,
                     setup_pending=True, setup_blocked='扩展正在后台自动确认本配置')
        self.queue(service); service._tick()
        self.assertIsNone(service.high_credit_pending)

    def test_only_high_accounts_require_yes_before_prepare_or_launch(self):
        service = self.service(); rich = self.browser(service, points=100); rows = self.queue(service)
        asked = []; service.high_credit_confirmation_requested.connect(asked.append)
        service._tick(); service._tick()
        self.assertEqual(len(asked), 1); self.assertEqual(service.store.get(rows[0]['id'])['status'], 'queued')
        self.assertFalse(any(p['action'] == 'prepare' for p in service.pending.values()))
        self.answer(service, True); service._tick()
        self.assertEqual(service.store.get(rows[0]['id'])['browser'], rich['id'])

    def test_decline_skips_to_next_high_account_and_does_not_prompt_in_a_loop(self):
        service = self.service(); one = self.browser(service, 'One', points=100)
        two = self.browser(service, 'Two', points=1038); rows = self.queue(service)
        asked = []; service.high_credit_confirmation_requested.connect(asked.append)
        service._tick(); self.assertEqual(asked[-1]['account'], one['account'])
        self.answer(service, False); service._tick(); self.assertEqual(asked[-1]['account'], two['account'])
        self.answer(service, False)
        for _ in range(10): service._tick()
        self.assertEqual(len(asked), 2); self.assertTrue(all(r['status'] == 'queued' for r in service.store.rows()))
        service.execute({'action': 'start'}); service._tick(); self.assertEqual(len(asked), 2)

    def test_timeout_and_late_yes_both_skip_without_charging(self):
        service = self.service(); rich = self.browser(service, points=1038); self.queue(service)
        service._tick(); self.display(service); pending = dict(service.high_credit_pending)
        with patch('time.time', return_value=pending['expires_at'] + .01):
            self.answer(service, True)
        self.assertFalse(allowed(rich, service.preferences)); self.assertEqual(record(rich, service.preferences)['decision'], 'skipped')
        self.assertFalse(any(batch['reserved'] for batch in service.store.batches().values()))

    def test_worker_timeout_is_independent_of_the_gui(self):
        service = self.service(); rich = self.browser(service, points=1038); self.queue(service)
        service._tick(); self.display(service); deadline = service.high_credit_pending['expires_at']
        with patch('time.time', return_value=deadline + value(service.preferences, 'request_timeout_seconds') + .01): service._tick()
        self.assertIsNone(service.high_credit_pending)
        self.assertEqual(record(rich, service.preferences)['decision'], 'skipped')

    def test_wrong_nonce_and_duplicate_yes_cannot_authorize_another_account(self):
        service = self.service(); rich = self.browser(service, points=1038); self.queue(service); service._tick()
        pending = dict(service.high_credit_pending)
        self.answer(service, True, nonce='wrong')
        self.assertFalse(allowed(rich, service.preferences)); self.answer(service, False)
        service.execute({'action': 'high_credit_decision', 'nonce': pending['nonce'], 'approved': True})
        self.assertFalse(allowed(rich, service.preferences))

    def test_fifty_credit_account_arriving_during_question_keeps_yes_and_small_priority(self):
        service = self.service(); rich = self.browser(service, points=1038); self.queue(service); service._tick()
        small = self.browser(service, 'Small', points=50); self.answer(service, True); service._tick()
        self.assertTrue(allowed(rich, service.preferences))
        self.assertEqual(service.store.rows()[0]['browser'], small['id'])

    def test_changed_login_during_question_invalidates_yes(self):
        service = self.service(); rich = self.browser(service, points=1038); self.queue(service); service._tick()
        old = copy.deepcopy(service.high_credit_pending)
        rich['account'] = 'changed@example.test'; self.answer(service, True)
        self.assertFalse(allowed(rich, service.preferences))
        self.assertEqual(service.preferences['high_credit_accounts'][old['account']]['decision'], 'standby')

    def test_below_100_downgrades_after_debit_alias_and_restart(self):
        service = self.service(); rich = self.browser(service, points=100); self.queue(service); service._tick()
        self.answer(service, True); debit_balance(rich, service.clients.values(), 12)
        self.observe(service, rich, 88, manual=True)
        self.assertFalse(is_high(rich, service.preferences)); self.assertTrue(allowed(rich, service.preferences))
        other = {**rich, 'id': 'alias', 'profile': 'Alias', 'credits': 88}
        self.assertTrue(allowed(other, service.preferences))
        service.execute({'action': 'stop'}); restarted = self.service()
        self.assertFalse(is_high(other, restarted.preferences)); self.assertTrue(allowed(other, restarted.preferences))
        self.browser(restarted, points=88); restarted.paused = False; restarted._tick()
        self.assertIsNone(restarted.high_credit_pending)

    def test_below_100_no_longer_obeys_old_high_balance_skip_after_restart(self):
        service = self.service(); rich = self.browser(service, points=1038); self.queue(service); service._tick()
        self.answer(service, False); self.observe(service, rich, 38, manual=True)
        service.execute({'action': 'stop'}); restarted = self.service()
        replacement = self.browser(restarted, points=38); restarted.paused = False; restarted._tick()
        self.assertFalse(is_high(replacement, restarted.preferences)); self.assertIsNone(restarted.high_credit_pending)
        self.assertTrue(allowed(replacement, restarted.preferences))

    def test_small_account_spend_then_exhaustion_allows_one_new_question(self):
        service = self.service(); rich = self.browser(service, points=1038); self.queue(service); service._tick()
        self.answer(service, False); small = self.browser(service, 'Small', points=50)
        note_normal_spend(service, small); small['credits'] = 2; service._tick()
        self.assertEqual(service.high_credit_pending['account'], rich['account'])
        self.answer(service, False); service._tick(); self.assertIsNone(service.high_credit_pending)

    def test_real_small_submission_advances_the_cycle_once_before_exhaustion_question(self):
        service = self.service(); rich = self.browser(service, points=1038); rows = self.queue(service)
        service._tick(); self.answer(service, False)
        small = self.browser(service, 'Small', points=14); service._tick()
        row = service.store.get(rows[0]['id'])
        key = next(k for k, p in service.pending.items() if p['job'] == row['id'] and p['action'] == 'prepare')
        service._response(small, {'request_id': key, 'success': True,
            'data': {'verified': True, 'model': 'omni_1_1_flash', 'email': small['account']}})
        key = next(k for k, p in service.pending.items() if p['job'] == row['id'] and p['action'] == 'upload_images')
        response = {'request_id': key, 'success': True, 'data': upload_receipt(service, row['id'])}
        service._response(small, response); service._response(small, response)
        self.assertEqual(small['credits'], 2); self.assertEqual(service.preferences['normal_credit_spends'], 1)
        self.assertEqual(rich['credits'], 1038)
        service._tick(); self.assertEqual(service.high_credit_pending['account'], rich['account'])

    def test_new_small_account_between_upload_callbacks_prevents_high_charge_without_a_tick(self):
        service = self.service(); rich = self.browser(service, points=1038); rows = self.queue(service)
        service._tick(); self.answer(service, True); service._tick(); row = service.store.get(rows[0]['id'])
        key = next(k for k, p in service.pending.items() if p['action'] == 'prepare')
        service._response(rich, {'request_id': key, 'success': True,
            'data': {'verified': True, 'model': 'omni_1_1_flash', 'email': rich['account']}})
        key = next(k for k, p in service.pending.items() if p['action'] == 'upload_images')
        response = {'request_id': key, 'success': True, 'data': upload_receipt(service, row['id'])}
        self.browser(service, 'New small', points=50)
        service._response(rich, response)
        self.assertEqual(service.store.get(row['id'])['status'], 'queued')
        self.assertEqual(rich['credits'], 1038)
        self.assertFalse(any(batch['reserved'] for batch in service.store.batches().values()))

    def test_offline_high_profile_only_opens_after_approval(self):
        service = self.service(); rich = self.browser(service, points=1038)
        service.preferences = with_balance(service.preferences, rich, [])
        service.preferences['profiles'] = [rich['profile']]; service.clients.clear(); self.queue(service)
        launched = []; service.launch_requested.connect(launched.append); service._tick()
        self.assertEqual(launched, []); self.answer(service, True); service._tick()
        self.assertEqual(launched, [rich['profile']])

    def test_new_high_detection_during_upload_stops_before_reserving_or_paying(self):
        service = self.service(); client = self.browser(service, points=50); rows = self.queue(service)
        service._tick(); row = service.store.get(rows[0]['id'])
        service.store.update(row['id'], 'uploading', remote={**row['remote'], 'cost': 12, 'cost_source': 'fixed'})
        row = service.store.get(row['id']); receipt = upload_receipt(service, row['id'])
        self.observe(service, client, 1038, manual=True)
        service.pending['uploaded'] = {'action': 'upload_images', 'client': client['id'], 'job': row['id'],
            'attempt': row['attempt'], 'at': time.time()}
        with patch.object(service, 'media_disks_ready', return_value=True):
            service._response(client, {'request_id': 'uploaded', 'success': True, 'data': receipt})
        self.assertEqual(service.store.get(row['id'])['status'], 'queued')
        self.assertEqual(client['credits'], 1038)
        self.assertFalse(any(batch['reserved'] for batch in service.store.batches().values()))
        self.assertFalse(any(p['action'] == 'run_tasks' for p in service.pending.values()))

    def test_already_submitted_high_jobs_are_preserved(self):
        service = self.service(); rich = self.browser(service, points=1038); rows = self.queue(service)
        service.store.update(rows[0]['id'], 'generating', browser=rich['id'],
            remote={'account': rich['account'], 'profile': rich['profile'], 'activity_at': time.time()})
        self.observe(service, rich, 1038); service._tick()
        self.assertEqual(service.store.get(rows[0]['id'])['status'], 'generating')

    def test_standalone_selector_also_blocks_unapproved_high_credit(self):
        service = self.service(); rich = self.browser(service, points=1038)
        self.assertIsNone(choose_client([rich], [], 4, preferences=service.preferences))

    def test_manual_retry_allows_new_question_without_removing_marker(self):
        service = self.service(); rich = self.browser(service, points=1038); self.queue(service); service._tick()
        self.answer(service, False)
        service.execute({'action': 'retry_high_credit', 'keys': ['profile:' + rich['profile']]}); service._tick()
        self.assertIsNotNone(service.high_credit_pending); self.assertTrue(is_high(rich, service.preferences))

    def test_confirmation_box_default_escape_close_and_timeout_are_no(self):
        request = {'nonce': 'n', 'account': 'a@example.test', 'profile': 'Profile 1', 'credits': 1038,
                   'seconds': 5}
        box = HighCreditConfirmation(request); self.addCleanup(box.close)
        self.assertEqual(box.defaultButton(), box.button(QtWidgets.QMessageBox.StandardButton.No))
        results = []; box.finished.connect(results.append); box.open()
        QtTest.QTest.keyClick(box, QtCore.Qt.Key.Key_Escape)
        self.assertNotEqual(results[-1], int(QtWidgets.QMessageBox.StandardButton.Yes))
        timeout = HighCreditConfirmation({**request, 'seconds': .05}); self.addCleanup(timeout.close)
        timed = []; timeout.finished.connect(timed.append); timeout.open(); QtTest.QTest.qWait(160)
        self.assertEqual(timed, [int(QtWidgets.QMessageBox.StandardButton.No)])

    def test_plugin_yes_and_close_deliver_explicit_and_negative_decisions(self):
        parent = QtWidgets.QWidget(); self.addCleanup(parent.close)
        plugin = FlowAssistantPlugin(); plugin.context = SimpleNamespace(parent_widget=parent)
        self.addCleanup(plugin.stop); commands = []; plugin.command.connect(commands.append)
        request = {'nonce': 'n', 'account': 'a@example.test', 'profile': 'Profile 1', 'credits': 1038,
                   'seconds': 5}
        plugin._confirm_high_credit(request)
        self.app.processEvents()
        plugin.high_credit_box.button(QtWidgets.QMessageBox.StandardButton.Yes).click()
        self.assertTrue(commands[-1]['approved'])
        plugin._confirm_high_credit({**request, 'nonce': 'next'})
        plugin.high_credit_box.close(); self.assertFalse(commands[-1]['approved'])

    def test_gui_delivery_delay_does_not_consume_the_five_second_choice(self):
        service = self.service(); rich = self.browser(service, points=1038); self.queue(service); service._tick()
        issued = service.high_credit_pending['issued_at']
        with patch('time.time', return_value=issued + 8):
            service._tick()
            self.assertEqual(service.high_credit_pending['phase'], 'queued')
            self.display(service)
            self.assertAlmostEqual(service.high_credit_pending['expires_at'], issued + 13)
            self.answer(service, True)
        self.assertTrue(allowed(rich, service.preferences))

    def test_visible_question_is_not_dismissed_or_recorded_as_refusal_when_small_returns(self):
        service = self.service(); rich = self.browser(service, points=1038); self.queue(service); service._tick()
        self.display(service); nonce = service.high_credit_pending['nonce']
        small = self.browser(service, 'Small', points=50); service._tick()
        self.assertEqual(service.high_credit_pending['nonce'], nonce)
        self.answer(service, True)
        self.assertEqual(record(rich, service.preferences)['permission'], 'allow')
        self.assertTrue(allowed(rich, service.preferences))

    def test_unshown_dialog_is_retryable_and_never_converted_to_user_refusal(self):
        service = self.service(); rich = self.browser(service, points=1038); self.queue(service); service._tick()
        issued = service.high_credit_pending['issued_at']
        with patch('time.time', return_value=issued + 61): service._tick()
        entry = record(rich, service.preferences)
        self.assertEqual(entry['decision'], 'standby'); self.assertEqual(entry['decision_source'], 'not_shown')
        self.assertNotIn('asked_cycle', entry); self.assertIsNone(service.high_credit_pending)
        service.execute({'action': 'retry_high_credit', 'keys': ['profile:' + rich['profile']]})
        service._tick()
        self.assertIsNotNone(service.high_credit_pending)
        self.assertNotIn('retry_after', record(rich, service.preferences))

    def test_legacy_ambiguous_skip_is_reoffered_once_without_canceling_jobs(self):
        service = self.service(); rich = self.browser(service, points=1038); rows = self.queue(service)
        service._tick(); self.answer(service, False)
        entries = copy.deepcopy(service.preferences['high_credit_accounts'])
        entries[rich['account']].pop('decision_source')
        service.commit_preferences({**service.preferences, 'high_credit_accounts': entries})
        service.execute({'action': 'stop'}); restarted = self.service(); self.browser(restarted, points=1038)
        restarted.paused = False; restarted._tick()
        self.assertEqual(restarted.high_credit_pending['account'], rich['account'])
        self.assertEqual({row['id'] for row in restarted.store.rows()}, {row['id'] for row in rows})
        self.assertTrue(all(row['status'] == 'queued' for row in restarted.store.rows()))
        self.answer(restarted, False); restarted.execute({'action': 'stop'})
        again = self.service(); self.browser(again, points=1038); again.paused = False; again._tick()
        self.assertIsNone(again.high_credit_pending)

    def test_approved_idle_account_is_used_before_showing_another_question(self):
        service = self.service(); rich = self.browser(service, 'One', points=100)
        self.browser(service, 'Two', points=1038); rows = self.queue(service, count=1)
        asked = []; service.high_credit_confirmation_requested.connect(asked.append)
        service._tick(); self.answer(service, True); service._tick()
        self.assertEqual(service.store.get(rows[0]['id'])['browser'], rich['id']); self.assertEqual(len(asked), 1)

    def test_a_delayed_gui_question_starts_its_local_timer_at_show_time(self):
        request = {'nonce': 'delayed', 'account': 'a@example.test', 'profile': 'Profile 4', 'credits': 814,
                   'issued_at': time.time() - 8, 'seconds': 5, 'expires_at': time.time() - 3}
        box = HighCreditConfirmation(request); self.addCleanup(box.close)
        self.assertFalse(box.timer.isActive()); box.open()
        self.assertIsNone(box.expires_at)  # Merely queueing/showing the native window is not a painted question.
        self.app.processEvents()
        self.assertGreater(box.expires_at - time.time(), 4.8)
        self.assertTrue(box.timer.isActive()); self.assertTrue(box.isVisible())

    def test_service_gui_handshake_keeps_question_visible_during_normal_account_updates(self):
        service = self.service(); rich = self.browser(service, points=814); rows = self.queue(service)
        parent = QtWidgets.QWidget(); self.addCleanup(parent.close)
        plugin = FlowAssistantPlugin(); plugin.context = SimpleNamespace(parent_widget=parent)
        self.addCleanup(plugin.stop)
        plugin.command.connect(service.execute)
        service.changed.connect(plugin._changed)
        service.high_credit_confirmation_requested.connect(plugin._confirm_high_credit)
        service._tick()
        self.app.processEvents()
        box = plugin.high_credit_box
        self.assertIsNotNone(box); self.assertTrue(box.isVisible())
        self.assertEqual(service.high_credit_pending['phase'], 'shown')
        self.assertGreater(service.high_credit_pending['expires_at'] - time.time(), 4.8)
        small = self.browser(service, 'Small', points=50); service._tick()
        self.assertIs(plugin.high_credit_box, box); self.assertTrue(box.isVisible())
        box.button(QtWidgets.QMessageBox.StandardButton.Yes).click()
        self.assertIsNone(plugin.high_credit_box)
        self.assertEqual(record(rich, service.preferences)['permission'], 'allow')
        self.assertEqual(service.store.get(rows[0]['id'])['browser'], small['id'])
        self.assertFalse(any(row['status'] == 'cancelled' for row in service.store.rows()))


if __name__ == '__main__': unittest.main()
