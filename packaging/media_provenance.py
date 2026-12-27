"""Pinned bytes from the verified 2026-11-30 LGPL shared FFmpeg archive.

This does not establish redistribution clearance; it proves the final media
bytes match the reviewed archive instead of merely having familiar names.
"""
import hashlib
import json
import os
from pathlib import Path

FFMPEG_FILES = {
    "av/_assistant_ffmpeg/avcodec-62.dll": (93880832, "20c9273f71fd94bb9b55b6f57493101c1bf211a02a4b987e77e4707d9eef0da0"),
    "av/_assistant_ffmpeg/avdevice-62.dll": (4950016, "8cf5d055fd305a9a201246463c7659a3619813b0faa2619d5e536a4cef1e3051"),
    "av/_assistant_ffmpeg/avfilter-11.dll": (32129536, "a9af0928a3b91d8d53f1ec230e3772bc2ba76a742da70af6d5ea2df974c99339"),
    "av/_assistant_ffmpeg/avformat-62.dll": (19947520, "b8cd8fb5ed6cd12825b1c4bd2b5f62f04120a8214ee6a969b861f0f40cd56c04"),
    "av/_assistant_ffmpeg/avutil-60.dll": (3026432, "0b1870622b21d574c1a3a47e4d3f8cd60a01f699c2eefb8ed6a1798e641e107d"),
    "av/_assistant_ffmpeg/swresample-6.dll": (749568, "a2678653b0111da64b1514a995265ce0f7b055c7b71aade6d293d1c8fd38fa16"),
    "av/_assistant_ffmpeg/swscale-9.dll": (12972032, "97587940fa9003e2b245b8b5fea040c57c0dd1561cfa05b0cd0e93b29a4aad28"),
    "av-17.1.0.dist-info/licenses/FFmpeg-LICENSE.txt": (7651, "da7eabb7bafdf7d3ae5e9f223aa5bdc1eece45ac569dc21b3b037520b4464768"),
}
# Matches both the OpenCV 3rd-party source archive and the actual frozen DLL.
OPENCV_FILES = {
    "cv2/opencv_videoio_ffmpeg4140_64.dll": (30518784, "131d7657a173f659de69e1e331916e4a9c0d8cf7bde7201a6988af6056b94853"),
}
# Exact member digests of the currently pinned Gyan 9.0.2 archive.
# Change these together with fetch_ffmpeg.py when an alternate is approved.
CLI_FILES = {
    "runtime/ffmpeg/ffmpeg.exe": (105423872, "3256173f3f8bffd7df12227c68adf68025edb1832273a9530688a7bb1ed8edec"),
    "runtime/ffmpeg/ffprobe.exe": (105221120, "f0d36ecbbdd3bcfac3efa078c96c7271c2e68b3810595552ac3b7f17e9a65c52"),
    "runtime/ffmpeg/ffplay.exe": (106903552, "befbbd00a25965365f7fb3eed6ad5aa5f805eb70fabc567883a006de3b26c06f"),
    "runtime/ffmpeg/LICENSE": (35147, "8ceb4b9ee5adedde47b31e975c1d90c73ad27b6b165a1dcd80c7c545eb65b903"),
    "runtime/ffmpeg/README.txt": (41577, "0342de6bb39dd421cbec2c00d89ad274b640d75ad3f2cab09ffd647ce2d8f949"),
}
# The new verified media is explicit until the release review is complete.
# Do not silently fall back or accept arbitrary user-supplied manifests.
if os.environ.get("ASSISTANTTOOL_VERIFIED_MEDIA") == "1":
    _manifest = json.loads(Path(__file__).with_name("candidate-media-manifest.json").read_text("utf-8"))
    if _manifest.get("schema") != 1:
        raise ValueError("Unknown pinned media candidate schema")
    def _pins(group):
        return {name: (item["size"], item["sha256"])
                for name, item in _manifest[group]["files"].items()}
    FFMPEG_FILES, CLI_FILES, OPENCV_FILES = (_pins(group) for group in ("pyav", "cli", "opencv"))
QT_MEDIA_FILES = _pins("qt_media") if os.environ.get("ASSISTANTTOOL_VERIFIED_MEDIA") == "1" else {}
PYTHON_RUNTIME_FILES = _pins("python_runtime") if QT_MEDIA_FILES else {}
RELEASE_MEDIA_FILES = {**FFMPEG_FILES, **OPENCV_FILES, **CLI_FILES, **QT_MEDIA_FILES, **PYTHON_RUNTIME_FILES}

def directory_mismatches(root, expected=None):
    expected = FFMPEG_FILES if expected is None else expected
    root=Path(root)
    mismatches=[]
    for name,(size,digest) in expected.items():
        path=root/name
        try:
            if not path.is_file() or path.stat().st_size != size:
                mismatches.append(name)
                continue
            with path.open("rb") as reader:
                if hashlib.file_digest(reader,"sha256").hexdigest()!=digest:
                    mismatches.append(name)
        except OSError:
            mismatches.append(name)
    return mismatches

def archive_mismatches(archive, expected=None, *, external_cli=False):
    verify_isolation = expected is None and bool(QT_MEDIA_FILES)
    expected = (RELEASE_MEDIA_FILES if not external_cli else {k: v for k, v in RELEASE_MEDIA_FILES.items() if k not in CLI_FILES}) if expected is None else expected
    index={info.filename.replace(chr(92),"/").casefold(): info for info in archive.infolist() if not info.is_dir()}
    duplicate_names=set()
    seen=set()
    for info in archive.infolist():
        normalized=info.filename.replace(chr(92),"/").casefold()
        if normalized in seen: duplicate_names.add(normalized)
        seen.add(normalized)
    mismatches=[]
    for name,(size,digest) in expected.items():
        key=("_internal/"+name).casefold()
        info=index.get(key)
        if info is None or key in duplicate_names or info.file_size != size:
            mismatches.append(name);continue
        with archive.open(info) as reader:
            if hashlib.file_digest(reader,"sha256").hexdigest()!=digest:
                mismatches.append(name)
    if verify_isolation:
        # GPL CLI DLL bytes may not leak into any in-process dependency location.
        cli_dlls={digest for name,(size,digest) in CLI_FILES.items() if name.lower().endswith(".dll")}
        cli_sizes={size for name,(size,digest) in CLI_FILES.items() if name.lower().endswith(".dll")}
        for key,info in index.items():
            if key.startswith("_internal/runtime/ffmpeg/") or not key.endswith(".dll") or info.file_size not in cli_sizes:
                continue
            with archive.open(info) as reader:
                if hashlib.file_digest(reader,"sha256").hexdigest() in cli_dlls:
                    mismatches.append("GPL CLI dependency outside runtime/ffmpeg: " + key)
    return mismatches
