import hashlib
import os
from pathlib import Path
from runpy import run_path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

ROOT=Path(__file__).resolve().parents[1]
API=run_path(str(ROOT/'packaging/prepare_verified_media.py'))

class QtMediaIsolationTests(unittest.TestCase):
    def test_stage_exact_bytes_and_notice(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td); z=root/'input.zip'; data={'bin/avcodec-63.dll':b'lgpl','licenses/COPYING':b'notice'}
            with ZipFile(z,'w') as a:
                for k,v in data.items():a.writestr(k,v)
            files={('avcodec-63.dll' if k.startswith('bin') else 'licenses/qt-ffmpeg/COPYING'):{'size':len(v),'sha256':hashlib.sha256(v).hexdigest(),'archive_member':k} for k,v in data.items()}
            pins={'qt_media':{'archive_sha256':hashlib.sha256(z.read_bytes()).hexdigest(),'files':files}}
            out=root/'runtime/qt-ffmpeg'
            with patch.dict(API['stage_qt_media'].__globals__,PINNED=pins):
                self.assertEqual(API['stage_qt_media'](z,out),out)
                self.assertEqual((out/'avcodec-63.dll').read_bytes(),b'lgpl')
                self.assertEqual((out/'licenses/qt-ffmpeg/COPYING').read_bytes(),b'notice')
                API['stage_qt_media'](z,out)
                (out/'avcodec-63.dll').write_bytes(b'tamper')
                with self.assertRaises(ValueError):API['stage_qt_media'](z,out)
    def test_toc_retains_cli_only_in_private_subdirectory(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td); cli=root/'runtime/ffmpeg'; qt=root/'runtime/qt-ffmpeg'
            entries=[('runtime/ffmpeg/avcodec-63.dll',str(cli/'avcodec-63.dll'),'DATA'),('avcodec-63.dll',str(cli/'avcodec-63.dll'),'BINARY'),('libx264-165.dll',str(cli/'libx264-165.dll'),'BINARY'),('libz-1.dll',str(root/'unrelated/libz-1.dll'),'BINARY'),('avcodec-63.dll',str(qt/'avcodec-63.dll'),'BINARY')]
            out=API['isolate_cli_toc'](entries,cli,qt,binary_entries=True)
            self.assertIn(entries[0],out); self.assertIn(entries[3],out)
            self.assertNotIn(entries[1],out); self.assertNotIn(entries[2],out)
            self.assertEqual([row for row in out if row[0]=='avcodec-63.dll'],[entries[4]])
    def test_archive_rejects_cli_copy_outside_directory(self):
        with patch.dict(os.environ,ASSISTANTTOOL_VERIFIED_MEDIA='1'):
            api=run_path(str(ROOT/'packaging/media_provenance.py'))
        f=api['archive_mismatches']; data=b'gpl'; pin=(len(data),hashlib.sha256(data).hexdigest()); cli={'runtime/ffmpeg/libgpl.dll':pin}
        with tempfile.TemporaryDirectory() as td, patch.dict(f.__globals__,QT_MEDIA_FILES={'avcodec-63.dll':(1,'x')},CLI_FILES=cli,RELEASE_MEDIA_FILES=cli):
            p=Path(td)/'test.zip'
            with ZipFile(p,'w') as z:
                z.writestr('_internal/runtime/ffmpeg/libgpl.dll',data); z.writestr('_internal/new-name.dll',data)
            with ZipFile(p) as z:
                self.assertEqual(f(z),['GPL CLI dependency outside runtime/ffmpeg: _internal/new-name.dll'])

    def test_python_runtime_is_verified_and_replaces_cli_name_only(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td); (root/'DLLs').mkdir(); dll=root/'DLLs/libffi-8.dll'; dll.write_bytes(b'python-owned'); lic=root/'LICENSE.txt'; lic.write_bytes(b'notice')
            def item(path):
                data=path.read_bytes();return {'size':len(data),'sha256':hashlib.sha256(data).hexdigest(),'source':path.relative_to(root).as_posix()}
            pins={'python_runtime':{'files':{'libffi-8.dll':item(dll),'licenses/python-runtime/LICENSE.txt':item(lic)}}}
            with patch.dict(API['python_runtime_entries'].__globals__,PINNED=pins):
                binaries,datas=API['python_runtime_entries'](root)
                prior=[('libffi-8.dll','runtime/ffmpeg/libffi-8.dll','BINARY'),('runtime/ffmpeg/libffi-8.dll','runtime/ffmpeg/libffi-8.dll','DATA')]
                self.assertEqual(API['replace_python_runtime_toc'](prior,binaries),[prior[1],binaries[0]])
                self.assertEqual(datas[0][0],'licenses/python-runtime/LICENSE.txt')
                dll.write_bytes(b'tamper')
                with self.assertRaises(ValueError):API['python_runtime_entries'](root)
