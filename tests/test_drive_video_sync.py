from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from io import BytesIO
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import Mock, patch

from model.AppDataStorage import ApplicationStorage
from model.DriveCloudFiles import NativeCloud, checked
from model import DriveSyncWorker as worker, DriveVideoSync as sync

ROOT = 'RootDirectory112'
FOLDER = 'NestedDirFolder1'
VIDEO = 'VideoObject12345'
IMAGE = 'ImageObject12345'
SHEET = 'SheetObject12345'


def item(key, parent, name, mime, data=None, revision='one'):
    row = {'id':key, 'parents':[parent] if parent else [], 'name':name, 'mimeType':mime,
           'modifiedTime':'2026-11-21T12:00:00Z', 'version':revision}
    if data is not None:
        row.update(size=str(len(data)), headRevisionId=revision)
    return row


class Request:
    def __init__(self, value):
        self.value = value

    def execute(self, num_retries=0):
        return self.value


class FakeDrive:
    def __init__(self):
        self._http = Mock()
        self.entries = {}
        self.events = deque()
        self.version = 0
        self.lock = threading.Lock()
        self.list_count = 0
        self.entries[ROOT] = item(ROOT, '', '远端根', sync.FOLDER)

    def files(self):
        return self

    def changes(self):
        return self

    def get(self, fileId, **_kwargs):
        return Request(self.entries[fileId])

    def getStartPageToken(self, **_kwargs):
        return Request({'startPageToken': str(self.version)})

    def list(self, **options):
        with self.lock:
            if 'q' in options:
                self.list_count += 1
                parent = options['q'].split("'")[1]
                return Request({'files': [r for r in self.entries.values() if parent in r['parents']]})
            return Request({'changes': [row for seq, row in self.events if seq > int(options['pageToken'])],
                            'newStartPageToken': str(self.version)})

    def update(self, key, record):
        with self.lock:
            self.version += 1
            if record is None:
                self.entries.pop(key, None)
            else:
                self.entries[key] = record
            self.events.append((self.version, {'fileId':key, 'file':record, 'removed':record is None}))


class RuleTests(unittest.TestCase):
    def test_rules_and_safe_windows_names(self):
        filters = sync.suffixes(' *.MP4；.mov  MKV, .tar.gz')
        self.assertEqual(filters, ('.mp4','.mov','.mkv','.tar.gz'))
        self.assertTrue(sync.matches('VID.MP4', filters))
        self.assertFalse(sync.matches('VID.MP4.png', filters))
        self.assertFalse(sync.matches('ANY.mp4', sync.suffixes('')))
        with self.assertRaises(ValueError):
            sync.suffixes('../MP4')
        self.assertEqual(sync.windows_name('CON.txt'), '＿CON.txt')
        self.assertEqual(sync.windows_name('normal.MP4'), 'normal.MP4')
        self.assertNotIn('/', sync.windows_name('a/../b.webp'))
        self.assertEqual(sync.parse_folder('https://drive.google.com/drive/u/1/folders/'+ROOT), ROOT)

    def test_incoming_nested_folder_and_unknown_removal_are_not_global_queries(self):
        api = FakeDrive()
        api.update(FOLDER, item(FOLDER, ROOT,'子目录',sync.FOLDER))
        api.update(VIDEO, item(VIDEO,FOLDER,'vid.mp4','video/mp4',b'abc'))
        remote = sync.DriveRemote(api)
        folder_event = sync.file_info(api.entries[FOLDER])
        result = sync.apply_changes({}, {FOLDER:folder_event, IMAGE:None}, ROOT, remote, '', lambda: None)
        self.assertEqual(set(result), {FOLDER, VIDEO})
        self.assertEqual(api.list_count, 1)
        self.assertEqual(sync.apply_changes(result, {FOLDER:None}, ROOT, remote, '', lambda: None), {})
        with self.assertRaisesRegex(ValueError, '本地内容保留'):
            sync.apply_changes(result, {ROOT:None}, ROOT, remote, '', lambda: None)

    def test_range_read_requires_exact_bytes_and_does_not_follow_redirects(self):
        api = FakeDrive()
        api.update(VIDEO, item(VIDEO, ROOT, 'file.mp4', 'video/mp4', b'abcdef'))
        read_only = sync.DriveRemote(api)
        row = read_only.get(VIDEO)

        def response(status, headers, data):
            value = Mock(status_code=status, headers=headers, raw=BytesIO(data))
            @contextmanager
            def context():
                yield value
            return context()

        with patch('google.auth.transport.requests.AuthorizedSession') as session:
            get = session.return_value.__enter__.return_value.get
            get.side_effect = [
                response(206, {'Content-Range':'bytes 0-2/6','ETag':'"r1"'}, b'abc'),
                response(206, {'Content-Range':'bytes 3-5/6','ETag':'"r2"'}, b'def')]
            with read_only.ranges(row, lambda:None) as read:
                self.assertEqual(read(0,3), b'abc')
                with self.assertRaisesRegex(OSError, '版本变化'):
                    read(3,3)
            self.assertEqual(get.call_args.kwargs['headers']['If-Match'], '"r1"')
            self.assertFalse(get.call_args.kwargs['allow_redirects'])

        with patch('google.auth.transport.requests.AuthorizedSession') as session:
            session.return_value.__enter__.return_value.get.return_value = response(
                200, {'Content-Length':'6'}, b'abcdef')
            with read_only.ranges(row, lambda:None) as read:
                with self.assertRaisesRegex(OSError, '未获确认'):
                    read(0,3)


@unittest.skipUnless(os.name == 'nt', 'native Windows tests')
class SyncPipelineTests(unittest.TestCase):
    def test_pipeline_projects_native_files_and_prefetches_only_user_suffix(self):
        api = FakeDrive()
        payloads = {VIDEO:b'whole video data'*2000, IMAGE:b'online image data'*2000}
        api.update(FOLDER, item(FOLDER, ROOT,'下面',sync.FOLDER))
        api.update(VIDEO, item(VIDEO,FOLDER,'片段.MP4','video/mp4',payloads[VIDEO]))
        api.update(IMAGE, item(IMAGE,FOLDER,'图片.png','image/png',payloads[IMAGE]))
        api.update(SHEET, item(SHEET,FOLDER,'一个在线表格','application/vnd.google-apps.spreadsheet'))
        log = []
        @contextmanager
        def range_reader(self, row, check):
            data = payloads[row['id']]
            def receive(offset,length):
                check()
                log.append(row['id'])
                return data[offset:offset+length]
            yield receive
        native = NativeCloud()
        with TemporaryDirectory(prefix='drive-pipeline-') as test, ThreadPoolExecutor(max_workers=1) as pool:
            base = Path(test)
            store = ApplicationStorage(base/'private')
            dest = base/'only-test-files'
            dest.mkdir()
            cfg = {'id':'a'*32, 'google':{'authorization_id':sync.OWNER+'.'+sync.PURPOSE,'account_id':'fake'},
                   'folder':ROOT,'root':str(dest),'root_stamp':sync.root_stamp(dest,empty=True),
                   'suffixes':'.mp4','command':'first','enabled':True}
            control = worker.directory(store)
            control.file('settings.json').write_json(cfg)
            def wait_until(predicate, future, timeout=8):
                end = time.monotonic()+timeout
                while time.monotonic() < end:
                    if future.done():
                        future.result()
                    try:
                        if predicate():
                            return True
                    except (OSError, ValueError):
                        pass
                    time.sleep(.06)
                return False
            with patch.object(sync.DriveRemote, 'ranges', range_reader):
                future = pool.submit(worker.synchronize, store, cfg, native, request=lambda *_a,**_k:api, interval=.2)
                try:
                    video = dest/'下面'/'片段.MP4'
                    image = dest/'下面'/'图片.png'
                    self.assertTrue(wait_until(lambda: native.file_info(video)[3] == 1, future),
                                    worker.read(control,'status.json'))
                    self.assertEqual(sync.root_stamp(dest), cfg['root_stamp'])
                    self.assertEqual(native.file_info(image)[1], 0)
                    self.assertEqual(set(log), {VIDEO})
                    self.assertIn('https://drive.google.com/open?id='+SHEET, (dest/'下面'/'一个在线表格.url').read_text())
                    script = 'import sys; sys.stdout.buffer.write(open(sys.argv[1],"rb").read())'
                    result = subprocess.run([sys.executable,'-c',script,str(image)], capture_output=True, timeout=15)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout, payloads[IMAGE])
                    self.assertIn(IMAGE, log)
                    listed = api.list_count
                    api.update(VIDEO, None)
                    self.assertTrue(wait_until(lambda: VIDEO not in worker.read(control,'index.json',{}).get('rows',{}), future))
                    self.assertTrue(video.exists())
                    self.assertEqual(api.list_count, listed)
                finally:
                    control.file('settings.json').write_json(dict(cfg,enabled=False))
                    with self.assertRaises(worker.StopSync):
                        future.result(timeout=20)
                    checked(native.dll.CfUnregisterSyncRoot(str(dest)), '清理临时测试目录')

    def test_launcher_process_exits_without_stopping_detached_background(self):
        # Start a genuine cloud provider from a launcher that immediately
        # exits. Another application opens a placeholder after that exit.
        base = str(Path(__file__).resolve().parents[1])
        code = """
import pathlib,sys,time
from contextlib import contextmanager
sys.path.insert(0,sys.argv[2])
from model.DriveCloudFiles import NativeCloud, Connection, checked
path=pathlib.Path(sys.argv[1]); root=path.parent/'temporary-provider'
root.mkdir()
body=b'provider continues without launcher' * 200
@contextmanager
def data(key,size):
    assert key == b'blob' and size == len(body)
    yield lambda offset,length: body[offset:offset+length]
native=NativeCloud(); native.register(root,b'detach-smoke')
try:
    native.create(root/'video.mp4',b'blob',len(body),133800000000000000)
    connection=Connection(native,root,data)
    try:
        path.with_suffix('.seen').write_text('ready')
        end=time.monotonic()+12
        while not path.exists() and time.monotonic()<end: time.sleep(.05)
    finally:
        connection.close()
finally:
    checked(native.dll.CfUnregisterSyncRoot(str(root)),'cleanup')
    path.with_suffix('.done').write_text('continued')
"""
        launcher = ("import pathlib,sys; sys.path.insert(0,sys.argv[1]); "
                    "from model import DriveSyncWorker as w; "
                    "w.worker_command=lambda _: [sys.executable,'-c',sys.argv[2],sys.argv[3],sys.argv[1]]; "
                    "w.launch(pathlib.Path(sys.argv[3]).parent)")
        with TemporaryDirectory(prefix='drive-detach-') as directory:
            signal = Path(directory)/'stop'
            result = subprocess.run([sys.executable,'-c',launcher,base,code,str(signal)], capture_output=True, timeout=10)
            self.assertEqual(result.returncode,0,result.stderr)
            try:
                for _ in range(100):
                    if signal.with_suffix('.seen').exists(): break
                    time.sleep(.04)
                self.assertEqual(signal.with_suffix('.seen').read_text(),'ready')
                target = signal.parent/'temporary-provider'/'video.mp4'
                self.assertEqual(target.read_bytes(), b'provider continues without launcher'*200)
            finally:
                signal.write_text('parent already exited')
                for _ in range(100):
                    if signal.with_suffix('.done').exists(): break
                    time.sleep(.04)
                self.assertEqual(signal.with_suffix('.done').read_text(),'continued')
