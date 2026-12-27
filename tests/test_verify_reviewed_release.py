import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile


PACKAGING = Path(__file__).resolve().parents[1] / "packaging"
spec = importlib.util.spec_from_file_location("reviewed_release_verifier", PACKAGING / "verify_reviewed_release.py")
verify = importlib.util.module_from_spec(spec)
with patch.object(sys, "path", [str(PACKAGING), *sys.path]):
    spec.loader.exec_module(verify)


class VerifyReviewedReleaseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "test.zip"
        self.source = "6" * 40
        self.build = {"version": "v3.5.4", "source_commit": self.source}
        self.files = {
            "AssistantTool.exe": b"tested build",
            "EXTERNAL-FFMPEG.txt": b"external CLI",
            "BUILD_INFO.json": json.dumps(self.build).encode(),
            "NOTICE.md": b"draft notices",
            "PACKAGING_QA.json": b"{}",
            verify.QA_NOTICES: b"QA attribution bundle",
        }
        self.write(self.files)
        with ZipFile(self.path) as archive:
            self.evidence = {"version": "v3.5.4", "build_commit": self.source,
                             "payload_sha256": verify.payload_sha256(archive)}

    def write(self, files):
        with ZipFile(self.path, "w") as archive:
            for name, value in files.items():
                archive.writestr(name, value)

    def check(self, **kwargs):
        return verify.check_archive(self.path, verify.file_sha256(self.path), self.evidence, **kwargs)

    def test_document_changes_are_allowed_but_changed_runtime_is_not(self):
        self.files["NOTICE.md"] = b"approved notices"
        self.write(self.files)
        with patch.object(verify, "validate_release_archive", return_value=6) as validator:
            self.assertEqual(self.check(qa=True), 6)
            validator.assert_called_once_with(self.path, public=False, verify_media=True)
            self.files["AssistantTool.exe"] = b"other build"
            self.write(self.files)
            with self.assertRaisesRegex(ValueError, "runtime files differ"):
                self.check(qa=True)

    def test_changed_archive_hash_or_source_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            verify.check_archive(self.path, "0" * 64, self.evidence, qa=True)
        self.files["BUILD_INFO.json"] = json.dumps({**self.build, "source_commit": "0" * 40}).encode()
        self.write(self.files)
        with self.assertRaisesRegex(ValueError, "source commit"):
            self.check(qa=True)

    def test_private_zip_cannot_satisfy_public_check(self):
        with self.assertRaisesRegex(ValueError, "Private QA"):
            self.check()

    def test_final_documents_do_not_skip_public_gate(self):
        self.files.pop("PACKAGING_QA.json")
        self.files.pop(verify.QA_NOTICES)
        self.files[verify.FINAL_NOTICES] = b"final attribution"
        self.files["ThirdPartyQt/README.md"] = b"source links"
        self.files["CHANGELOG.md"] = (verify.ROOT / "CHANGELOG.md").read_bytes()
        self.write(self.files)
        with patch.object(verify, "validate_release_archive", side_effect=ValueError("hold remains")) as validator:
            with self.assertRaisesRegex(ValueError, "hold remains"):
                self.check()
            validator.assert_called_once_with(self.path, public=True, verify_media=True)

    def test_disallows_runtime_source_drift_even_if_history_matches(self):
        head = "a" * 40
        responses = [b"", head.encode() + b"\n", b"", b"NOTICE.md\0app_plugins/builtin/example.py\0"]
        with patch.object(verify, "git", side_effect=responses):
            with self.assertRaisesRegex(ValueError, "app_plugins/builtin/example.py"):
                verify.check_source(Path("."), self.source, head)

    def test_release_only_changes_do_not_invalidate_runtime(self):
        head = "a" * 40
        responses = [b"", head.encode() + b"\n", b"", b".github/workflows/release.yml\0NOTICE.md\0"]
        with patch.object(verify, "git", side_effect=responses):
            verify.check_source(Path("."), self.source, head)
