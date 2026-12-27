"""Pinned bytes from the verified 2026-11-30 LGPL shared FFmpeg archive.

This does not establish redistribution clearance; it proves the final media
bytes match the reviewed archive instead of merely having familiar names.
"""
import hashlib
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

def archive_mismatches(archive, expected=None):
    expected = FFMPEG_FILES if expected is None else expected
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
    return mismatches
