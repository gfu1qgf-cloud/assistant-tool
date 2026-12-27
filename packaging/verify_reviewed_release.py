"""Verify an existing release ZIP against a reviewed build; never build or publish."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
from zipfile import BadZipFile, ZipFile

from check_release_artifact import validate_release_archive
from release_notes import extract_release_notes


ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "packaging/reviewed-release.json"
QA_NOTICES = "ThirdPartyQt/Qt-6.12.1-WebEngine-6.140.0-Notices-QA.zip"
FINAL_NOTICES = "ThirdPartyQt/Qt-6.12.1-WebEngine-6.140.0-Notices.zip"
# Only the explicitly named distribution documents can change after runtime QA.
PACKAGE_DOCUMENTS = frozenset({
    "README.md", "CHANGELOG.md", "NOTICE.md", "PACKAGING_QA.json",
    "ThirdPartyQt/README.md",
    QA_NOTICES, FINAL_NOTICES,
})
RELEASE_ONLY_PATHS = frozenset({
    ".github/workflows/release.yml", ".github/workflows/codeql.yml",
    "CHANGELOG.md", "NOTICE.md", "README.md",
    "packaging/reviewed-release.json", "packaging/verify_reviewed_release.py",
    "packaging/check_release_artifact.py",
    "tests/test_app_icon.py", "tests/test_qt_release_notices.py",
    "tests/test_release_notes.py", "tests/test_security_hardening.py",
    "tests/test_source_environment.py", "tests/test_verify_reviewed_release.py",
})


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def git(root, *args):
    result = subprocess.run(["git", *args], cwd=root, capture_output=True, check=False)
    if result.returncode:
        raise ValueError(f"Git source verification failed: {args[0]}")
    return result.stdout


def check_source(root, source, ref):
    # Compare the committed trees and reject an uncommitted gate or checkout.
    if git(root, "status", "--porcelain", "--untracked-files=no"):
        raise ValueError("Tracked files differ from the checked-out release commit.")
    actual = git(root, "rev-parse", "HEAD").decode("ascii").strip()
    if actual != ref:
        raise ValueError("The checked-out source is not the intended release commit.")
    git(root, "merge-base", "--is-ancestor", source, actual)
    paths = git(root, "diff", "--name-only", "--no-renames", "-z", source, actual)
    changed = set(paths.decode("utf-8").split("\0")) - {""}
    unexpected = sorted(path for path in changed if path not in RELEASE_ONLY_PATHS and not (
        path.startswith("docs/security/") and path.endswith(".md")
        or path.startswith("packaging/qt_licenses/") and path.endswith((".md", ".txt"))
    ))
    if unexpected:
        raise ValueError("The tested application/build tree changed: " + ", ".join(unexpected[:8]))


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


def check_archive(path, expected_sha, evidence, *, qa=False):
    if not re.fullmatch(r"[a-f0-9]{64}", expected_sha) or sha256(path) != expected_sha:
        raise ValueError("ZIP SHA-256 does not match the exact approved archive.")
    with ZipFile(path) as archive:
        metadata = json.loads(archive.read("BUILD_INFO.json"))
        if (metadata.get("version"), metadata.get("source_commit")) != (
            evidence["version"], evidence["build_commit"],
        ):
            raise ValueError("ZIP version or build source commit does not match the reviewed build.")
        names = set(archive.namelist())
        if "EXTERNAL-FFMPEG.txt" not in names:
            raise ValueError("ZIP is not the reviewed external-FFmpeg distribution.")
        # The technical QA route cannot authorize public distribution.
        if not qa:
            if names & {"PACKAGING_QA.json", QA_NOTICES}:
                raise ValueError("Private QA metadata or notices are still in the ZIP.")
            if {"ThirdPartyQt/README.md", FINAL_NOTICES} - names:
                raise ValueError("Final Qt license documents are missing from the ZIP.")
            version = evidence["version"]
            notes = archive.read("CHANGELOG.md").decode("utf-8-sig")
            checked_out = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8-sig")
            if extract_release_notes(notes, version) != extract_release_notes(checked_out, version):
                raise ValueError("ZIP release notes differ from the checked-out version notes.")
        entries = validate_release_archive(path, public=not qa, verify_media=True)
        if payload_sha256(archive) != evidence["payload_sha256"]:
            raise ValueError("ZIP runtime files differ from the reviewed candidate.")
    return entries


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--release-commit", required=True)
    parser.add_argument("--qa", action="store_true", help="Private QA only; never authorizes publication")
    args = parser.parse_args(argv)
    try:
        evidence = json.loads(MANIFEST.read_text(encoding="utf-8"))
        check_source(ROOT, evidence["build_commit"], args.release_commit)
        entries = check_archive(args.archive, args.sha256.lower(), evidence, qa=args.qa)
    except (OSError, ValueError, KeyError, BadZipFile) as error:
        print(f"Release rejected: {error}", file=sys.stderr)
        return 1
    mode = "Private QA verified, not approved for distribution" if args.qa else "Public package checks passed"
    print(f"{mode}: {entries} ZIP entries; {evidence['version']} from {evidence['build_commit']}; "
          f"source target {args.release_commit}; SHA-256 {args.sha256.lower()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
