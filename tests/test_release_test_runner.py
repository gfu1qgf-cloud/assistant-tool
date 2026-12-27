import os
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
runner = runpy.run_path(str(ROOT/'packaging/run_tests_isolated.py'))


class ReleaseTestRunnerTests(unittest.TestCase):
    def test_ffmpeg_is_exposed_to_subprocess_and_unit_fixture_imports(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            ffmpeg = root/'runtime/ffmpeg/ffmpeg.exe'
            ffmpeg.parent.mkdir(parents=True); ffmpeg.touch()
            with patch.dict(os.environ, {'PATH':'previous'}, clear=True):
                env = runner['test_environment'](root)
            self.assertEqual(env['NODE_FFMPEG'], str(ffmpeg.resolve()))
            self.assertEqual(env['PATH'].split(os.pathsep)[0], str(ffmpeg.parent.resolve()))
            self.assertEqual(env['HF_HUB_OFFLINE'], '1')
        worker = (ROOT/'packaging/test_worker.py').read_text('utf8')
        self.assertIn("str(root / 'tests')", worker)
        self.assertIn('TemporaryDirectory', worker)
        self.assertIn('not callbacks', worker)
        self.assertIn('socket.socket.bind = checked_bind', worker)
        self.assertIn('socket.socket.connect = checked_connect', worker)
        self.assertIn('socket.socket.connect_ex = checked_connect_ex', worker)

    def test_network_guard_allows_only_the_designated_fixture_listener(self):
        import ast
        import socket
        import weakref
        from unittest.mock import Mock
        tree=ast.parse((ROOT/'packaging/test_worker.py').read_text('utf8'))
        run=next(node for node in tree.body if isinstance(node,ast.FunctionDef) and node.name=='run_module')
        names={'checked_bind','require_fixture','checked_connect','checked_connect_ex'}
        functions=[node for node in run.body if isinstance(node,ast.FunctionDef) and node.name in names]
        self.assertEqual({node.name for node in functions},names)
        ns=dict(socket=socket,fixture_listeners=weakref.WeakSet(),module='test_packet_video',
                original_bind=Mock(),original_connect=Mock(),original_connect_ex=Mock())
        # Exercise the real guard definitions with fake socket operations, never
        # make a network connection in a release-test runner unit test.
        exec(compile(ast.Module(body=functions,type_ignores=[]),'<guard fixture>','exec'),ns)
        class Fixture:
            family=socket.AF_INET
            type=socket.SOCK_STREAM
            listening=False
            def getsockname(self):return ('127.0.0.1',54321)
            def getsockopt(self,*_):return int(self.listening)
        listener=Fixture(); client=Fixture()
        for connect in ('checked_connect','checked_connect_ex'):
            with self.assertRaises(AssertionError):ns[connect](client,('192.0.2.1',54321))
            with self.assertRaises(AssertionError):ns[connect](client,listener.getsockname())
        ns['checked_bind'](listener,listener.getsockname())
        with self.assertRaises(AssertionError):ns['checked_connect'](client,listener.getsockname())
        listener.listening=True
        with self.assertRaises(AssertionError):ns['checked_connect'](client,('127.0.0.1',54322))
        ns['original_connect'].assert_not_called(); ns['original_connect_ex'].assert_not_called()
        ns['checked_connect'](client,listener.getsockname())
        ns['checked_connect_ex'](client,listener.getsockname())
        ns['original_connect'].assert_called_once_with(client,listener.getsockname())
        ns['original_connect_ex'].assert_called_once_with(client,listener.getsockname())
        ns['fixture_listeners'].clear(); ns['module']='test_release_test_runner'
        ns['checked_bind'](listener,listener.getsockname())
        with self.assertRaises(AssertionError):ns['checked_connect'](client,listener.getsockname())

    def test_nonzero_exit_is_preserved_not_relabelled_as_pass(self):
        import subprocess
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            with patch('subprocess.run', return_value=subprocess.CompletedProcess([], 7)):
                result = runner['execute_module'](root, 'test_synthetic', root, {})
            self.assertEqual(result['exit_code'], 7)
            self.assertFalse(result['timed_out'])

    def test_timeout_is_failure_with_a_persistent_log(self):
        import subprocess
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            with patch('subprocess.run', side_effect=subprocess.TimeoutExpired([], 1)):
                result=runner['execute_module'](root,'test_synthetic',root,{},timeout=1)
            self.assertEqual(result['exit_code'],124)
            self.assertTrue(result['timed_out'])
            self.assertIn('RELEASE_TEST_TIMEOUT',Path(result['log']).read_text('utf8'))
