"""Find independently installed FFmpeg tools without downloading or bundling them."""
import os
import re
import shutil
import subprocess
from pathlib import Path
from app_paths import APP_ROOT

DOWNLOAD_URL = "https://ffmpeg.org/download.html#build-windows"
TOOLS = ("ffmpeg", "ffprobe", "ffplay")


def find_cli(name, *, root=None):
    if name not in TOOLS:
        raise ValueError("Unknown FFmpeg executable")
    root = APP_ROOT if root is None else Path(root)
    filename = name + (".exe" if os.name == "nt" else "")
    # Application-adjacent user installation, not PyInstaller _internal.
    for directory in (root / "runtime" / "ffmpeg", root / "runtime" / "ffmpeg" / "bin"):
        candidate = directory / filename
        if candidate.is_file():
            return str(candidate.resolve())
    return shutil.which(name) or ""


def configure_static_cli_path(*, root=None):
    """Support libraries that call ffmpeg by name; never inject shared DLLs."""
    executable = find_cli("ffmpeg", root=root)
    if not executable:
        return
    directory = Path(executable).parent
    try:
        if any(p.suffix.lower() == ".dll" for p in directory.iterdir()):
            return
    except OSError:
        return
    path = os.environ.get("PATH", "")
    if os.path.normcase(str(directory)) != os.path.normcase(path.split(os.pathsep, 1)[0]):
        os.environ["PATH"] = str(directory) + os.pathsep + path


def check_cli(*, root=None):
    """Report missing tools and incompatible version, without installing anything."""
    paths = {name: find_cli(name, root=root) for name in TOOLS}
    missing = [name for name, path in paths.items() if not path]
    if missing:
        return "缺少 " + ", ".join(missing)
    try:
        result = subprocess.run([paths["ffmpeg"], "-version"], capture_output=True,
                                text=True, errors="replace", timeout=3, check=True)
        line = result.stdout.splitlines()[0]
    except (OSError, subprocess.SubprocessError, IndexError):
        return "FFmpeg 版本检测失败，请检查下载是否完整。"
    match = re.match(r"ffmpeg version (?:n)?(\d+)\.(\d+)", line, re.I)
    if not match or tuple(map(int, match.groups())) < (9, 0):
        return "建议使用 FFmpeg 9.1 Windows release essentials 静态版。当前：" + line[:150]
    return ""
