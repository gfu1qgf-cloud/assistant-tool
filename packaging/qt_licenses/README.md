# Qt runtime notices (Windows x64, Qt for Python 6.11.2)

AssistantTool uses shared libraries from Qt 6.11.2 and the PySide6/Shiboken6
6.11.2 community wheels published by The Qt Company Ltd. and contributors.
The original AssistantTool source has a separate notice at the root of this
package. It does not change the terms for these third-party libraries or
prevent replacing or modifying them, or reverse engineering to debug those
modifications where the applicable license allows it.

The LGPL-covered Qt libraries and bindings are distributed under LGPL v3
for this package. Their license texts and the relevant GPL v3 terms are
included here. Qt WebEngine also contains Chromium and other third-party
software under their respective licenses; see the Qt WebEngine module's
third-party attributions and the corresponding source for those notices.
The base Chromium license copied here does not replace those notices.

## Corresponding upstream source

| Distributed component | Exact upstream archive | SHA-256 |
| --- | --- | --- |
| Qt 6.11.2, including the Qt WebEngine source tree | [qt-everywhere-src-6.11.2.tar.xz](https://download.qt.io/archive/qt/6.11/6.11.2/single/qt-everywhere-src-6.11.2.tar.xz) | `6dcfbca271d76a6502741a2c0dc6fc98ef7dd0b7b4cfd0abcebb285a86a26f33` |
| Qt for Python binding and Shiboken6 6.11.2 | [pyside-setup-everywhere-src-6.11.2.tar.xz](https://download.qt.io/official_releases/QtForPython/pyside6/PySide6-6.11.2-src/pyside-setup-everywhere-src-6.11.2.tar.xz) | `cba47efbaad1bedd529725cbc14e21f156c7a19366f07b3edfbb076ffd7afdf8` |
| Qt Multimedia FFmpeg 7.1.5 shared libraries | [ffmpeg-7.1.5.tar.xz](https://ffmpeg.org/releases/ffmpeg-7.1.5.tar.xz) | `de668509caf9e35e3cd162473441fdb29538c6d96ed080292b3cf9e6fc5d558f` |
| Qt Multimedia FFmpeg dependency zlib 1.3.1 | [zlib-1.3.1.tar.gz](https://github.com/madler/zlib/releases/download/v1.3.1/zlib-1.3.1.tar.gz) | `9a93b2b7dfdac77ceba5a558a580e74667dd6fede4585b91eefb60f03b72df23` |

Qt Media's FFmpeg DLLs report LGPL 2.1 or later, shared-library linkage
and MSVC tooling. They are not the standalone command-line FFmpeg included
elsewhere in the program or the OpenCV/PyAV FFmpeg builds.
Qt's exact [Windows FFmpeg build script](https://github.com/qt/qt5/blob/713a36536903d172f9e6737584d428753c119496/coin/provisioning/common/windows/install-ffmpeg.ps1)
and [zlib build script and build-time adjustments](https://github.com/qt/qt5/blob/713a36536903d172f9e6737584d428753c119496/coin/provisioning/common/windows/zlib.ps1)
are in the official [Qt 6.11.2 provisioning tree](https://github.com/qt/qt5/tree/713a36536903d172f9e6737584d428753c119496/coin/provisioning).
The FFmpeg script pins n7.1.5 and zlib's archive matches the digest in the
Qt script. The version in older Qt Multimedia attribution metadata does
not identify the specific Windows FFmpeg DLLs.
See [Qt Multimedia attributions](https://doc.qt.io/qt-6.11/qtmultimedia-attributions.html),
[Qt WebEngine attributions](https://doc.qt.io/qt-6.11/qtwebengine-attributions.html),
[Qt licensing](https://doc.qt.io/qt-6.11/licensing.html) and the corresponding
archive for the remaining module-specific license and copyright information.

## Replacing Qt DLLs

Quit AssistantTool and make a separate copy of the extracted program.
Use only an ABI-compatible Windows x64 MSVC build of the same Qt version
with the matching modules and resources. Replace the selected DLLs at the
same relative paths under `_internal/PySide6/`. Qt platform and media plugins
are under `_internal/PySide6/plugins/`. In particular, replace the five
matching Qt Multimedia FFmpeg DLLs as a set rather than mixing library
versions. Do not touch the PyAV/OpenCV/standalone FFmpeg files when replacing
Qt Multimedia's FFmpeg. Keep the original extracted folder as a backup.

Qt modules relying on Qt private APIs may require a compatible set built from
the same source and configuration. A different patch-version set is not a
guaranteed replacement for the existing Python extensions.
