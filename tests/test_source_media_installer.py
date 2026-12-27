"""Source media installer contracts; these tests need no network or media binaries."""

from compression import zstd
import hashlib
import io
from pathlib import Path
from runpy import run_path
import tarfile
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile


TOOL = run_path(str(Path(__file__).resolve().parents[1] / "packaging/install_source_media.py"))


class SourceMediaInstallerTests(unittest.TestCase):
    def write_conda(self, target, extras=None, *, abi="cp314-cp314-win_amd64"):
        binary = io.BytesIO()
        with tarfile.open(fileobj=binary, mode="w") as archive:
            files = {"av/__init__.py": b"# MUST import the core\nfrom av._core import time_base\n",
                     "av-17.1.0.dist-info/WHEEL": f"Tag: {abi}\n".encode(),
                     "av-17.1.0.dist-info/direct_url.json": b"private build location",
                     **(extras or {})}
            for name, data in files.items():
                item = tarfile.TarInfo("Lib/site-packages/" + name)
                item.size = len(data)
                archive.addfile(item, io.BytesIO(data))
        with ZipFile(target, "w") as archive:
            archive.writestr("pkg-av.tar.zst", zstd.compress(binary.getvalue()))

    def test_wheel_carries_only_selected_ffmpeg_dlls_and_a_license(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            av = root / "av.conda"
            self.write_conda(av)
            ff = root / "ffmpeg.zip"
            prefix = TOOL["FF_ROOT"]
            with ZipFile(ff, "w") as archive:
                for dll in TOOL["FF_DLLS"]:
                    archive.writestr(f"{prefix}/bin/{dll}.dll", "fixture")
                archive.writestr(f"{prefix}/bin/ffmpeg.exe", "not selected")
                archive.writestr(f"{prefix}/bin/libx264.dll", "not selected")
                archive.writestr(f"{prefix}/LICENSE.txt", "upstream notice")
            wheel = root / "output.whl"
            TOOL["build_wheel"](av, ff, wheel)
            with ZipFile(wheel) as archive:
                names = set(archive.namelist())
                self.assertEqual({name for name in names if name.endswith(".dll")},
                                 {f"av/_assistant_ffmpeg/{dll}.dll" for dll in TOOL["FF_DLLS"]})
                self.assertFalse(any(name.endswith((".exe", "direct_url.json")) for name in names))
                self.assertIn("av-17.1.0.dist-info/licenses/FFmpeg-LICENSE.txt", names)
                self.assertIn(b"add_dll_directory", archive.read("av/__init__.py"))
                self.assertEqual(len(archive.read("av-17.1.0.dist-info/RECORD").splitlines()), len(names))

    def test_bad_abi_or_parent_traversal_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/"av.conda"
            self.write_conda(path, abi="cp314-cp314t-win_amd64")
            with self.assertRaisesRegex(ValueError, "ABI"):
                TOOL["build_wheel"](path, None, None)
            self.write_conda(path, {"av/../../escape.txt": b"unexpected"})
            with self.assertRaisesRegex(ValueError, "异常路径"):
                TOOL["av_files"](path)

    def test_pinned_media_rejects_same_length_replacement_and_missing_license(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            expected = {"av/data.dll": (4,hashlib.sha256(b"good").hexdigest()),
                        "av/license.txt": (2,hashlib.sha256(b"ok").hexdigest())}
            media = run_path(str(Path(__file__).resolve().parents[1] / "packaging/media_provenance.py"))
            (root/"av").mkdir()
            (root/"av/data.dll").write_bytes(b"good")
            (root/"av/license.txt").write_bytes(b"ok")
            self.assertEqual(media["directory_mismatches"](root,expected),[])
            (root/"av/data.dll").write_bytes(b"evil")
            (root/"av/license.txt").unlink()
            self.assertEqual(media["directory_mismatches"](root,expected),list(expected))

    def test_bad_download_does_not_replace_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory)
            path = cache / "p.zip"
            path.write_bytes(b"old bad download")
            expected = hashlib.sha256(b"expected").hexdigest()
            with patch("urllib.request.urlopen", return_value=io.BytesIO(b"bad replacement")):
                with self.assertRaisesRegex(ValueError, "SHA256"):
                    TOOL["checked_download"](cache, "https://example.invalid/p.zip", expected)
            self.assertEqual(path.read_bytes(), b"old bad download")
