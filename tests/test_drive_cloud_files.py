"""A real OS callback using synthetic bytes only; no Google account or network."""
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
import os
import subprocess
import sys
import unittest

from model.DriveCloudFiles import Connection, NativeCloud, checked


class CloudFilesNativeTests(unittest.TestCase):
    @unittest.skipUnless(os.name == 'nt', 'native Windows test')
    def test_real_placeholder_survives_provider_reconnect(self):
        native = NativeCloud()
        data = b'genuine placeholder bytes\n' * 5500
        transfers, errors = [], []

        @contextmanager
        def fetch(identity, size):
            self.assertIn(identity, (b'unit-test-file', b'new-version'))
            payload = data if identity == b'unit-test-file' else data + b'new'
            self.assertEqual(size, len(payload))
            def read(offset, count):
                transfers.append((offset, count))
                return payload[offset:offset+count]
            yield read

        with TemporaryDirectory(prefix='lzx-cfapi-test-') as directory:
            root = Path(directory)
            native.register(root, b'isolated-native-smoke')
            try:
                native.register(root, b'isolated-native-smoke')
                path = root/'untouched.mp4'
                second = root/'offline.png'
                native.create(path, b'unit-test-file', len(data), 133800000000000000)
                native.create(second, b'unit-test-file', len(data), 133800000000000000)
                self.assertEqual(native.file_info(path)[1], 0)
                self.assertEqual(transfers, [])
                conn = Connection(native, root, fetch, errors.append)
                try:
                    script = "import sys; f=open(sys.argv[1], 'rb'); f.seek(90000); sys.stdout.buffer.write(f.read(10000))"
                    downloaded = subprocess.run([sys.executable, '-c', script, str(path)],
                                                capture_output=True, timeout=12)
                    self.assertEqual(downloaded.returncode, 0, (downloaded.stderr, errors, transfers))
                    self.assertEqual(downloaded.stdout, data[90000:100000])
                    self.assertTrue(transfers)
                finally:
                    conn.close()
                provider = Connection(native, root, fetch, errors.append)
                try:
                    native.hydrate(second, b'unit-test-file', 0, len(data))
                    native.pin(second, b'unit-test-file')
                    self.assertEqual(second.read_bytes(), data)
                    self.assertEqual(native.file_info(second)[3], 1)
                    native.update(second, b'unit-test-file', b'new-version',
                                  len(data)+3, 133800000100000000)
                    self.assertEqual(native.file_info(second)[:2], (b'new-version', 0))
                    native.hydrate(second, b'new-version', 0, len(data)+3)
                    self.assertEqual(second.read_bytes(), data+b'new')
                finally:
                    provider.close()
                self.assertEqual(errors, [])
            finally:
                checked(native.dll.CfUnregisterSyncRoot(str(root)), '注销测试目录')
