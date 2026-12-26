import copy
import io
import json
import tempfile
import threading
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from PIL import Image
from qt_compat import QtGui, QtWidgets
from tests import test_ai_model_client as base
from app_plugins.builtin.ai_model_client.video_pricing import normalize_catalog,estimate,build_body,usd,price_summary
from app_plugins.builtin.ai_model_client.video_service import VideoAPI,VideoJobs,VideoError,fingerprint,submit_video,poll_video,download_video
from app_plugins.builtin.ai_model_client.video_ui import VideoDialog


def catalog():
    raw=dict(id='google/veo-3.1',name='Google: Veo 3.1',supported_durations=[4,6,8],supported_resolutions=['720p','1080p','4K'],
        supported_aspect_ratios=['16:9','9:16'],supported_sizes=['1280x720','720x1280','1920x1080','3840x2160'],
        supported_frame_images=['first_frame','last_frame'],generate_audio=True,
        pricing_skus={'duration_seconds_with_audio':'0.4','duration_seconds_without_audio':'0.2','duration_seconds_with_audio_4k':'0.6','duration_seconds_without_audio_4k':'0.4'})
    grok={**raw,'id':'x-ai/grok-imagine-video','name':'Grok Video','pricing_skus':{'cents_per_video_output_second_720p':'7','cents_per_video_output_second_480p':'5','cents_per_image_input':'0.2'},'supported_resolutions':['480p','720p']}
    seed={**raw,'id':'bytedance/seedance-2.0','name':'Seedance 2.0','pricing_skus':{'video_tokens':'0.000007','video_tokens_without_audio':'0.000007','video_tokens_1080p':'0.0000077','video_tokens_4k':'0.000004'}}
    return normalize_catalog({'data':[raw,grok,seed]})


def parameters(**changes):return dict(duration=8,resolution='720p',aspect_ratio='16:9',generate_audio=True,**changes)


def png():
    stream=io.BytesIO();Image.new('RGB',(30,20),'red').save(stream,'PNG');return stream.getvalue()


class PriceTests(unittest.TestCase):
    def test_seconds_audio_and_four_k_are_distinct(self):
        model=catalog()[0]
        self.assertEqual(estimate(model,parameters())['total'],'3.2')
        self.assertEqual(estimate(model,{**parameters(),'generate_audio':False})['total'],'1.6')
        self.assertEqual(estimate(model,{**parameters(),'resolution':'4K'})['total'],'4.8')
        self.assertEqual(estimate(model,{**parameters(),'resolution':'4K','generate_audio':False})['total'],'3.2')

    def test_cents_and_image_surcharge_are_in_dollars(self):
        value=estimate(catalog()[1],parameters(),['first_frame'])
        self.assertEqual(Decimal(value['total']),Decimal('.562'))
        self.assertIn('/张',value['formula'])

    def test_video_tokens_use_exact_pixels_and_twenty_four_fps(self):
        params=dict(duration=8,size='1280x720',generate_audio=True)
        value=estimate(catalog()[2],params)
        self.assertEqual(value['units'],'172800')
        self.assertEqual(Decimal(value['total']),Decimal('1.209600'))
        self.assertEqual(Decimal(estimate(catalog()[2],{**params,'size':'3840x2160'})['total']),Decimal('6.220800'))
        body=build_body(catalog()[2],params,'视频描述',{})
        self.assertEqual(body['size'],'1280x720');self.assertNotIn('resolution',body)

    def test_unknown_price_missing_price_and_special_rules_block(self):
        for skus in ({},{'generate':'0.5'},{'duration_seconds':None},{'duration_seconds':'0.1','long_duration_seconds':'0.2'}):
            model={**catalog()[0],'skus':skus}
            with self.subTest(skus=skus),self.assertRaises(ValueError):estimate(model,parameters())

    def test_unsupported_caps_and_audio_resolution_do_not_fall_to_cheap_price(self):
        model=catalog()[0]
        for params in ({**parameters(),'duration':10},{**parameters(),'resolution':'2K'},{**parameters(),'aspect_ratio':'1:1'}):
            with self.assertRaises(ValueError):estimate(model,params)
        model['skus'].pop('duration_seconds_without_audio_4k')
        with self.assertRaises(ValueError):estimate(model,{**parameters(),'resolution':'4K','generate_audio':False})
        with self.assertRaises(ValueError):estimate({**model,'frames':[]},parameters(),['first_frame'])

    def test_catalog_rejects_routes_bad_money_and_unbounded_duration(self):
        model=catalog()[0]
        self.assertIn('US$',price_summary(model))
        self.assertEqual(usd('0'),'US$0.00')
        self.assertEqual(usd(None),'未提供')
        raw={'data':[{'id':'../../bad','pricing_skus':{}},{'id':'ok/model','supported_durations':[-1,4,True,999],
            'pricing_skus':{'duration_seconds':'NaN'}}]}
        parsed=normalize_catalog(raw)
        self.assertEqual(len(parsed),1);self.assertEqual(parsed[0]['durations'],[4]);self.assertIsNone(parsed[0]['skus']['duration_seconds'])


class VideoServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.store=base.ChatStore(Path(self.temp.name)/'videos');self.jobs=VideoJobs(self.store)
        self.key='synthetic-video-only-key';self.job=base.Job()
    def tearDown(self):self.temp.cleanup()

    def prepare(self,frames=None):
        return self.jobs.prepare(build_body(catalog()[0],parameters(),'测试视频，不要重复提交',{}),estimate(catalog()[0],parameters()),frames or {},'测试Key',fingerprint(self.key))

    def accepted(self,identifier='job-123',state='pending',**extra):return dict(id=identifier,status=state,**extra)

    def test_submit_once_and_persist_server_identity_before_any_retry(self):
        identifier=self.prepare();response=base.Response(self.accepted())
        with patch('app_plugins.builtin.ai_model_client.video_service.requests.request',return_value=response) as request:
            submit_video(dict(identifier=identifier,key=self.key),self.job,jobs=self.jobs)
            again=submit_video(dict(identifier=identifier,key=self.key),self.job,jobs=self.jobs)
        self.assertEqual(request.call_count,1);self.assertFalse(again['submitted'])
        self.assertEqual(self.jobs.get(identifier)['options']['server_id'],'job-123')
        self.assertEqual(request.call_args.args,('POST','https://openrouter.ai/api/v1/videos'))
        self.assertFalse(request.call_args.kwargs['allow_redirects']);self.assertTrue(response.closed)
        self.assertNotIn(self.key.encode(),self.store.path.read_bytes())

    def test_ambiguous_timeout_is_never_automatically_resubmitted(self):
        import requests
        identifier=self.prepare()
        with patch('app_plugins.builtin.ai_model_client.video_service.requests.request',side_effect=requests.Timeout()) as request:
            with self.assertRaises(VideoError):submit_video(dict(identifier=identifier,key=self.key),self.job,jobs=self.jobs)
            submit_video(dict(identifier=identifier,key=self.key),self.job,jobs=self.jobs)
        self.assertEqual(request.call_count,1);self.assertEqual(self.jobs.get(identifier)['options']['state'],'unknown')

    def test_stop_during_post_still_saves_returned_job_id(self):
        identifier=self.prepare();response=base.Response(self.accepted(),hook=lambda:setattr(self.job,'canceled',True))
        with patch('app_plugins.builtin.ai_model_client.video_service.requests.request',return_value=response):
            submit_video(dict(identifier=identifier,key=self.key),self.job,jobs=self.jobs)
        self.assertEqual(self.jobs.get(identifier)['options']['server_id'],'job-123')

    def test_rejected_request_is_failed_and_secret_is_redacted(self):
        identifier=self.prepare();response=base.Response({'error':{'message':self.key}},402)
        with patch('app_plugins.builtin.ai_model_client.video_service.requests.request',return_value=response):
            with self.assertRaises(VideoError) as error:submit_video(dict(identifier=identifier,key=self.key),self.job,jobs=self.jobs)
        self.assertNotIn(self.key,str(error.exception));self.assertEqual(self.jobs.get(identifier)['options']['state'],'failed')

    def test_restart_keeps_cloud_binding_and_marks_unfinished_submission_unknown(self):
        first=self.prepare();second=self.prepare();self.jobs.claim(first);self.jobs.apply(second,self.accepted('job-keep'))
        reopened=VideoJobs(base.ChatStore(self.store.root))
        self.assertEqual(reopened.get(first)['options']['state'],'unknown')
        self.assertEqual(reopened.get(second)['options']['server_id'],'job-keep')

    def test_poll_checks_identity_and_actual_zero_is_not_missing(self):
        identifier=self.prepare();self.jobs.apply(identifier,self.accepted())
        with patch('app_plugins.builtin.ai_model_client.video_service.requests.request',return_value=base.Response(self.accepted(state='completed',usage={'cost':0},unsigned_urls=['https://evil.example/video.mp4']))):
            poll_video(dict(identifier=identifier,key=self.key),self.job,jobs=self.jobs)
        self.assertEqual(self.jobs.get(identifier)['options']['actual'],'0')
        with patch('app_plugins.builtin.ai_model_client.video_service.requests.request',return_value=base.Response(self.accepted('job-other'))):
            with self.assertRaises(ValueError):poll_video(dict(identifier=identifier,key=self.key),self.job,jobs=self.jobs)
        self.assertEqual(self.jobs.get(identifier)['options']['server_id'],'job-123')

    def test_wrong_key_never_polls_or_downloads(self):
        identifier=self.prepare();self.jobs.apply(identifier,self.accepted(state='completed'))
        with patch('app_plugins.builtin.ai_model_client.video_service.requests.request') as request:
            with self.assertRaises(ValueError):poll_video(dict(identifier=identifier,key='different-key'),self.job,jobs=self.jobs)
            with self.assertRaises(ValueError):download_video(dict(identifier=identifier,key='different-key',target='unused.mp4'),self.job,jobs=self.jobs)
            request.assert_not_called()

    def test_download_constructs_official_endpoint_and_saves_atomically(self):
        identifier=self.prepare();self.jobs.apply(identifier,self.accepted(state='completed',unsigned_urls=['https://evil.example/steal']))
        target=Path(self.temp.name)/'saved.mp4';response=base.Response({},headers={'Content-Type':'video/mp4'},raw=b'fake-video')
        with patch('app_plugins.builtin.ai_model_client.video_service.requests.request',return_value=response) as request:
            download_video(dict(identifier=identifier,key=self.key,target=str(target)),self.job,jobs=self.jobs)
        self.assertEqual(target.read_bytes(),b'fake-video')
        self.assertEqual(self.jobs.saved_output(self.jobs.get(identifier)), target)
        self.assertEqual(request.call_args.args,('GET','https://openrouter.ai/api/v1/videos/job-123/content'))
        self.assertTrue(response.closed)

    def test_download_redirect_or_partial_cancel_preserves_existing_file(self):
        target=Path(self.temp.name)/'saved.mp4';target.write_bytes(b'original')
        with patch('app_plugins.builtin.ai_model_client.video_service.requests.request',return_value=base.Response({},302,headers={'Location':'https://evil.example'})):
            with self.assertRaises(VideoError):VideoAPI(self.key).download('job-123',str(target),self.job)
        class Partial(base.Response):
            def iter_content(_self,size):
                yield b'partial';self.job.canceled=True;yield b'never-finalize'
        with patch('app_plugins.builtin.ai_model_client.video_service.requests.request',return_value=Partial({},headers={'Content-Type':'video/mp4'})):
            with self.assertRaises(base.BackgroundTaskCanceled):VideoAPI(self.key).download('job-123',str(target),self.job)
        self.assertEqual(target.read_bytes(),b'original')

    def test_download_rejects_wrong_content_length_before_replacing_file(self):
        target = Path(self.temp.name) / 'existing.mp4'
        target.write_bytes(b'original')
        response = base.Response({}, headers={'Content-Type': 'video/mp4', 'Content-Length': '10'},
                                 raw=b'short')
        with patch('app_plugins.builtin.ai_model_client.video_service.requests.request', return_value=response):
            with self.assertRaisesRegex(VideoError, '大小与服务器声明不符'):
                VideoAPI(self.key).download('job-123', str(target), self.job)
        self.assertEqual(target.read_bytes(), b'original')
        self.assertTrue(response.closed)
        self.assertEqual(self.job.reports[-1][1], 50)

    def test_automatic_download_recognizes_atomically_committed_file_after_interrupt(self):
        identifier = self.prepare()
        self.jobs.apply(identifier, self.accepted(state='completed'))
        target = self.jobs.default_output(self.jobs.get(identifier))
        target.parent.mkdir()
        target.write_bytes(b'previously-committed')
        with patch('app_plugins.builtin.ai_model_client.video_service.requests.request') as request:
            download_video(dict(identifier=identifier, key=self.key, target=target, automatic=True),
                           self.job, jobs=self.jobs)
            request.assert_not_called()
        self.assertEqual(target.read_bytes(), b'previously-committed')
        self.assertFalse(self.jobs.get(identifier)['options']['download_pending'])

    def test_delete_uses_existing_full_purge_and_retains_other_jobs(self):
        identifier=self.prepare({'first_frame':png()});other=self.prepare()
        self.jobs.purge(identifier)
        with self.assertRaises(ValueError):self.jobs.get(identifier)
        self.assertIsNotNone(self.jobs.get(other))

    def test_private_video_records_remain_in_memory(self):
        from app_plugins.builtin.ai_model_client.private_store import PrivateChatStore
        private=PrivateChatStore();jobs=VideoJobs(private)
        identifier=jobs.prepare(build_body(catalog()[0],parameters(),'无痕视频',{}),estimate(catalog()[0],parameters()),{'first_frame':png()},'无痕Key',fingerprint(self.key))
        self.assertIsNone(private.path);self.assertIn('frame_images',jobs.body(identifier))
        private.close_private();self.assertTrue(private.closed)

    def test_invalid_reported_cost_does_not_erase_completed_identity_or_fake_zero(self):
        identifier=self.prepare()
        self.jobs.apply(identifier,self.accepted(state='completed',usage={'cost':'NaN'}))
        row=self.jobs.get(identifier)['options']
        self.assertEqual(row['state'],'completed');self.assertEqual(row['server_id'],'job-123')
        self.assertIsNone(row['actual']);self.assertIn('费用格式无效',row['error'])

    def test_expired_price_snapshot_cannot_be_submitted(self):
        identifier=self.prepare();row=self.jobs.get(identifier);value=row['options']['quote'];value['fetched_at']=1
        self.jobs.update(identifier,quote=value)
        with patch('app_plugins.builtin.ai_model_client.video_service.requests.request') as request:
            with self.assertRaisesRegex(ValueError,'5分钟'):submit_video(dict(identifier=identifier,key=self.key),self.job,jobs=self.jobs)
            request.assert_not_called()

    def test_manual_recovery_cannot_double_bind_existing_cloud_job(self):
        original=self.prepare();other=self.prepare();self.jobs.apply(original,self.accepted())
        with self.assertRaisesRegex(ValueError,'另一条'):self.jobs.bind(other,'job-123')


class VideoUITests(unittest.TestCase):
    setUpClass=base.UITests.__dict__['setUpClass']
    setUp=base.UITests.setUp
    tearDown=base.UITests.tearDown
    wait=base.UITests.wait

    def open_video(self):
        dialog=self.dialog.open_video();self.assertIsNotNone(dialog,self.dialog.status.text())
        dialog.auto.setChecked(False);dialog.fill_models(catalog());dialog.prompt.setPlainText('夕阳下的山间湖泊，镜头缓慢推进。')
        return dialog

    def settled(self,dialog):self.wait(lambda:dialog.handle is None and dialog._review_spec is None,timeout=8)

    def test_legacy_silent_preference_loads_with_sound_and_keeps_other_parameters(self):
        dialog = self.open_video()
        models = catalog()
        legacy = dict(duration=8, resolution='720p', aspect_ratio='9:16', generate_audio=False)
        dialog.preferences.save(model=models[0]['id'], params=legacy,
                                model_params={models[0]['id']: legacy})
        reopened = VideoDialog(dialog.context, VideoJobs(base.ChatStore(dialog.jobs.store.root)))
        try:
            reopened.fill_models(models)
            self.assertEqual(reopened.params(), {**legacy, 'generate_audio': True})
            self.assertTrue(reopened.audio.isChecked())
            self.assertIn('有声', reopened.estimate_label.text())
            self.assertIn('US$3.20', reopened.estimate_label.text())
        finally:
            reopened.close()
            reopened.deleteLater()

    def test_silent_confirmation_is_explicit_and_defaults_to_return(self):
        dialog = self.open_video()
        model = {**catalog()[0], 'audio': False}
        dialog.fill_models([model])
        self.assertFalse(dialog.audio.isEnabled())
        self.assertFalse(dialog.audio.isChecked())
        self.assertIn('不支持', dialog.audio.text())
        self.assertIn('无声', dialog.generate_button.text())
        prompts = []

        def inspect(box):
            yes = box.button(QtWidgets.QMessageBox.StandardButton.Yes)
            prompts.append((yes.text(), box.informativeText(),
                            box.defaultButton() == box.button(QtWidgets.QMessageBox.StandardButton.No)))
            return QtWidgets.QMessageBox.StandardButton.No

        with patch('app_plugins.builtin.ai_model_client.video_ui.read_provider_key', return_value='synthetic-key'), \
             patch.object(VideoAPI, 'catalog', return_value=[model]), \
             patch.object(QtWidgets.QMessageBox, 'exec', new=inspect), \
             patch('app_plugins.builtin.ai_model_client.video_service.requests.request') as request:
            dialog.preflight()
            self.settled(dialog)
            request.assert_not_called()
        self.assertEqual(len(prompts), 1)
        confirm, note, safer_default = prompts[0]
        self.assertIn('确认生成无声视频', confirm)
        self.assertIn('本次将提交无声视频', note)
        self.assertTrue(safer_default)

    def test_live_catalog_change_cannot_downgrade_or_submit_a_sound_request(self):
        dialog = self.open_video()
        self.assertTrue(dialog.params()['generate_audio'])
        model = {**catalog()[0], 'audio': False}
        with patch('app_plugins.builtin.ai_model_client.video_ui.read_provider_key', return_value='synthetic-key'), \
             patch.object(VideoAPI, 'catalog', return_value=[model]), \
             patch.object(QtWidgets.QMessageBox, 'exec') as confirm, \
             patch('app_plugins.builtin.ai_model_client.video_service.requests.request') as request:
            dialog.preflight()
            self.settled(dialog)
            confirm.assert_not_called()
            request.assert_not_called()
        self.assertIn('未提交', dialog.status.text())

    def test_open_has_no_paid_request_and_shares_normal_window(self):
        with patch('app_plugins.builtin.ai_model_client.video_service.requests.request') as request:
            dialog=self.open_video();self.assertIs(dialog,self.dialog.open_video())
            self.assertIn('US$',dialog.estimate_label.text());request.assert_not_called()
        self.assertEqual(self.store.messages(self.dialog.current_id),[])

    def test_cancel_cost_confirmation_creates_no_job_and_no_post(self):
        dialog=self.open_video()
        with patch('app_plugins.builtin.ai_model_client.video_ui.read_provider_key',return_value='synthetic-key'):
            with patch.object(VideoAPI,'catalog',return_value=catalog()):
                with patch('app_plugins.builtin.ai_model_client.video_ui.QtWidgets.QMessageBox.exec',return_value=QtWidgets.QMessageBox.StandardButton.No):
                    with patch('app_plugins.builtin.ai_model_client.video_service.requests.request') as request:
                        dialog.preflight();self.settled(dialog);request.assert_not_called()
        self.assertEqual(dialog.jobs.rows(),[])

    def test_fresh_price_increase_over_budget_blocks_before_post(self):
        dialog=self.open_video();dialog.budget.setValue(2)
        fresh=catalog();fresh[0]['skus']['duration_seconds_with_audio']='1'
        with patch('app_plugins.builtin.ai_model_client.video_ui.read_provider_key',return_value='synthetic-key'):
            with patch.object(VideoAPI,'catalog',return_value=fresh):
                with patch('app_plugins.builtin.ai_model_client.video_service.requests.request') as request:
                    dialog.preflight();self.settled(dialog);request.assert_not_called()
        self.assertIn('超过',dialog.status.text());self.assertEqual(dialog.jobs.rows(),[])

    def test_one_confirmed_submission_then_manual_poll_actual_cost(self):
        dialog=self.open_video()
        with patch('app_plugins.builtin.ai_model_client.video_ui.read_provider_key',return_value='synthetic-key'):
            with patch.object(VideoAPI,'catalog',return_value=catalog()):
                with patch('app_plugins.builtin.ai_model_client.video_ui.QtWidgets.QMessageBox.exec',return_value=QtWidgets.QMessageBox.StandardButton.Yes):
                    with patch('app_plugins.builtin.ai_model_client.video_service.requests.request',return_value=base.Response({'id':'job-ui','status':'pending'})) as request:
                        dialog.preflight();self.settled(dialog);self.assertEqual(request.call_count,1)
                        self.assertIs(request.call_args.kwargs['json']['generate_audio'], True)
            self.assertEqual(len(dialog.jobs.rows()),1)
            responses = [
                base.Response({'id':'job-ui','status':'completed','usage':{'cost':1.61}}),
                base.Response({}, headers={'Content-Type':'video/mp4'}, raw=b'test-video'),
            ]
            with patch('app_plugins.builtin.ai_model_client.video_service.requests.request',side_effect=responses) as request:
                dialog.check_selected();self.settled(dialog)
                self.assertEqual([call.args for call in request.call_args_list], [
                    ('GET', 'https://openrouter.ai/api/v1/videos/job-ui'),
                    ('GET', 'https://openrouter.ai/api/v1/videos/job-ui/content'),
                ])
        row = dialog.jobs.rows()[0]
        self.assertEqual(row['options']['actual'],'1.61')
        self.assertIn('US$1.61',dialog.total.text())
        output = dialog.jobs.saved_output(row)
        self.assertEqual(output.read_bytes(), b'test-video')
        self.assertEqual(output.parent, dialog.jobs.store.root / 'Outputs')
        self.assertEqual(Path(row['options']['saved_path']).parent, Path('Outputs'))
        self.assertEqual(dialog.job_table.item(0, 4).text(), '本地已保存')
        restored = VideoDialog(dialog.context, VideoJobs(base.ChatStore(dialog.jobs.store.root)))
        try:
            self.assertEqual(restored.output_detail.text(), str(output))
            with patch.object(QtGui.QDesktopServices, 'openUrl', return_value=True) as opener:
                restored.open_button.click()
                restored.folder_button.click()
            self.assertEqual([Path(call.args[0].toLocalFile()) for call in opener.call_args_list],
                             [output, output.parent])

            exported = output.parent.parent / 'exported.mp4'
            with patch('app_plugins.builtin.ai_model_client.video_ui.is_offline', return_value=True):
                with patch.object(QtWidgets.QFileDialog, 'getSaveFileName', return_value=(str(exported), '')):
                    with patch('app_plugins.builtin.ai_model_client.video_service.requests.request') as request:
                        restored.save_button.click()
                        self.settled(restored)
                        request.assert_not_called()
            self.assertEqual(exported.read_bytes(), b'test-video')
            output.rename(output.with_suffix('.moved'))
            restored.reload_jobs()
            self.assertFalse(restored.open_button.isEnabled())
            self.assertTrue(restored.download_button.isEnabled())
            self.assertIn('原位置找不到', restored.output_detail.text())
        finally:
            restored.close()
            restored.deleteLater()

    def test_completed_legacy_job_can_download_without_new_generation(self):
        dialog = self.open_video()
        key = 'synthetic-key'
        identifier = dialog.jobs.prepare(dict(model='google/veo-3.1', prompt='test'), {}, {}, 'test', fingerprint(key))
        dialog.jobs.apply(identifier, {'id':'legacy-job', 'status':'completed'})
        dialog.reload_jobs(identifier)
        self.assertIn('尚未保存', dialog.output_detail.text())
        with patch('app_plugins.builtin.ai_model_client.video_ui.read_provider_key', return_value=key):
            with patch('app_plugins.builtin.ai_model_client.video_service.requests.request',
                       side_effect=[base.Response({}, 404), base.Response({}, headers={'Content-Type':'video/mp4'}, raw=b'recovered')]) as request:
                dialog.download_button.click()
                self.settled(dialog)
                self.assertIn('文件可能已过期', dialog.status.text())
                self.assertTrue(dialog.download_button.isEnabled())
                self.assertFalse(dialog.open_button.isEnabled())
                dialog.download_button.click()
                self.settled(dialog)
                self.assertEqual([call.args for call in request.call_args_list],
                                 [('GET', 'https://openrouter.ai/api/v1/videos/legacy-job/content')] * 2)
        self.assertEqual(dialog.jobs.saved_output(dialog.jobs.get(identifier)).read_bytes(), b'recovered')

    def test_private_completion_only_downloads_when_explicitly_saved(self):
        private = self.dialog.open_private_chat()
        dialog = private.open_video()
        key = 'synthetic-key'
        identifier = dialog.jobs.prepare(dict(model='google/veo-3.1', prompt='test'), {}, {}, 'test', fingerprint(key))
        dialog.jobs.apply(identifier, {'id':'private-job', 'status':'pending'})
        dialog.reload_jobs(identifier)
        path = self.store.root / 'explicit.mp4'
        responses = [
            base.Response({'id':'private-job', 'status':'completed'}),
            base.Response({}, headers={'Content-Type':'video/mp4'}, raw=b'saved-private'),
        ]
        with patch('app_plugins.builtin.ai_model_client.video_ui.read_provider_key', return_value=key):
            with patch('app_plugins.builtin.ai_model_client.video_service.requests.request', side_effect=responses) as request:
                dialog.check_selected()
                self.settled(dialog)
                self.assertEqual(request.call_count, 1)
                self.assertIsNone(dialog.jobs.saved_output(dialog.jobs.get(identifier)))
                self.assertFalse(dialog.jobs.get(identifier)['options'].get('download_pending'))
                with patch.object(QtWidgets.QFileDialog, 'getSaveFileName', return_value=(str(path), '')):
                    dialog.save_button.click()
                    self.settled(dialog)
                self.assertEqual(request.call_args.args, ('GET', 'https://openrouter.ai/api/v1/videos/private-job/content'))
        dialog.close()
        self.assertEqual(path.read_bytes(), b'saved-private')

    def test_private_window_close_clears_memory_store(self):
        private=self.dialog.open_private_chat();dialog=private.open_video();store=dialog.jobs.store
        self.assertTrue(dialog.is_private);self.assertIsNone(store.path)
        self.assertIn(dialog,self.dialog.child_chat_windows())
        dialog.close();self.assertTrue(store.closed)

    def test_close_during_preflight_cannot_submit_hidden_job(self):
        dialog=self.open_video();started,release=threading.Event(),threading.Event()
        def slow(_self,job):started.set();release.wait(3);return catalog()
        try:
            with patch('app_plugins.builtin.ai_model_client.video_ui.read_provider_key',return_value='synthetic-key'):
                with patch.object(VideoAPI,'catalog',new=slow):
                    with patch('app_plugins.builtin.ai_model_client.video_service.requests.request') as request:
                        dialog.preflight();self.wait(started.is_set);dialog.close();release.set();self.settled(dialog)
                        request.assert_not_called()
        finally:release.set()
        self.assertEqual(dialog.jobs.rows(),[])

    def test_unknown_submission_displays_no_fake_actual_zero(self):
        dialog=self.open_video();identifier=dialog.jobs.prepare(build_body(catalog()[0],parameters(),'未知提交',{}),estimate(catalog()[0],parameters()),{},'Key',fingerprint('key'))
        dialog.jobs.update(identifier,state='unknown');dialog.reload_jobs(identifier)
        self.assertIn('待接口返回',dialog.job_table.item(0,3).text())
        self.assertIn('勿重复',dialog.job_table.item(0,4).text())
        self.assertTrue(dialog.bind_button.isEnabled())

    def test_refresh_prices_preserves_selected_duration_resolution_and_sound(self):
        dialog=self.open_video()
        dialog.duration.setCurrentIndex(dialog.duration.findData(8));dialog.resolution.setCurrentText('4K');dialog.audio.setChecked(False)
        before=dialog.params();dialog.fill_models(catalog())
        self.assertEqual(dialog.params(),before)

    def test_private_query_thread_is_still_tracked_after_private_chat_close(self):
        private=self.dialog.open_private_chat();dialog=private.open_video();store=dialog.jobs.store
        started,release=threading.Event(),threading.Event()
        def slow(_self,job):started.set();release.wait(3);job.check_canceled();return catalog()
        try:
            with patch.object(VideoAPI,'catalog',new=slow):
                dialog.refresh_catalog();self.wait(started.is_set);private.close();self.app.processEvents()
                plugin=base.AIModelClientPlugin();plugin.dialog=self.dialog
                self.assertFalse(plugin.can_close()[0]);self.assertIn(dialog,self.dialog.child_chat_windows())
                release.set();self.wait(lambda:dialog.handle is None)
        finally:release.set()
        self.assertTrue(store.closed)

    def test_auto_poll_is_bounded_and_does_not_resubmit(self):
        dialog=self.open_video()
        identifier=dialog.jobs.prepare(build_body(catalog()[0],parameters(),'自动查询',{}),estimate(catalog()[0],parameters()),{},'Key',fingerprint('key'))
        dialog.jobs.apply(identifier,{'id':'job-poll','status':'pending'})
        later = dialog.jobs.get(identifier)['created'] + 1801
        with patch('app_plugins.builtin.ai_model_client.video_ui.time.time', return_value=later):
            with patch('app_plugins.builtin.ai_model_client.video_service.requests.request') as request:
                dialog.auto.setChecked(True)
                dialog.poll_next()
                request.assert_not_called()
            self.assertFalse(dialog.timer.isActive())
            self.assertIn('超过30分钟', dialog.job_detail.text())
            self.assertTrue(dialog.check_button.isEnabled())

    def pending_job(self, dialog, server_id, key='synthetic-key'):
        identifier = dialog.jobs.prepare(dict(model='google/veo-3.1', prompt='queued test'),
                                         {}, {}, 'test', fingerprint(key))
        dialog.jobs.apply(identifier, {'id': server_id, 'status': 'pending'})
        return identifier

    def test_continuous_submissions_auto_poll_both_without_changing_selection(self):
        dialog = self.open_video()
        dialog.auto.setChecked(True)
        responses = [
            base.Response({'id': 'first-job', 'status': 'pending'}),
            base.Response({'id': 'second-job', 'status': 'pending'}),
            base.Response({'id': 'first-job', 'status': 'in_progress'}),
            base.Response({'id': 'second-job', 'status': 'in_progress'}),
            base.Response({'id': 'first-job', 'status': 'completed'}),
            base.Response({}, headers={'Content-Type': 'video/mp4'}, raw=b'first-video'),
            base.Response({'id': 'second-job', 'status': 'completed'}),
            base.Response({}, headers={'Content-Type': 'video/mp4'}, raw=b'second-video'),
        ]
        with patch('app_plugins.builtin.ai_model_client.video_ui.read_provider_key', return_value='synthetic-key'), \
             patch.object(VideoAPI, 'catalog', return_value=catalog()), \
             patch.object(QtWidgets.QMessageBox, 'exec', return_value=QtWidgets.QMessageBox.StandardButton.Yes), \
             patch('app_plugins.builtin.ai_model_client.video_service.requests.request', side_effect=responses) as request:
            for _ in range(2):
                dialog.preflight()
                self.settled(dialog)
            selected = dialog.selected_job()
            self.assertEqual(dialog.jobs.get(selected)['options']['server_id'], 'second-job')
            for _ in range(4):
                self.assertTrue(dialog.timer.isActive())
                dialog.poll_next()
                self.settled(dialog)
                self.assertEqual(dialog.selected_job(), selected)
            calls = [(c.args[0], c.args[1].removeprefix('https://openrouter.ai/api/v1/videos'))
                     for c in request.call_args_list]
            self.assertEqual(calls, [('POST', ''), ('POST', ''),
                 ('GET', '/first-job'), ('GET', '/second-job'), ('GET', '/first-job'), ('GET', '/first-job/content'),
                 ('GET', '/second-job'), ('GET', '/second-job/content')])
        self.assertFalse(dialog.timer.isActive())
        self.assertEqual(len(dialog.jobs.rows()), 2)
        for row in dialog.jobs.rows():
            expected = row['options']['server_id'].replace('-job', '-video').encode()
            self.assertEqual(dialog.jobs.saved_output(row).read_bytes(), expected)

    def test_reopen_resumes_eligible_jobs_and_one_failed_query_preserves_other_jobs(self):
        dialog = self.open_video()
        failed = self.pending_job(dialog, 'failed-query')
        other_key = self.pending_job(dialog, 'other-account', key='different-key')
        waiting = self.pending_job(dialog, 'waiting-job')
        dialog.auto.setChecked(True)
        dialog.close()
        self.assertFalse(dialog.timer.isActive())
        reopened = VideoDialog(dialog.context, VideoJobs(base.ChatStore(dialog.jobs.store.root)))
        try:
            reopened.show()
            self.assertTrue(reopened.auto.isChecked())
            self.assertTrue(reopened.timer.isActive())
            responses = [
                base.Response({'error': 'temporary'}, 502),
                base.Response({'id': 'waiting-job', 'status': 'in_progress'}),
                base.Response({'id': 'waiting-job', 'status': 'in_progress'}),
            ]
            with patch('app_plugins.builtin.ai_model_client.video_ui.read_provider_key',
                       return_value='synthetic-key'), patch(
                    'app_plugins.builtin.ai_model_client.video_service.requests.request', side_effect=responses) as request:
                for _ in range(3):
                    reopened.poll_next()
                    self.settled(reopened)
                self.assertEqual([call.args[1].rsplit('/', 1)[1] for call in request.call_args_list],
                                 ['failed-query', 'waiting-job', 'waiting-job'])
                self.assertEqual(reopened.jobs.get(other_key)['options']['state'], 'pending')
                self.assertEqual(reopened.jobs.get(waiting)['options']['state'], 'in_progress')
                reopened.reload_jobs(failed)
                self.assertIn('可手动查询', reopened.job_detail.text())
                reopened.stop()
                self.assertFalse(reopened.timer.isActive())
                reopened.poll_next()
                self.assertEqual(request.call_count, 3)
        finally:
            reopened.close()
            reopened.deleteLater()
        after_pause = VideoDialog(dialog.context, VideoJobs(base.ChatStore(dialog.jobs.store.root)))
        try:
            after_pause.show()
            self.assertFalse(after_pause.auto.isChecked())
            self.assertFalse(after_pause.timer.isActive())
        finally:
            after_pause.close()
            after_pause.deleteLater()

    def test_close_during_download_recovers_original_after_reopen(self):
        dialog = self.open_video()
        identifier = self.pending_job(dialog, 'interrupted-video')
        dialog.auto.setChecked(True)
        paused = threading.Event()
        release = threading.Event()

        class Stream(base.Response):
            def iter_content(self, size):
                yield b'half'
                paused.set()
                release.wait(5)
                yield b'rest'

        pending = base.Response({'id': 'interrupted-video', 'status': 'completed', 'usage': {'cost': .42}})
        partial = Stream({}, headers={'Content-Type': 'video/mp4', 'Content-Length': '8'})
        complete = base.Response({}, headers={'Content-Type': 'video/mp4', 'Content-Length': '8'}, raw=b'whole-mp')
        reopened = None
        try:
            with patch('app_plugins.builtin.ai_model_client.video_ui.read_provider_key', return_value='synthetic-key'), \
                 patch('app_plugins.builtin.ai_model_client.video_service.requests.request',
                       side_effect=[pending, partial, complete]) as request:
                dialog.poll_next()
                self.wait(lambda: paused.is_set() and '50%' in dialog.status.text())
                self.assertIn('50%', dialog.job_table.item(0, 4).text())
                row = dialog.jobs.get(identifier)
                self.assertTrue(row['options']['download_pending'])
                target = dialog.jobs.default_output(row)
                dialog.close()
                release.set()
                self.settled(dialog)
                self.assertFalse(target.exists())
                self.assertFalse(list(target.parent.glob('*.tmp')))
                reopened = VideoDialog(dialog.context, VideoJobs(base.ChatStore(dialog.jobs.store.root)))
                reopened.show()
                self.assertTrue(reopened.timer.isActive())
                reopened.poll_next()
                self.settled(reopened)
                self.assertEqual([c.args for c in request.call_args_list],
                    [('GET', 'https://openrouter.ai/api/v1/videos/interrupted-video'),
                     ('GET', 'https://openrouter.ai/api/v1/videos/interrupted-video/content'),
                     ('GET', 'https://openrouter.ai/api/v1/videos/interrupted-video/content')])
            self.assertEqual(target.read_bytes(), b'whole-mp')
            self.assertEqual(reopened.job_table.item(0, 4).text(), '本地已保存')
            self.assertTrue(reopened.open_button.isEnabled())
            self.assertFalse(reopened.timer.isActive())
            self.assertFalse(reopened.jobs.get(identifier)['options']['download_pending'])
        finally:
            release.set()
            if reopened is not None:
                reopened.close()
                reopened.deleteLater()

    def test_unavailable_original_disables_automatic_attempts_and_preserves_manual_retry(self):
        dialog = self.open_video()
        identifier = self.pending_job(dialog, 'unavailable-video')
        dialog.jobs.apply(identifier, {'id': 'unavailable-video', 'status': 'completed'})
        dialog.auto.setChecked(True)
        with patch('app_plugins.builtin.ai_model_client.video_ui.read_provider_key', return_value='synthetic-key'), \
             patch('app_plugins.builtin.ai_model_client.video_service.requests.request',
                   return_value=base.Response({}, 410)) as request:
            dialog.poll_next()
            self.settled(dialog)
            self.assertEqual(request.call_count, 1)
        dialog.close()
        reopened = VideoDialog(dialog.context, VideoJobs(base.ChatStore(dialog.jobs.store.root)))
        try:
            reopened.show()
            self.assertFalse(reopened.timer.isActive())
            self.assertIn('文件可能已过期', reopened.job_detail.text())
            self.assertEqual(reopened.download_button.text(), '重试下载')
            self.assertTrue(reopened.download_button.isEnabled())
        finally:
            reopened.close()
            reopened.deleteLater()

    def test_key_changed_after_cost_review_prevents_charging_old_key(self):
        dialog=self.open_video()
        with patch('app_plugins.builtin.ai_model_client.video_ui.read_provider_key',side_effect=['key-before','key-after']):
            with patch.object(VideoAPI,'catalog',return_value=catalog()):
                with patch('app_plugins.builtin.ai_model_client.video_ui.QtWidgets.QMessageBox.exec',return_value=QtWidgets.QMessageBox.StandardButton.Yes):
                    with patch('app_plugins.builtin.ai_model_client.video_service.requests.request') as request:
                        dialog.preflight();self.settled(dialog);request.assert_not_called()
        self.assertEqual(dialog.jobs.rows(),[]);self.assertIn('Key已经改变',dialog.status.text())

    def test_close_during_post_keeps_cloud_id_and_never_auto_resubmits(self):
        dialog=self.open_video();started,release=threading.Event(),threading.Event()
        def reply(*args,**kwargs):started.set();release.wait(3);return base.Response({'id':'job-survived-close','status':'pending'})
        try:
            with patch('app_plugins.builtin.ai_model_client.video_ui.read_provider_key',return_value='synthetic-key'):
                with patch.object(VideoAPI,'catalog',return_value=catalog()):
                    with patch('app_plugins.builtin.ai_model_client.video_ui.QtWidgets.QMessageBox.exec',return_value=QtWidgets.QMessageBox.StandardButton.Yes):
                        with patch('app_plugins.builtin.ai_model_client.video_service.requests.request',side_effect=reply) as request:
                            dialog.preflight();self.wait(started.is_set);dialog.close();release.set();self.settled(dialog)
                            self.assertEqual(request.call_count,1)
        finally:release.set()
        self.assertEqual(dialog.jobs.rows()[0]['options']['server_id'],'job-survived-close')
        self.assertFalse(dialog.timer.isActive())

    def test_purge_runs_in_worker_and_exit_does_not_interrupt_cleanup(self):
        dialog=self.open_video();identifier=dialog.jobs.prepare(build_body(catalog()[0],parameters(),'删除UI记录',{}),estimate(catalog()[0],parameters()),{},'Key',fingerprint('key'))
        dialog.reload_jobs(identifier);original=dialog.jobs.purge;started,release=threading.Event(),threading.Event()
        def slow(target):started.set();release.wait(3);original(target)
        try:
            with patch.object(dialog.jobs,'purge',side_effect=slow):
                with patch('app_plugins.builtin.ai_model_client.video_ui.QtWidgets.QMessageBox.exec',return_value=QtWidgets.QMessageBox.StandardButton.Yes):
                    dialog.delete_job();self.wait(started.is_set)
                    self.assertEqual(dialog.operation['type'],'purge')
                    plugin=base.AIModelClientPlugin();plugin.dialog=self.dialog
                    self.assertFalse(plugin.can_close()[0]);self.assertFalse(dialog.handle.canceled.is_set())
                    release.set();self.settled(dialog)
        finally:release.set()
        self.assertEqual(dialog.jobs.rows(),[])
