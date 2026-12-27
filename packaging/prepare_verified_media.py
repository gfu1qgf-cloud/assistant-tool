"""Stage reviewed local media inputs without downloading or changing live settings.

Public approval is separate. The archives and manifest are fixed, not caller-
supplied digest overrides. The original Gyan runtime and venv remain untouched
unless this script is deliberately invoked in the selected candidate checkout.
"""
from base64 import urlsafe_b64encode
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
from runpy import run_path
import shutil
import tempfile
from zipfile import ZipFile, ZIP_DEFLATED

HERE = Path(__file__).resolve().parent
PINNED = json.loads((HERE / "candidate-media-manifest.json").read_text("utf-8"))
assert PINNED["schema"] == 1

def sha256(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()

def open_verified(kind, path):
    path = Path(path)
    item = PINNED[kind]
    if not path.is_file() or sha256(path) != item["archive_sha256"]:
        raise ValueError("Verified candidate ZIP does not match: " + kind)
    archive = ZipFile(path)
    try:
        names = [x.filename for x in archive.infolist() if not x.is_dir()]
        if len(names) != len(set(n.casefold() for n in names)):
            raise ValueError("Duplicate member in candidate ZIP")
        for n in names:
            q=PurePosixPath(n)
            if q.is_absolute() or ".." in q.parts or "\\" in n or ":" in n:
                raise ValueError("Unsafe member in candidate ZIP")
        if kind == "cli":
            expected = {n.removeprefix("runtime/ffmpeg/") for n in item["files"]}
            if set(names) != expected:
                raise ValueError("Unexpected or missing CLI candidate members")
        return archive
    except BaseException:
        archive.close()
        raise

def verified_member(archive, name, item):
    i = archive.getinfo(name)
    if i.file_size != item["size"]:
        raise ValueError("Candidate size mismatch: " + name)
    data = archive.read(i)
    if hashlib.sha256(data).hexdigest() != item["sha256"]:
        raise ValueError("Candidate member mismatch: " + name)
    return data

def stage_cli(archive_path, output_dir):
    output = Path(output_dir).resolve()
    # This helper only manages the named candidate checkout runtime directory.
    if output.name != "ffmpeg" or output.parent.name != "runtime":
        raise ValueError("Expected candidate runtime/ffmpeg directory")
    output.parent.mkdir(parents=True, exist_ok=True)
    files = PINNED["cli"]["files"]
    if output.is_dir() and all((output.parent.parent/n).is_file()
           and sha256(output.parent.parent/n)==v["sha256"] for n,v in files.items()):
        return
    backup = output.with_name("ffmpeg-before-verified-candidate")
    if backup.exists():
        raise ValueError("Backup already exists; preserve it before replacing candidate")
    with tempfile.TemporaryDirectory(prefix="verified-cli-",dir=output.parent) as temp:
        staged=Path(temp)/"ffmpeg";staged.mkdir()
        with open_verified("cli", archive_path) as archive:
            for rel, item in files.items():
                name=rel.removeprefix("runtime/ffmpeg/")
                target=staged / name;target.parent.mkdir(parents=True,exist_ok=True)
                target.write_bytes(verified_member(archive,name,item))
        if output.exists():
            os.replace(output,backup)
        try: os.replace(staged,output)
        except OSError:
            if backup.exists() and not output.exists():os.replace(backup,output)
            raise

def build_candidate_wheel(av_archive, ff_archive, output):
    # Reuse the existing strictly scoped, version-locked PyAV binding extractor.
    base=run_path(str(HERE/"install_source_media.py"))
    if sha256(av_archive)!=base["AV_SHA"]:
        raise ValueError("Conda PyAV archive hash mismatch")
    files=base["av_files"](av_archive);dist=base["DIST"]
    init=files["av/__init__.py"]
    if not init.startswith(b"# MUST import the core") or b"from __future__" in init:
        raise ValueError("Unexpected PyAV binding source")
    if b"Tag: cp314-cp314-win_amd64" not in files[dist+"/WHEEL"]:
        raise ValueError("Unexpected PyAV binding ABI")
    files["av/__init__.py"]=base["DLL_LOADER"]+init
    with open_verified("pyav",ff_archive) as archive:
        for path,item in PINNED["pyav"]["files"].items():
            files[path]=verified_member(archive,item["archive_member"],item)
    files[dist+"/licenses/AssistantTool-source-media.txt"]=(
        "Conda PyAV binding 17.1.0, SHA256 "+base["AV_SHA"]+"\n"
        "Source: https://pypi.org/packages/source/a/av/av-17.1.0.tar.gz; "
        "Conda feedstock 9fa9dab2c392eee688738ed9ecc47eb9fbfd87c5.\n"
        "FFmpeg 8.1.4 LGPLv3+ candidate built from official signed source; "
        "source tar SHA256 8155bdaf6640bfcec206d543a152832d1737a225eb64edf7d9e4f912f0f04bac; "
        "no external codecs linked.\nCandidate input SHA256 "+PINNED["pyav"]["archive_sha256"]+"\n"
    ).encode("utf-8")
    records=[]
    with ZipFile(output,"w",compression=ZIP_DEFLATED,compresslevel=3) as wheel:
        for name,data in sorted(files.items()):
            wheel.writestr(name,data)
            digest=urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
            records.append(f"{name},sha256={digest},{len(data)}\n")
        wheel.writestr(dist+"/RECORD","".join(records)+f"{dist}/RECORD,,\n")


def stage_qt_media(archive_path, output):
    """Materialize only the pinned Qt LGPL runtime and its notices."""
    output=Path(output).resolve()
    if output.name != "qt-ffmpeg" or output.parent.name != "runtime":
        raise ValueError("Expected isolated runtime/qt-ffmpeg")
    output.parent.mkdir(parents=True,exist_ok=True)
    files=PINNED["qt_media"]["files"]
    with open_verified("qt_media",archive_path) as archive:
        if output.exists():
            if set(x.relative_to(output).as_posix() for x in output.rglob("*") if x.is_file())==set(files) and all(sha256(output/n)==v["sha256"] for n,v in files.items()):
                return output
            raise ValueError("Existing Qt media staging does not match pinned files")
        with tempfile.TemporaryDirectory(prefix="qt-media-",dir=output.parent) as temp:
            stage=Path(temp)/"qt-ffmpeg";stage.mkdir()
            for name,item in files.items():
                target=stage/name;target.parent.mkdir(parents=True,exist_ok=True)
                target.write_bytes(verified_member(archive,item["archive_member"],item))
            os.replace(stage,output)
    return output


def isolate_cli_toc(entries, cli_directory, qt_media_directory, *, binary_entries=False):
    """Keep separate-process GPL CLI assets out of in-process root DLLs."""
    cli=Path(cli_directory).resolve(); qt=Path(qt_media_directory).resolve()
    pinned=PINNED["qt_media"]["files"]
    wanted={n.casefold():n for n in pinned if n.lower().endswith(".dll")}
    result=[]
    for dest,src,kind in entries:
        norm=str(dest).replace(chr(92),"/").casefold(); source=Path(src).resolve()
        # Only the explicit independent CLI subdirectory may contain CLI inputs.
        if source.is_relative_to(cli) and not norm.startswith("runtime/ffmpeg/"):
            continue
        # Prefer only pinned LGPL files for Qt Multimedia root dependencies.
        if norm in wanted:
            continue
        result.append((dest,src,kind))
    if binary_entries:
        result.extend((n,str(qt/n),"BINARY") for n in wanted.values())
    return result


def python_runtime_entries(base_prefix):
    """Use the pinned official CPython runtime, never same-named CLI DLLs."""
    base=Path(base_prefix).resolve()
    binaries=[]; datas=[]
    for name,item in PINNED["python_runtime"]["files"].items():
        path=base/item["source"]
        if not path.is_file() or path.stat().st_size!=item["size"] or sha256(path)!=item["sha256"]:
            raise ValueError("Pinned Python runtime missing or changed: " + name)
        is_binary=name.endswith(".dll")
        (binaries if is_binary else datas).append((name,str(path),"BINARY" if is_binary else "DATA"))
    return binaries,datas


def replace_python_runtime_toc(entries, wanted):
    names={x[0].casefold() for x in wanted}
    return [x for x in entries if str(x[0]).replace(chr(92),"/").casefold() not in names] + list(wanted)
