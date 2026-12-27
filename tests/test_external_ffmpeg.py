import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from model import ExternalFFmpeg as cli

class ExternalFFmpegTests(unittest.TestCase):
    def fixture(self, layout="bin"):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        root=Path(tmp.name); directory=root/"runtime"/"ffmpeg"/layout
        directory.mkdir(parents=True)
        for name in cli.TOOLS:
            (directory/(name+(".exe" if os.name=="nt" else ""))).touch()
        return root,directory

    def test_user_folder_and_path_fallback(self):
        for layout in ("", "bin"):
            root,directory=self.fixture(layout)
            with patch.object(cli.shutil,"which",return_value="external-path"):
                self.assertEqual(Path(cli.find_cli("ffmpeg",root=root)).parent,directory.resolve())
                self.assertEqual(cli.find_cli("ffprobe",root=root/"absent"),"external-path")

    def test_missing_and_version(self):
        root,directory=self.fixture()
        with patch.object(cli.shutil,"which",return_value=None), patch.object(cli.subprocess,"run",return_value=SimpleNamespace(stdout="ffmpeg version 9.1-vendor\n")):
            self.assertEqual(cli.check_cli(root=root),"")
            next(directory.glob("ffplay*")).unlink()
            self.assertIn("ffplay",cli.check_cli(root=root))

    def test_static_path_only_never_add_shared_dll_directory(self):
        root,directory=self.fixture()
        with patch.dict(os.environ,PATH="original"),patch.object(cli.shutil,"which",return_value=None):
            (directory/"avcodec.dll").touch();cli.configure_static_cli_path(root=root)
            self.assertEqual(os.environ["PATH"],"original")
            (directory/"avcodec.dll").unlink();cli.configure_static_cli_path(root=root)
            self.assertEqual(os.environ["PATH"].split(os.pathsep)[0],str(directory.resolve()))

if __name__=="__main__": unittest.main()
