import hashlib
import os
from pathlib import Path
from runpy import run_path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

ROOT=Path(__file__).resolve().parents[1]
API=run_path(str(ROOT/"packaging/prepare_verified_media.py"))

class VerifiedCandidateTests(unittest.TestCase):
    def fixture(self, entries):
        td=tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root=Path(td.name)
        archive=root/"input.zip"
        with ZipFile(archive,"w") as z:
            for name,data in entries:
                z.writestr(name,data)
        manifest={"cli":{"archive_sha256":hashlib.sha256(archive.read_bytes()).hexdigest(),
                         "files":{"runtime/ffmpeg/"+name:{"size":len(data),"sha256":hashlib.sha256(data).hexdigest()}
                                  for name,data in entries}}}
        return root,archive,manifest

    def test_candidate_staging_preserves_existing_runtime(self):
        root,archive,manifest=self.fixture([("ffmpeg.exe",b"verified"),("licenses/LICENSE",b"notice")])
        out=root/"runtime"/"ffmpeg"
        out.mkdir(parents=True)
        (out/"ffmpeg.exe").write_bytes(b"old")
        with patch.dict(API["stage_cli"].__globals__,PINNED=manifest):
            API["stage_cli"](archive,out)
            self.assertEqual((out/"ffmpeg.exe").read_bytes(),b"verified")
            self.assertEqual((out/"licenses/LICENSE").read_bytes(),b"notice")
            self.assertEqual((out.with_name("ffmpeg-before-verified-candidate")/"ffmpeg.exe").read_bytes(),b"old")
            API["stage_cli"](archive,out)

    def test_tampered_archive_refused_before_replacing(self):
        root,archive,manifest=self.fixture([("ffmpeg.exe",b"verified")])
        out=root/"runtime"/"ffmpeg"
        out.mkdir(parents=True)
        (out/"ffmpeg.exe").write_bytes(b"old")
        archive.write_bytes(archive.read_bytes()+b"tamper")
        with patch.dict(API["stage_cli"].__globals__,PINNED=manifest):
            with self.assertRaises(ValueError):API["stage_cli"](archive,out)
        self.assertEqual((out/"ffmpeg.exe").read_bytes(),b"old")

    def test_casefold_duplicate_and_traversal_rejected(self):
        for entries in ([("FFMPEG.exe",b"a"),("ffmpeg.exe",b"b")],
                        [("../evil",b"bad")]):
            with self.subTest(entries=entries):
                root,archive,manifest=self.fixture(entries)
                with patch.dict(API["open_verified"].__globals__,PINNED=manifest):
                    with self.assertRaises(ValueError):API["open_verified"]("cli",archive)

    def test_public_gate_still_blocks_candidate(self):
        with patch.dict(os.environ,ASSISTANTTOOL_VERIFIED_MEDIA="1"):
            media=run_path(str(ROOT/"packaging/media_provenance.py"))
            self.assertGreater(len(media["CLI_FILES"]),100)
            check=run_path(str(ROOT/"packaging/check_release_artifact.py"))
            self.assertGreaterEqual(len(check["public_release_blockers"](set())),4)
