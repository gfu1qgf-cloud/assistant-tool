from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from app_plugins.builtin.smart_video_editor import engine, recognition
from globalValue import GlobalValue


class SmartVideoGpuRecognitionTests(unittest.TestCase):
    def test_model_options_and_cpu_instance_are_preserved(self):
        values = GlobalValue()
        cpu, cuda = object(), object()
        with patch("globalValue.WhisperModel", side_effect=[cpu, cuda]) as create, \
             patch("globalValue.is_offline", return_value=False), \
             patch("ctranslate2.get_supported_compute_types",return_value={"int8_float32"}):
            self.assertIs(values.get_whisper_model("medium"), cpu)
            self.assertIs(values.get_whisper_model("medium", device="cuda"), cuda)
            self.assertIs(values.get_whisper_model("medium", device="cuda"), cuda)
            values.release_cuda_whisper_model()
            self.assertIs(values.get_whisper_model("medium"), cpu)
        self.assertEqual(create.call_args_list, [
            call("medium", device="cpu", compute_type="int8"),
            call("medium", device="cuda", compute_type="int8_float32", local_files_only=True),
        ])

    def test_cuda_prefers_supported_float16_without_network(self):
        values=GlobalValue()
        with patch("globalValue.WhisperModel") as create, patch("ctranslate2.get_supported_compute_types",return_value={"float16","int8_float32"}):
            values.get_whisper_model("medium",device="cuda")
        create.assert_called_once_with("medium",device="cuda",compute_type="float16",local_files_only=True)

    def test_missing_gpu_falls_back_for_rest_of_analysis(self):
        progress = Mock()
        model = Mock()
        model.transcribe.return_value = iter([]), object()
        recognizer = recognition.SmartVideoRecognizer("base", progress, lambda: False)
        with patch.object(recognition.ctranslate2, "get_cuda_device_count", return_value=0) as detect, \
             patch.object(recognition.globalValue, "get_whisper_model", return_value=model) as load, \
             patch.object(recognition.globalValue, "release_cuda_whisper_model"):
            recognizer.transcribe("a.mov", beam_size=5)
            recognizer.transcribe("b.mov", beam_size=5)
        detect.assert_called_once()
        self.assertEqual(load.call_args_list, [call("base"), call("base")])
        self.assertTrue(any("本批切换 CPU" in record.args[0] for record in progress.call_args_list))

    def test_separate_analysis_threads_use_the_same_cuda_worker(self):
        caller_ids, cuda_ids = [], []

        def transcribe(*_args, **_kwargs):
            cuda_ids.append(threading.get_ident())
            return iter([]), None

        def analyze():
            caller_ids.append(threading.get_ident())
            recognizer = recognition.SmartVideoRecognizer("base", Mock(), lambda: False)
            recognizer.transcribe("clip.mov")

        cuda = Mock(transcribe=transcribe)
        with patch.object(recognition.ctranslate2, "get_cuda_device_count", return_value=1), \
             patch.object(recognition.globalValue, "get_whisper_model", return_value=cuda):
            other = threading.Thread(target=analyze)
            other.start()
            analyze()
            other.join()
        self.assertEqual(len(set(caller_ids)), 2)
        self.assertEqual(len(cuda_ids), 2)
        self.assertEqual(len(set(cuda_ids)), 1)
        self.assertNotIn(cuda_ids[0], caller_ids)

    def test_gpu_initialization_failure_falls_back_to_same_model_on_cpu(self):
        cpu = Mock()
        cpu.transcribe.return_value = iter([]), object()
        recognizer = recognition.SmartVideoRecognizer("large-v3", Mock(), lambda: False)
        with patch.object(recognition.ctranslate2, "get_cuda_device_count", return_value=1), \
             patch.object(recognition.globalValue, "get_whisper_model",
                          side_effect=[RuntimeError("CUDA initialization failed"), cpu]) as load, \
             patch.object(recognition.globalValue, "release_cuda_whisper_model"):
            self.assertIs(recognizer.transcribe("clip.mov", beam_size=5), cpu.transcribe.return_value)
        self.assertEqual(load.call_args_list, [call("large-v3", device="cuda"), call("large-v3")])

    def test_gpu_iterator_failure_restarts_clip_and_only_caches_complete_cpu_result(self):
        def segment(text):
            return SimpleNamespace(text=text, words=[SimpleNamespace(text=text, word=text,
                                   start=0, end=1, probability=.9)])

        closed = []

        def partial():
            try:
                yield segment("partial")
                raise RuntimeError("CUDA out of memory")
            finally:
                closed.append(True)

        info = SimpleNamespace(language="cs", duration=1)
        cuda = Mock()
        cuda.transcribe.return_value = partial(), info
        cpu = Mock()
        cpu.transcribe.return_value = iter([segment("complete")]), info
        progress = Mock()
        recognizer = recognition.SmartVideoRecognizer("base", progress, lambda: False)
        with TemporaryDirectory() as work, \
             patch.object(recognition.ctranslate2, "get_cuda_device_count", return_value=1), \
             patch.object(recognition.globalValue, "get_whisper_model", side_effect=[cuda, cpu]) as load, \
             patch.object(recognition.globalValue, "release_cuda_whisper_model") as release:
            source = Path(work) / "clip.mov"
            source.touch()
            settings = engine.normalize_smart_video_editor_settings({})
            fresh = engine.transcribe_source(recognizer, source, "cs", work, settings)
            cached = engine.transcribe_source(recognizer, source, "cs", work, settings)
        self.assertEqual(fresh["text"], "complete")
        self.assertEqual([word["text"] for word in cached["words"]], ["complete"])
        self.assertTrue(cached["from_cache"])
        self.assertEqual(closed, [True])
        release.assert_called_once()
        self.assertEqual(load.call_args_list, [call("base", device="cuda"), call("base")])
        self.assertEqual(cuda.transcribe.call_args, cpu.transcribe.call_args)
        self.assertEqual(cpu.transcribe.call_args.kwargs,
                         {"language": "cs", "word_timestamps": True, "vad_filter": True, "beam_size": 5})

    def test_cancellation_during_gpu_iteration_does_not_start_cpu(self):
        canceled, closed = [], []

        def segments():
            try:
                canceled.append(True)
                yield object()
            finally:
                closed.append(True)

        cuda = Mock()
        cuda.transcribe.return_value = segments(), None
        recognizer = recognition.SmartVideoRecognizer("base", Mock(), lambda: bool(canceled))
        with patch.object(recognition.ctranslate2, "get_cuda_device_count", return_value=1), \
             patch.object(recognition.globalValue, "get_whisper_model", return_value=cuda) as load, \
             patch.object(recognition.globalValue, "release_cuda_whisper_model") as release:
            with self.assertRaises(InterruptedError):
                recognizer.transcribe("clip.mov")
        load.assert_called_once_with("base", device="cuda")
        release.assert_not_called()
        self.assertEqual(closed, [True])
