"""Replace only release documents in the reviewed ZIP; leave its runtime intact."""

import argparse
from copy import copy
import json
import os
from pathlib import Path
from shutil import copyfileobj
import tempfile
from zipfile import ZIP_DEFLATED, ZipFile

from release_evidence import FINAL_NOTICES, MANIFEST, QA_NOTICES, file_sha256


def stage(candidate, notices, output, root):
    evidence = json.loads(MANIFEST.read_text(encoding="utf-8"))
    if output.exists():
        raise FileExistsError(output)
    if file_sha256(candidate) != evidence["qa_zip_sha256"]:
        raise ValueError("Not the exact reviewed QA ZIP.")
    if (notices.stat().st_size, file_sha256(notices)) != (
        evidence["notices"]["bytes"], evidence["notices"]["sha256"],
    ):
        raise ValueError("Not the exact reviewed copyright ZIP.")
    documents = {name: root / name for name in ("README.md", "NOTICE.md", "CHANGELOG.md")}
    documents["ThirdPartyQt/README.md"] = root / "packaging/qt_licenses/README.md"
    documents[FINAL_NOTICES] = notices
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=output.parent, suffix=".partial", delete=False) as file:
        partial = Path(file.name)
    try:
        with ZipFile(candidate) as source, ZipFile(partial, "w", ZIP_DEFLATED, compresslevel=1) as target:
            for info in source.infolist():
                if info.filename in documents or info.filename in {QA_NOTICES, "PACKAGING_QA.json"}:
                    continue
                member = copy(info)
                if member.compress_type == ZIP_DEFLATED:
                    member.compress_level = 1
                if info.is_dir():
                    target.writestr(member, b"")
                    continue
                with source.open(info) as reader, target.open(member, "w") as writer:
                    copyfileobj(reader, writer, length=1024 * 1024)
            for name, path in documents.items():
                target.write(path, name)
        os.link(partial, output)  # Publish locally without overwriting an existing path.
    finally:
        partial.unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("notices", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    stage(args.candidate, args.notices, args.output, Path(__file__).resolve().parents[1])
    print(f"Staged {args.output.stat().st_size} bytes, SHA-256 {file_sha256(args.output)}")


if __name__ == "__main__":
    main()
