"""Verify the source venv against the same Windows release candidate; offline."""
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
import hashlib
import platform
import re
from runpy import run_path
from packaging.version import Version, InvalidVersion
import sys

ROOT = Path(__file__).resolve().parents[1]
LEX_MANIFEST = (106, 14008004, "6474e87eccbae13810b772266e7eac30a2092bac963b4bb1ef8daf79cbbf7412")
PIN_FILES = ("packaging/constraints-win-py314.txt", "requirements.txt",
             "packaging/requirements-build.txt", "packaging/requirements-cpu.txt")

def canonical(name):
    return re.sub(r"[-_.]+", "-", name).lower()

def collect_pins(root=ROOT):
    pins = {}
    for name in PIN_FILES:
        for raw in (Path(root)/name).read_text(encoding="utf8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or line.startswith("-c "):
                continue
            match = re.fullmatch(r"([a-zA-Z0-9._-]+)==([^;# ]+)", line)
            if not match:
                raise ValueError("依赖锁定文件存在无法验证的条目：" + name)
            key, requested = canonical(match[1]), match[2]
            existing = pins.get(key)
            if existing and Version(existing) != Version(requested):
                if name != "packaging/requirements-cpu.txt" or requested != existing + "+cpu":
                    raise ValueError("依赖版本冲突：" + key)
            pins[key] = requested
    pins["pip"] = "26.2.1"
    return pins

def tree_manifest(root):
    root=Path(root)
    if not root.is_dir() or root.is_symlink():
        raise ValueError("LEX 离线资源缺失。")
    h=hashlib.sha256();count=0;total=0
    for path in sorted(root.rglob("*"),key=lambda p:p.relative_to(root).as_posix()):
        if path.is_symlink(): raise ValueError("LEX 离线目录不允许符号链接。")
        if not path.is_file(): continue
        size=path.stat().st_size
        with path.open("rb") as stream: digest=hashlib.file_digest(stream,"sha256").hexdigest()
        h.update(f"{path.relative_to(root).as_posix()}\t{size}\t{digest}\n".encode("utf8"))
        count+=1;total+=size
    return count,total,h.hexdigest()

def check(root=ROOT, site=None):
    root=Path(root); errors=[]
    if sys.platform!="win32" or platform.machine().upper()!="AMD64" or sys.version_info[:3]!=(3,14,10):
        errors.append("需要与正式候选一致的 Windows x64 / Python 3.14.10。")
    if sys.prefix==sys.base_prefix: errors.append("当前不是独立虚拟环境。")
    pins=collect_pins(root)
    for name,expected in pins.items():
        try: actual=version(name)
        except PackageNotFoundError: actual="缺失"
        try: matched=Version(actual)==Version(expected)
        except InvalidVersion: matched=False
        if not matched: errors.append(f"{name}: {actual} != {expected}")
    if site is None: site=Path(sys.prefix)/"Lib/site-packages"
    media=run_path(str(root/"packaging/media_provenance.py"))
    for label,base,manifest in (
        ("PyAV",site,media["FFMPEG_FILES"]),
        ("OpenCV",site,media["OPENCV_FILES"]),
        ("FFmpeg CLI",root,media["CLI_FILES"])):
        bad=media["directory_mismatches"](base,manifest)
        if bad: errors.append(label+" 字节不一致："+"、".join(bad))
    try:
        if tree_manifest(root/"PYUI/lex_assets/vendor") != LEX_MANIFEST:
            errors.append("LEX 离线编辑器内容与固定0.52.2归档不一致。")
    except (OSError, ValueError) as exc:
        errors.append(str(exc))
    return len(pins),errors

def main():
    count,errors=check()
    if errors:
        print("源码环境与当前正式版候选不一致：\n- "+"\n- ".join(errors),file=sys.stderr)
        return 1
    print(f"源码环境验收通过：{count} 项精确依赖、PyAV/OpenCV/FFmpeg CLI 与 LEX 内容均一致。")
    return 0

if __name__=="__main__":
    raise SystemExit(main())
