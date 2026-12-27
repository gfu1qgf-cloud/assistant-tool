"""Exact byte identity for the reviewed, external-FFmpeg Windows distribution."""

import hashlib
import json
from pathlib import Path


MANIFEST = Path(__file__).with_name("reviewed-release.json")
QA_NOTICES = "ThirdPartyQt/Qt-6.12.1-WebEngine-6.140.0-Notices-QA.zip"
FINAL_NOTICES = "ThirdPartyQt/Qt-6.12.1-WebEngine-6.140.0-Notices.zip"
PACKAGE_DOCUMENTS = frozenset({
    "README.md", "CHANGELOG.md", "NOTICE.md", "PACKAGING_QA.json",
    "ThirdPartyQt/README.md", QA_NOTICES, FINAL_NOTICES,
})


def file_sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def payload_sha256(archive):
    """Hash names, sizes and uncompressed bytes, independently of ZIP metadata."""
    files = [info for info in archive.infolist() if not info.is_dir()]
    names = {info.filename.casefold() for info in files}
    if len(names) != len(files):
        raise ValueError("ZIP contains duplicate file names.")
    manifest = hashlib.sha256(b"AssistantTool reviewed payload v1\n")
    for info in sorted(files, key=lambda item: item.filename):
        if info.filename in PACKAGE_DOCUMENTS:
            continue
        with archive.open(info) as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        row = [info.filename, info.file_size, digest]
        manifest.update(json.dumps(row, ensure_ascii=True, separators=(",", ":")).encode("ascii") + b"\n")
    return manifest.hexdigest()


def require_reviewed_distribution(archive):
    """Grant the exception only to the exact frozen payload and attribution ZIP."""
    evidence = json.loads(MANIFEST.read_text(encoding="utf-8"))
    names = {info.filename for info in archive.infolist() if not info.is_dir()}
    if names & {"PACKAGING_QA.json", QA_NOTICES}:
        raise ValueError("Private QA metadata or notices are still in the ZIP.")
    if {"ThirdPartyQt/README.md", FINAL_NOTICES, "EXTERNAL-FFMPEG.txt"} - names:
        raise ValueError("Final Qt license documents or external-FFmpeg marker are missing.")
    metadata = json.loads(archive.read("BUILD_INFO.json"))
    if (metadata.get("version"), metadata.get("source_commit")) != (
        evidence["version"], evidence["build_commit"],
    ):
        raise ValueError("ZIP version or build source commit does not match the reviewed build.")
    notice = archive.getinfo(FINAL_NOTICES)
    pin = evidence["notices"]
    if notice.file_size != pin["bytes"]:
        raise ValueError("Final third-party notices size does not match the reviewed bundle.")
    with archive.open(notice) as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != pin["sha256"]:
            raise ValueError("Final third-party notices SHA-256 does not match the reviewed bundle.")
    readme = archive.read("ThirdPartyQt/README.md").decode("utf-8-sig")
    for name, asset in evidence["source_assets"].items():
        if asset["url"] not in readme or asset["sha256"] not in readme:
            raise ValueError("Corresponding source link or digest is missing: " + name)
    if payload_sha256(archive) != evidence["payload_sha256"]:
        raise ValueError("ZIP runtime files differ from the reviewed candidate.")
