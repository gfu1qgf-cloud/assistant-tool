"""Windows distribution carries the exact Qt-related upstream license files."""

import hashlib
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
NOTICES = ROOT / 'packaging' / 'qt_licenses'


class QtReleaseNoticeTests(unittest.TestCase):
    def test_original_license_texts_are_unmodified(self):
        pins = {
            'Chromium-LICENSE.txt': '368cca1106be99d39ecd32a38d8305585d802a475effb66380b91ffc9bcf709b',
            'PySide-GPL-3.0.txt': '8ceb4b9ee5adedde47b31e975c1d90c73ad27b6b165a1dcd80c7c545eb65b903',
            'PySide-LGPL-3.0.txt': 'da7eabb7bafdf7d3ae5e9f223aa5bdc1eece45ac569dc21b3b037520b4464768',
            'Qt-GPL-3.0.txt': '8ceb4b9ee5adedde47b31e975c1d90c73ad27b6b165a1dcd80c7c545eb65b903',
            'Qt-LGPL-3.0.txt': 'da7eabb7bafdf7d3ae5e9f223aa5bdc1eece45ac569dc21b3b037520b4464768',
            'Qt-Multimedia-FFmpeg-LGPL-2.1.txt': '246041b6ecf9bc32d718a62c57877c78b5eb397b6467e74ed7ae2626ab189c30',
            'Qt-Multimedia-FFmpeg-LICENSE.md': 'cb48bf09a11f5fb576cddb0431c8f5ed0a60157a9ec942adffc13907cbe083f2',
            'Qt-Multimedia-zlib-LICENSE.txt': '845efc77857d485d91fb3e0b884aaa929368c717ae8186b66fe1ed2495753243',
        }
        self.assertEqual({x.name for x in NOTICES.iterdir()}, {'README.md', *pins})
        for name, expected in pins.items():
            with self.subTest(file=name):
                self.assertEqual(hashlib.sha256((NOTICES / name).read_bytes()).hexdigest(), expected)

    def test_workflow_verifies_final_notices_without_copying_old_ones(self):
        workflow = (ROOT / '.github/workflows/release.yml').read_text(encoding='utf-8')
        verifier = (ROOT / 'packaging/verify_reviewed_release.py').read_text(encoding='utf-8')
        self.assertIn('packaging/verify_reviewed_release.py', workflow)
        self.assertNotIn('packaging\\qt_licenses', workflow)
        self.assertNotIn('Compress-Archive', workflow)
        self.assertIn('Final Qt license documents are missing', verifier)
        self.assertIn('ThirdPartyQt/README.md', (ROOT / 'NOTICE.md').read_text(encoding='utf-8'))
        self.assertIn('qtwebengine-everywhere-src-6.140.0.tar.xz',
                      (NOTICES / 'README.md').read_text(encoding='utf-8'))
