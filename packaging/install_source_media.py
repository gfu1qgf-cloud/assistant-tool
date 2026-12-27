"""Install the pinned LGPL FFmpeg variant of PyAV into a Windows source venv."""

from base64 import urlsafe_b64encode
from compression import zstd
import hashlib
import io
import os
from pathlib import Path, PurePosixPath
from runpy import run_path
import platform
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from zipfile import ZIP_DEFLATED, ZipFile


AV_ARCHIVE = "av-17.1.0-py314h8c1f940_0.conda"
AV_URL = "https://conda.anaconda.org/conda-forge/win-64/" + AV_ARCHIVE
AV_SHA = "f4483851c25c1302a267db00393d9efb1c1b63d5ca4d6a1e625bfd74891e7ffd"
FF_ROOT = "ffmpeg-n8.1.3-1018-g945159fc5b-win64-lgpl-shared-8.1"
# Month-end archives are retained longer than daily builds. Never point this
# to the moving latest release or install an unverified fallback.
FF_URL = "https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/download/autobuild-2026-11-30-12-45/" + FF_ROOT + ".zip"
FF_SHA = "ee25bbe9f737686b2184ff119cada3f3db3371e73d9a5839c63feaee84537d4e"
FF_DLLS = ("avcodec-62", "avdevice-62", "avfilter-11", "avformat-62", "avutil-60", "swresample-6", "swscale-9")
DIST = "av-17.1.0.dist-info"
WHEEL = "av-17.1.0-cp314-cp314-win_amd64.whl"
FF_DIR = "av/_assistant_ffmpeg"
MAX_DOWNLOAD = 110 * 1024 * 1024
media_mismatches = run_path(str(Path(__file__).with_name("media_provenance.py")))["directory_mismatches"]
OMIT_METADATA = {"RECORD", "direct_url.json", "INSTALLER", "REQUESTED"}

DLL_LOADER = b"""# Added by AssistantTool: use only this PyAV's version-matched FFmpeg DLLs.
import os as _assistant_os
from pathlib import Path as _AssistantPath
_assistant_dll_handle = _assistant_os.add_dll_directory(
    str(_AssistantPath(__file__).with_name("_assistant_ffmpeg")))

"""

PROBE = r"""
import ctypes
import sys
from pathlib import Path
if sys.argv[1]:
    sys.path.insert(0, sys.argv[1])
import av

folder = Path(av.__file__).with_name('_assistant_ffmpeg')
kernel = ctypes.WinDLL('kernel32', use_last_error=True)
kernel.GetModuleHandleW.argtypes = (ctypes.c_wchar_p,)
kernel.GetModuleHandleW.restype = ctypes.c_void_p
kernel.GetModuleFileNameW.argtypes = (ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint32)
kernel.GetModuleFileNameW.restype = ctypes.c_uint32
target = folder / 'avcodec-62.dll'
handle = kernel.GetModuleHandleW(target.name)
loaded = ctypes.create_unicode_buffer(32768)
assert handle and kernel.GetModuleFileNameW(handle, loaded, len(loaded))
assert Path(loaded.value).resolve() == target.resolve(), loaded.value
codec = ctypes.WinDLL(str(target), handle=handle)
def text(symbol):
    query = getattr(codec, symbol)
    query.restype = ctypes.c_char_p
    return query().decode('utf-8')
license_text = text('avcodec_license')
flags = set(text('avcodec_configuration').split())
assert license_text.startswith('LGPL'), license_text
assert not flags.intersection(('--enable-gpl', '--enable-nonfree', '--enable-libx264', '--enable-libx265'))
assert av.__version__ == '17.1.0', av.__version__
if __import__('os').environ.get('ASSISTANTTOOL_VERIFIED_MEDIA') == '1':
    assert av.ffmpeg_version_info == '8.1.4-dot-lgpl-private-20261227', av.ffmpeg_version_info
else:
    assert '945159fc5b' in av.ffmpeg_version_info, av.ffmpeg_version_info
assert av.library_versions['libavcodec'][0] == 62
assert {'aac', 'mp3', 'pcm_s16le'}.issubset(av.codecs_available)
print(f'PyAV {av.__version__} / FFmpeg {av.ffmpeg_version_info} / {license_text}')
"""


def checked_download(cache, url, sha):
    path = cache / url.rsplit("/", 1)[-1]

    def verify(candidate):
        if not candidate.is_file() or candidate.stat().st_size > MAX_DOWNLOAD:
            return False
        with candidate.open("rb") as source:
            return hashlib.file_digest(source, "sha256").hexdigest() == sha

    if verify(path):
        return path
    with tempfile.TemporaryDirectory(prefix="verified-media-", dir=cache) as staging:
        target = Path(staging) / path.name
        request = urllib.request.Request(url, headers={"User-Agent": "AssistantTool-source-media/1.0"})
        with urllib.request.urlopen(request, timeout=30) as response, target.open("wb") as output:
            remaining = MAX_DOWNLOAD
            while chunk := response.read(1024 * 1024):
                remaining -= len(chunk)
                if remaining < 0:
                    raise ValueError("媒体依赖超过允许的下载大小。")
                output.write(chunk)
        if not verify(target):
            raise ValueError("媒体依赖 SHA256 不匹配，安装已停止：" + path.name)
        os.replace(target, path)
    return path


def av_files(path):
    files = {}
    with ZipFile(path) as archive:
        members = [item for item in archive.namelist() if item.startswith("pkg-") and item.endswith(".tar.zst")]
        if len(members) != 1:
            raise ValueError("PyAV 归档布局不匹配。")
        unpacked = zstd.decompress(archive.read(members[0]))
    with tarfile.open(fileobj=io.BytesIO(unpacked), mode="r:") as archive:
        for item in archive:
            if not item.isfile() or not item.name.startswith("Lib/site-packages/"):
                continue
            relative = item.name.removeprefix("Lib/site-packages/")
            parts = PurePosixPath(relative).parts
            if not parts or parts[0] not in {"av", DIST} or "__pycache__" in parts:
                continue
            if parts[-1] in OMIT_METADATA or parts[-1].endswith(".pyc"):
                continue
            if len(parts) < 2 or ".." in parts or any(c in relative for c in ("\\", ":")) or relative in files:
                raise ValueError("PyAV 归档含有异常路径或重复记录。")
            files[relative] = archive.extractfile(item).read()
    return files


def build_wheel(av_path, ff_path, output):
    files = av_files(av_path)
    init = files["av/__init__.py"]
    if not init.startswith(b"# MUST import the core") or b"from __future__" in init:
        raise ValueError("PyAV 初始化代码与已复核的版本不符。")
    if b"Tag: cp314-cp314-win_amd64" not in files[DIST + "/WHEEL"]:
        raise ValueError("PyAV Python ABI 与本地源码不匹配。")
    files["av/__init__.py"] = DLL_LOADER + init
    with ZipFile(ff_path) as archive:
        for name in FF_DLLS:
            files[f"{FF_DIR}/{name}.dll"] = archive.read(f"{FF_ROOT}/bin/{name}.dll")
        files[f"{DIST}/licenses/FFmpeg-LICENSE.txt"] = archive.read(f"{FF_ROOT}/LICENSE.txt")
    files[f"{DIST}/licenses/AssistantTool-source-media.txt"] = (
        f"Source-only PyAV assembly; no command-line executables from the FFmpeg DLL archive.\n"
        f"PyAV: {AV_URL}\nSHA256: {AV_SHA}\nRecipe: https://github.com/conda-forge/av-feedstock\n"
        f"FFmpeg: {FF_URL}\nSHA256: {FF_SHA}\nSource revision: "
        "https://github.com/FFmpeg/FFmpeg/commit/945159fc5b\n"
    ).encode()
    record = []
    with ZipFile(output, "w", compression=ZIP_DEFLATED, compresslevel=3) as wheel:
        for name, data in sorted(files.items()):
            wheel.writestr(name, data)
            digest = urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
            record.append(f"{name},sha256={digest},{len(data)}\n")
        wheel.writestr(f"{DIST}/RECORD", "".join(record) + f"{DIST}/RECORD,,\n")


def main():
    if sys.platform != "win32" or platform.machine().upper() != "AMD64" or sys.version_info[:2] != (3, 14):
        raise SystemExit("此安装器仅用于 Windows x64 / Python 3.14。")
    if sys.prefix == sys.base_prefix:
        raise SystemExit("必须使用独立虚拟环境；不会改系统 Python。")
    with tempfile.TemporaryDirectory(prefix="source-pyav-probe-") as temp:
        def verify(location=""):
            site=Path(location) if location else Path(sys.prefix)/"Lib"/"site-packages"
            mismatches=media_mismatches(site)
            if mismatches:
                print("PyAV 固定媒体文件校验失败：" + "、".join(mismatches), file=sys.stderr)
                return False
            return subprocess.run([sys.executable, "-I", "-c", PROBE, location], check=False,
                                  cwd=temp, timeout=45).returncode == 0

        # Do not reinstall or redownload once the verified implementation is installed.
        initial = Path(sys.prefix) / "Lib" / "site-packages" / FF_DIR
        if initial.is_dir() and verify():
            return
        cache = Path(__file__).resolve().parents[1] / "runtime" / "av-source-eval"
        cache.mkdir(parents=True, exist_ok=True)
        av = checked_download(cache, AV_URL, AV_SHA)
        wheel = Path(temp) / WHEEL
        if os.environ.get("ASSISTANTTOOL_VERIFIED_MEDIA") == "1":
            from prepare_verified_media import build_candidate_wheel
            ffmpeg = os.environ.get("ASSISTANTTOOL_PYAV_CANDIDATE_ZIP")
            if not ffmpeg:
                raise SystemExit("Provide the exact verified PyAV LGPL candidate ZIP; no fallback.")
            build_candidate_wheel(av, ffmpeg, wheel)
        else:
            ffmpeg = checked_download(cache, FF_URL, FF_SHA)
            build_wheel(av, ffmpeg, wheel)
        staged = Path(temp) / "staged"
        with ZipFile(wheel) as archive:
            archive.extractall(staged)
        if not verify(str(staged)):
            raise SystemExit("隔离导入验证失败：未替换虚拟环境里的 PyAV。")
        subprocess.run([sys.executable, "-I", "-m", "pip", "install", "--no-deps",
                        "--no-index", "--force-reinstall", str(wheel)], check=True, timeout=120)
        if not verify():
            raise SystemExit("安装后的 PyAV 未通过本地验证。")


if __name__ == "__main__":
    main()
