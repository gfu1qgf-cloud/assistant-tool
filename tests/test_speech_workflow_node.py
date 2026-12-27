import base64
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import httpx
from elevenlabs.client import ElevenLabs
from qt_compat import QtCore, QtWidgets

from app_plugins.builtin import speech_workflow as speech
from app_plugins.builtin.task_audio_subtitle import TaskAudioSubtitlePlugin
from model.node_workflow.contracts import DirectoryRef, NodeDefinition, NodePort, TaskSnapshot
from model.node_workflow.global_data import WorkflowGlobals
from model.node_workflow.graph import GraphError, NodeRegistry, empty_graph, new_node, register_core
from model.node_workflow.preview import run_data_workflow
from model.node_workflow.tasks import prepare_job


def params(**settings):
    return {**speech.DEFAULTS, **settings}


class SpeechTests(unittest.TestCase):
    def test_real_sdk_serializes_numerical_settings_dictionary_and_effects(self):
        def receive(request):
            self.assertEqual(request.url.path, '/v1/text-to-speech/demoVoice')
            self.assertEqual(request.url.params['output_format'], 'wav_24000')
            body = json.loads(request.content)
            self.assertEqual(body['text'], '[whispers] Pôvodný text.')
            self.assertEqual(body['model_id'], 'eleven_v4_turbo')
            self.assertEqual(body['voice_settings'], {'stability': .31, 'similarity_boost': .68,
                                                      'clone_strength': .4})
            self.assertEqual(body['pronunciation_dictionary_locators'], [
                {'pronunciation_dictionary_id': 'some-dict', 'version_id': 'first-version'}])
            self.assertEqual(body['audio_effects'], {'distance': .2, 'pan': -.25, 'environment_id': 'room',
                                                     'send_level': .35})
            self.assertEqual(body['seed'], 4294967295)
            self.assertEqual(body['language_code'], 'sk')
            self.assertEqual(body['apply_text_normalization'], 'off')
            self.assertEqual(body['previous_text'], 'Predtým.')
            return httpx.Response(200, content=b'RIFF')

        p = params(model='eleven_v4_turbo', override='yes', stability=.31, similarity=.68,
                   clone_override='yes', clone_strength=.4, effects='yes', distance=.2, pan=-.25,
                   environment_id='room', send_level=.35, dictionary_1='some-dict',
                   dictionary_version_1='first-version', seed='4294967295', language='SK',
                   normalization='off', previous_text='Predtým.', format='wav_24000')
        speech.validate_parameters(p)
        with httpx.Client(transport=httpx.MockTransport(receive)) as transport:
            client = ElevenLabs(api_key='mock-only', httpx_client=transport)
            result = client.text_to_speech.convert(**speech.eleven_options(p, '[whispers] Pôvodný text.', 'demoVoice'))
            self.assertEqual(b''.join(result), b'RIFF')

    def test_unsupported_overrides_are_not_sent(self):
        def options(**p):
            return speech.eleven_options(params(**p), '测试', 'voice')
        v3 = options(model='eleven_v3', override='yes', stability_v3='robust', speed=1.2,
                     style=.5, next_text='stored from v2', similarity=.2)
        self.assertEqual(v3['voice_settings'].model_dump(exclude_none=True), {'stability': 1.})
        self.assertNotIn('next_text', v3)
        self.assertNotIn('voice_settings', options(override='no', clone_override='yes'))
        v2 = options(model='eleven_multilingual_v2', override='yes', language='sk')
        self.assertNotIn('language_code', v2)
        self.assertEqual(v2['voice_settings'].speed, 1.)
        self.assertTrue(v2['voice_settings'].use_speaker_boost)
        with self.assertRaisesRegex(ValueError, '版本 ID'):
            speech.validate_parameters(params(dictionary_3='missing-version'))

    def test_preview_or_bad_input_never_launches_generation(self):
        context = Mock()
        context.workflow_globals = WorkflowGlobals.create('detail', is_preview=True)
        with patch.object(speech, 'generate_elevenlabs') as cloud:
            with self.assertRaisesRegex(ValueError, '预览'):
                speech.build({}, params(), context)
            context.workflow_globals = WorkflowGlobals.create('detail')
            with self.assertRaisesRegex(ValueError, '5000'):
                speech.build({'text': 'a'*5001}, params(model='eleven_v3'), context)
            with self.assertRaisesRegex(ValueError, '声音'):
                speech.build({'text': '有文案', 'voice': 'bad/id'}, params(), context)
            cloud.assert_not_called()

    def test_runtime_directory_and_inputs_override_and_no_partials_or_overwrites(self):
        with TemporaryDirectory() as folder:
            directory = Path(folder)
            context = Mock(workflow_globals=WorkflowGlobals.create('detail'), task=None)
            p = params(provider='edge', text='ignore me', directory='ignored by port')
            ports = {'text': '接入的文字', 'voice': 'sk-SK-ViktoriaNeural', 'directory': DirectoryRef(folder)}

            def partial(_p, text, voice, target, _context):
                self.assertEqual((text, voice), ('接入的文字', 'sk-SK-ViktoriaNeural'))
                target.write_bytes(b'partial')
                raise ValueError('网络失败')

            with patch.object(speech, 'generate_edge', side_effect=partial):
                with self.assertRaisesRegex(ValueError, '网络失败'):
                    speech.build(ports, p, context)
            self.assertEqual(list(directory.iterdir()), [])
            with patch.object(speech, 'generate_edge', side_effect=lambda *a: a[3].write_bytes(b'mp3')):
                first = speech.build(ports, p, context)
                second = speech.build(ports, p, context)
            self.assertNotEqual(first['path'], second['path'])
            self.assertEqual(first['audio'].verify().data_type, 'audio')
            self.assertEqual(Path(first['path']).parent, directory.resolve())
            self.assertEqual(len(list(directory.iterdir())), 2)

    def test_edge_transport_writes_only_audio_and_sends_values(self):
        async def stream():
            yield {'type': 'WordBoundary', 'text': 'test'}
            yield {'type': 'audio', 'data': b'audio'}
        service = Mock()
        service.stream.return_value = stream()
        with TemporaryDirectory() as directory, patch('edge_tts.Communicate', return_value=service) as edge:
            output = Path(directory) / 'test.mp3'
            # Mocked async iterator never suspends; avoid asyncio's internal Windows
            # socketpair, which the release test's no-network guard also blocks.
            coroutine = speech.write_edge(params(edge_rate=10, edge_pitch=-8, edge_volume=3),
                                          '測試', 'sk-SK-LukasNeural', output, Mock())
            with self.assertRaises(StopIteration):
                coroutine.send(None)
            self.assertEqual(output.read_bytes(), b'audio')
            edge.assert_called_once_with('測試', 'sk-SK-LukasNeural', rate='+10%', pitch='-8Hz', volume='+3%',
                                         connect_timeout=10, receive_timeout=30)

    def test_connected_empty_value_never_falls_back_to_panel_settings(self):
        registry = NodeRegistry()
        register_core(registry)
        speech.register_speech_node(SimpleNamespace(register_node=lambda node: registry.register('task_audio_subtitle', node)))
        for key, title, dtype in (('directory', '保存目录', 'directory'), ('voice', '声音 ID', 'text'),
                                  ('text', '配音文案', 'text')):
            registry.register('test', NodeDefinition(f'test.{key}', '空值来源',
                outputs=(NodePort('value', '空值', dtype, required=False),), build=lambda *_: {'value': None}))
            source, speech_node, sink = (new_node(registry.definitions[kind]) for kind in
                                         (f'test.{key}', speech.KIND, 'core.py_output'))
            graph = empty_graph()
            graph.update(nodes=[source, speech_node, sink], output_node=sink['id'],
                         connections=[[source['id'], 'value', speech_node['id'], key],
                                      [speech_node['id'], 'result', sink['id'], 'value']])
            with self.subTest(key=key), TemporaryDirectory() as folder:
                speech_node['params'].update(provider='edge', text='手填文案', directory=folder)
                runner = SimpleNamespace(check_canceled=lambda: None, report=lambda *_: None)
                payload, _ = prepare_job(graph, registry, None, None)
                with patch.object(speech, 'generate_edge') as gen:
                    with self.assertRaisesRegex(GraphError, title + '”已接线，但上游没有提供值'):
                        run_data_workflow(payload, runner, registry=registry)
                    gen.assert_not_called()
                self.assertEqual(list(Path(folder).iterdir()), [])

    def test_paid_transport_ambiguous_failure_does_not_switch_key(self):
        from model.ElevenLabsKeyPolicy import KeyCandidates

        requests = []
        def transport(request):
            requests.append(request)
            raise httpx.ReadTimeout('private payload must not be displayed')
        with TemporaryDirectory() as directory, httpx.Client(transport=httpx.MockTransport(transport)) as transport:
            client = ElevenLabs(api_key='mock-only', httpx_client=transport)
            context = Mock(workflow_globals=WorkflowGlobals.create('detail'), task=None, node_prepared={'binding': 'opaque'})
            keys = KeyCandidates(['first-example-key', 'second-example-key'], {}, {})
            with patch('model.ElevenLabsService.credentials_for_tts', return_value=(keys, None)), \
                    patch('model.AudioHelper.ElevenLabs', return_value=client) as initialized:
                with self.assertRaisesRegex(ValueError, '未生成音频') as result:
                    speech.build({}, params(directory=directory, text='valid', voice_id='voice'), context)
                self.assertNotIn('private payload', str(result.exception))
                initialized.assert_called_once()
                self.assertEqual(initialized.call_args.kwargs['api_key'], 'first-example-key')
                self.assertFalse(initialized.call_args.kwargs['httpx_client'].follow_redirects)
                self.assertEqual(len(requests), 1, 'An ambiguous paid request must never be sent twice')
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_timestamps_come_from_same_request_and_are_promoted_with_audio(self):
        from model.ElevenLabsKeyPolicy import KeyCandidates
        from model.ElevenLabsTimings import load_timings
        calls = []

        def receive(request):
            calls.append(request.url.path)
            return httpx.Response(200, json={'audio_base64': base64.b64encode(b'mp3').decode('ascii'),
                'alignment': {'characters': ['H', 'i'],
                              'character_start_times_seconds': [0, .1],
                              'character_end_times_seconds': [.1, .2]},
                'normalized_alignment': None})

        with TemporaryDirectory() as directory, httpx.Client(transport=httpx.MockTransport(receive)) as transport:
            client = ElevenLabs(api_key='mock-only', httpx_client=transport)
            context = Mock(workflow_globals=WorkflowGlobals.create('detail'), task=None, node_prepared={'binding': 'opaque'})
            keys = KeyCandidates(['example-key'], {}, {})
            with patch('model.ElevenLabsService.credentials_for_tts', return_value=(keys, None)), \
                    patch('model.AudioHelper.ElevenLabs', return_value=client), \
                    patch('model.AudioHelper._speech_ffmpeg', return_value='mock-ffmpeg'), \
                    patch('model.ElevenLabsSpeech.duration', return_value=1.):
                result = speech.build({}, params(directory=directory, text='Hi', voice_id='voice', timestamps='yes'), context)
            self.assertEqual(calls, ['/v1/text-to-speech/voice/with-timestamps'])
            self.assertEqual(load_timings(result['path'], 'Hi')[0]['text'], 'Hi')
            self.assertEqual(len(list(Path(directory).iterdir())), 3)

    def test_registered_node_runs_in_line_output_uses_task_directory(self):
        registry = NodeRegistry()
        register_core(registry)
        context = Mock(load_config=lambda: {'audio_settings': {}})
        context.register_node.side_effect = lambda node: registry.register('task_audio_subtitle', node)
        TaskAudioSubtitlePlugin().register(context)
        node = new_node(registry.definitions[speech.KIND])
        source = new_node(registry.definitions['core.task'])
        sink = new_node(registry.definitions['core.py_output'])
        graph = empty_graph()
        graph.update(execution_mode='line', nodes=[source, node, sink], output_node=sink['id'],
                     connections=[[source['id'], 'task_audio_text', node['id'], 'text'],
                                  [source['id'], 'task_audio_voice_id', node['id'], 'voice'],
                                  [node['id'], 'result', sink['id'], 'value']])
        node['params']['provider'] = 'edge'
        with TemporaryDirectory() as directory:
            task = TaskSnapshot('task', '测试', directory, '', 1, json.dumps(
                {'task_audio_text': 'Pôvodný text.', 'task_audio_voice_id': 'sk-SK-LukasNeural'}))
            payload, _ = prepare_job(graph, registry, task, context)
            context.prepare_elevenlabs.assert_not_called()
            runner = SimpleNamespace(check_canceled=lambda: None, report=lambda *_: None)
            with patch.object(speech, 'generate_edge', side_effect=lambda *a: a[3].write_bytes(b'mp3')) as gen:
                result = run_data_workflow(payload, runner, registry=registry)
                self.assertEqual(gen.call_args.args[1:3], ('Pôvodný text.', 'sk-SK-LukasNeural'))
                self.assertEqual(len(list((Path(directory) / '节点配音').glob('*.mp3'))), 1)
                self.assertEqual(result['status'], 'completed')
                self.assertEqual(result['task_label'], '测试')


class SpeechInspectorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def test_canvas_wires_lock_relevant_controls_and_disconnect_restores_manual_values(self):
        from PYUI.node_workspace import NodeWorkspace
        from model.BackgroundTasks import BackgroundTaskManager
        from app_plugins.builtin.speech_workflow_ui import SpeechInspector

        tasks, window = BackgroundTaskManager(), QtWidgets.QWidget()
        window.appendLog = Mock()
        registry = NodeRegistry()
        register_core(registry)
        speech.register_speech_node(SimpleNamespace(register_node=lambda node: registry.register('task_audio_subtitle', node)))
        host = SimpleNamespace(available_nodes=lambda: registry, background_tasks=tasks, main_window=window)
        workspace = NodeWorkspace(host)
        try:
            task, speech_node, sink = (new_node(registry.definitions[kind]) for kind in
                                      ('core.task', speech.KIND, 'core.py_output'))
            speech_node['params'].update(directory='手填目录', text='手填文案', voice_id='SavedVoice')
            graph = empty_graph()
            graph.update(execution_mode='line', nodes=[task, speech_node, sink], output_node=sink['id'],
                         connections=[[speech_node['id'], 'result', sink['id'], 'value']])
            workspace.replace_graph(graph)
            node_id = speech_node['id']
            workspace.scene.nodes[node_id].setSelected(True)

            def editor():
                return workspace.inspector.widget().findChild(SpeechInspector)

            def wire(output, field):
                scene = workspace.scene
                scene.port_pressed(scene.nodes[task['id']].ports[(True, output)])
                scene.port_pressed(scene.nodes[node_id].ports[(False, field)])
                workspace.flush_canvas_changes()

            self.assertTrue(editor().directory_button.isEnabled())
            wire('task_path', 'directory')
            self.assertFalse(editor().controls['directory'].isEnabled())
            self.assertFalse(editor().directory_button.isEnabled())
            self.assertTrue(editor().controls['text'].isEnabled())
            hint = editor().controls['directory'].toolTip()
            self.assertIn('由连线提供', hint)
            self.assertIn('任务路径', hint)
            self.assertEqual(editor().controls['directory'].text(), '手填目录')

            wire('task_audio_text', 'text')
            wire('task_audio_voice_id', 'voice')
            self.assertFalse(editor().controls['voice_id'].isEnabled())
            self.assertFalse(editor().tag_button.isEnabled())
            self.assertFalse(editor().controls['text'].isEnabled())
            self.assertTrue(editor().controls['name'].isEnabled())
            editor().controls['provider'].setCurrentIndex(1)
            self.assertFalse(editor().controls['edge_voice'].isEnabled())
            editor().controls['provider'].setCurrentIndex(0)

            # Exercise the same graph edit and deferred refresh used by the
            # edge context menu, then undo it while keeping the node selected.
            workspace.graph['connections'] = [edge for edge in workspace.graph['connections'] if edge[2] != node_id]
            workspace.scene.schedule_refresh()
            workspace.flush_canvas_changes()
            self.assertTrue(editor().controls['directory'].isEnabled())
            self.assertTrue(editor().directory_button.isEnabled())
            self.assertTrue(editor().controls['text'].isEnabled())
            self.assertTrue(editor().controls['voice_id'].isEnabled())
            self.assertTrue(editor().tag_button.isEnabled())
            self.assertEqual(editor().controls['directory'].text(), '手填目录')
            self.assertEqual(editor().controls['text'].toPlainText(), '手填文案')
            self.assertEqual(editor().controls['voice_id'].currentText(), 'SavedVoice')
            workspace.undo()
            self.assertFalse(editor().controls['directory'].isEnabled())
            self.assertFalse(editor().directory_button.isEnabled())
            workspace.redo()
            self.assertTrue(editor().controls['directory'].isEnabled())
        finally:
            workspace.deleteLater()
            window.deleteLater()
            tasks.shutdown()
            tasks.deleteLater()
            self.app.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)

    def test_line_ui_queues_pure_audio_without_video_runtime(self):
        from PYUI.node_workspace import NodeWorkspace
        from model.BackgroundTasks import BackgroundTaskManager

        tasks, window = BackgroundTaskManager(), QtWidgets.QWidget()
        window.appendLog = Mock()
        registry = NodeRegistry()
        register_core(registry)
        speech.register_speech_node(SimpleNamespace(register_node=lambda node: registry.register('task_audio_subtitle', node)))
        host = SimpleNamespace(available_nodes=lambda: registry, background_tasks=tasks, main_window=window)
        workspace = NodeWorkspace(host)
        try:
            with TemporaryDirectory() as dir:
                t = TaskSnapshot('key', '只配音的行', dir, '', 1, '{}')
                node, sink = (new_node(registry.definitions[key]) for key in (speech.KIND, 'core.py_output'))
                node['params'].update(text='Hello', provider='edge')
                graph = empty_graph()
                graph.update(execution_mode='line', nodes=[node, sink], output_node=sink['id'],
                             connections=[[node['id'], 'result', sink['id'], 'value']])
                workspace.replace_graph(graph)
                workspace.bound_tasks = [t]
                with patch('PYUI.node_workspace.resolve_tools', side_effect=AssertionError('纯配音不需要 FFmpeg')), \
                        patch.object(speech, 'generate_edge', side_effect=lambda *a: a[3].write_bytes(b'mp3')):
                    workspace.run()
                    end = time.monotonic() + 5
                    while any(h.isRunning() for h in workspace.task_handles.values()) and time.monotonic() < end:
                        self.app.processEvents()
                        time.sleep(.01)
                    self.app.processEvents()
                    row = workspace.results.topLevelItem(0)
                    self.assertEqual(row.text(1), '完成')
                    self.assertIn('节点配音', row.text(2))
        finally:
            workspace.deleteLater()
            window.deleteLater()
            tasks.shutdown()
            tasks.deleteLater()
            self.app.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)

    def test_narrow_inspector_selects_saved_voice_and_only_shows_model_settings(self):
        from PYUI.node_workspace import NodeWorkspace
        from model.BackgroundTasks import BackgroundTaskManager
        from app_plugins.builtin.speech_workflow_ui import SpeechInspector

        tasks, window = BackgroundTaskManager(), QtWidgets.QWidget()
        window.appendLog = Mock()
        registry = NodeRegistry()
        register_core(registry)
        context = SimpleNamespace(register_node=lambda definition: registry.register('task_audio_subtitle', definition),
            load_config=lambda: {'audio_settings': {'现有声线': {'model': 'elevenlabs', 'voices': [{'id': 'SavedVoice'}]}},
                                 'elevenlabs_api_keys': ['do-not-copy']})
        speech.register_speech_node(context)
        host = SimpleNamespace(available_nodes=lambda: registry, background_tasks=tasks, main_window=window)
        workspace = NodeWorkspace(host)
        try:
            workspace.resize(1040, 620)
            workspace.show()
            workspace.add_node(speech.KIND)
            workspace.inspector.parentWidget().setSizes([810, 220])
            self.app.processEvents()
            editor = workspace.inspector.widget().findChild(SpeechInspector)
            self.assertNotIn('seed', editor.controls)
            self.assertNotIn('previous_text', editor.controls)
            editor.controls['override'].setCurrentIndex(1)
            editor.controls['voice_id'].activated.emit(0)
            node = workspace.graph['nodes'][-1]
            self.assertEqual(node['params']['voice_id'], 'SavedVoice')
            self.assertNotIn('do-not-copy', json.dumps(node))
            self.assertFalse(editor.rows['similarity'].isHidden())
            self.assertTrue(editor.rows['speed'].isHidden())
            editor.advanced.setChecked(True)
            self.assertIn('previous_text', editor.controls)
            editor.controls['seed'].setText('47')
            editor.advanced.setChecked(False)
            self.assertTrue(editor.rows['seed'].isHidden())
            editor.advanced.setChecked(True)
            self.assertEqual(editor.controls['seed'].text(), '47')
            self.assertEqual(node['params']['seed'], '47')
            editor.controls['model'].setCurrentIndex(editor.controls['model'].findData('eleven_v3'))
            self.assertFalse(editor.rows['stability_v3'].isHidden())
            self.assertTrue(editor.rows['similarity'].isHidden())
            self.assertTrue(editor.rows['previous_text'].isHidden())
            editor.controls['model'].setCurrentIndex(editor.controls['model'].findData('eleven_multilingual_v2'))
            self.assertFalse(editor.rows['speed'].isHidden())
            self.assertTrue(editor.rows['language'].isHidden())
            self.app.processEvents()
            self.assertEqual(workspace.inspector.horizontalScrollBar().maximum(), 0)
            editor.controls['provider'].setCurrentIndex(1)
            self.assertFalse(editor.rows['edge_pitch'].isHidden())
            self.assertTrue(editor.rows['model'].isHidden())
            self.assertTrue(editor.advanced.isHidden())
        finally:
            workspace.deleteLater()
            window.deleteLater()
            tasks.shutdown()
            tasks.deleteLater()
            self.app.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
