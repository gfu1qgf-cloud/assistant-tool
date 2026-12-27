# v3.5.4 · Third-party media notices and corresponding source

The Windows x64 package includes Qt / PySide6 / Shiboken 6.12.1, Qt WebEngine
6.140.0 (PySide6-WebEngine 6.12.1.140), OpenCV contrib 4.14.0.94, and PyAV
17.1.0. Qt Multimedia uses dynamic LGPL FFmpeg 9.1. PyAV uses separate dynamic
LGPL FFmpeg 8.1.4. The OpenCV video backend includes FFmpeg 7.1 and is a
different build. Independent FFmpeg command-line tools are **not distributed**.

`Qt-6.12.1-WebEngine-6.140.0-Notices.zip` alongside this README in the
distribution contains the applicable notices, original license texts, exact
WebEngine/Chromium Windows SPDX records and build evidence. The historical
standalone license files in this source directory are not the notice set used
to assemble this release.

## Corresponding sources

These archives provide the source code, applicable modifications and build
materials for these components. They accompany the Windows binary in the
[v3.5.4 release](https://github.com/gfu1qgf-cloud/assistant-tool/releases/tag/v3.5.4).

| Download | SHA-256 |
| --- | --- |
| [qt-everywhere-src-6.12.1.tar.xz](https://github.com/gfu1qgf-cloud/assistant-tool/releases/download/v3.5.4/qt-everywhere-src-6.12.1.tar.xz) | `cedb7a6dd4aec5d1c9d03df46028a523c9a274869528a6f3041667f47d14966f` |
| [pyside-setup-everywhere-src-6.12.1.tar.xz](https://github.com/gfu1qgf-cloud/assistant-tool/releases/download/v3.5.4/pyside-setup-everywhere-src-6.12.1.tar.xz) | `0aa1cc6fccad1a3d326c01a793597d2c7cc9c81a9da2c2dd37e5d0bab04f2300` |
| [qtwebengine-everywhere-src-6.140.0.tar.xz](https://github.com/gfu1qgf-cloud/assistant-tool/releases/download/v3.5.4/qtwebengine-everywhere-src-6.140.0.tar.xz) | `82352854a1d01dfe6abeefaf023554e4722c1d7df48ba3ce0078f6c0a9c7e1a3` |
| [OpenCV-4.14.0.94-CORRESPONDING-SOURCE-REVIEW.zip](https://github.com/gfu1qgf-cloud/assistant-tool/releases/download/v3.5.4/OpenCV-4.14.0.94-CORRESPONDING-SOURCE-REVIEW.zip) | `ef02ea6b496987fd4982b377a8a946292c75db4f44360c85f6e09a4652123992` |
| [PyAV-17.1.0-QtMultimedia-FFmpeg-LGPL-SOURCE-QA.zip](https://github.com/gfu1qgf-cloud/assistant-tool/releases/download/v3.5.4/PyAV-17.1.0-QtMultimedia-FFmpeg-LGPL-SOURCE-QA.zip) | `f7560b52e1c2d7c97889eb1ee9dc71b2cd9ace00a3a0aa35cfe2abfa995360ab` |

## Replacing compatible libraries

The original application's terms do not restrict the library modification,
replacement or reverse engineering for debugging those modifications allowed
by applicable third-party licenses. No vendor signature is required by the
application to run a compatible replacement.

Close the program and keep a backup of the extracted package. Use an
ABI-compatible Windows x64 build with matching dependent libraries and
resources. Qt runtime DLLs are under `_internal`, and Qt platform and
multimedia plugins are under `_internal/PySide6/plugins`. WebEngine requires
matching helper programs and resources. Replace the targeted library at
the same relative path; keep tightly coupled Qt modules and the Qt Multimedia
FFmpeg DLLs in compatible sets. PyAV's FFmpeg DLLs are under
`_internal/av/_assistant_ffmpeg`; the OpenCV video backend is under
`_internal/cv2`. Do not mix these three builds or overwrite them with
binaries from the optional CLI installer. Restore your backup if the
replacement is incompatible.
