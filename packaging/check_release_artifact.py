"""Fail a release when its ZIP contains local state or private configuration."""

from __future__ import annotations

import sys
import re
import stat
from pathlib import Path
from runpy import run_path
from zipfile import BadZipFile, ZipFile


verify_archive_media = run_path(str(Path(__file__).with_name("media_provenance.py")))["archive_mismatches"]
require_reviewed_distribution = run_path(str(Path(__file__).with_name("release_evidence.py")))["require_reviewed_distribution"]

REQUIRED_FILES = {
    "assistanttool.exe",
    "readme.md",
    "changelog.md",
    "build_info.json",
    "notice.md",
    "app_icon.png",
    "app_icon.ico",
    "_internal/任务登记表格.ods",
    "config.example.json",
    "_internal/pyside6/qt6core.dll",
    "_internal/pyside6/qt6multimedia.dll",
    "_internal/pyside6/plugins/multimedia/ffmpegmediaplugin.dll",
    "_internal/shiboken6/shiboken.pyd",
    "_internal/runtime/ffmpeg/ffmpeg.exe",
    "_internal/runtime/ffmpeg/ffprobe.exe",
    "_internal/runtime/ffmpeg/ffplay.exe",
    "_internal/runtime/ffmpeg/license",
    "_internal/runtime/ffmpeg/readme.txt",
    "_internal/runtime/ffmpeg/build_info.txt",
    "_internal/cv2/opencv_videoio_ffmpeg4140_64.dll",
    "_internal/av/_assistant_ffmpeg/avcodec-62.dll",
    "_internal/av/_assistant_ffmpeg/avdevice-62.dll",
    "_internal/av/_assistant_ffmpeg/avfilter-11.dll",
    "_internal/av/_assistant_ffmpeg/avformat-62.dll",
    "_internal/av/_assistant_ffmpeg/avutil-60.dll",
    "_internal/av/_assistant_ffmpeg/swresample-6.dll",
    "_internal/av/_assistant_ffmpeg/swscale-9.dll",
    "_internal/av-17.1.0.dist-info/licenses/ffmpeg-license.txt",
    "_internal/av-17.1.0.dist-info/licenses/assistanttool-source-media.txt",
    "_internal/pyui/lex_assets/index.html",
    "_internal/pyui/lex_assets/schema.js",
    "_internal/pyui/lex_assets/studio.css",
    "_internal/pyui/lex_assets/studio.js",
    "_internal/pyui/lex_assets/vendor/license",
    "_internal/pyui/lex_assets/vendor/thirdpartynotices.txt",
    "_internal/pyui/lex_assets/vendor/version",
    "_internal/pyui/lex_assets/vendor/vs/loader.js",
    "_internal/pyui/lex_assets/vendor/vs/editor/editor.main.js",
}
RETIRED_COMPONENT_DIRECTORIES = {"flow_bridge", "flow_adapter", "flow_assistant", "flowcue"}
PRIVATE_FILES = {
    "googleaccounts.json",
    "config2.json",
    "storage_bootstrap.json",
    "storage_profiles.json",
    ".storage_profiles.lock",
    "dailyquantitycategories.json",
    "googledrivecredentials.json",
    "googledrivetoken.json",
    "googlesheetscredentials.json",
    "googlesheetstoken.json",
    "tasktableschema.json",
    "tasksubmissionlog.jsonl",
    "taskresultpendingfiles.json",
    "googlesheetmonitorstate.json",
    "reviewsubmissionhistory.json",
    "videouploadhistory.json",
    "dailyquantitystats.json",
    "dailylinkarchive.json",
    "inventorystate.json",
    "materialdrivesyncstate.json",
    "dailytasks.json",
    "taskreferencedownloadstate.json",
}
PRIVATE_DIRECTORIES = {
    "本地分发",
    "plugindata",
    "aimodelclient",
    "nodeworkflows",
    "smartvideosearch",
    "smartimageassignment",
    "assistanttooldata",
    "codexaccountprofiles",
    ".venv",
    ".venv-py314",
    ".git",
    ".github",
    "logs",
    "materiallibrary",
    "materialorganizer",
    "smartimagesearch",
    "smartmusicsearch",
    "videopromptassistant",
    "batchtextvideo",
    "cookingassistant",
    "videouploadhistoryarchives",
    "人脸数据库",
}

# These obligations remain blockers unless an actual ZIP proves exact reviewed
# source/notice and runtime identity. Static preflight has no such evidence.
CLI_DISTRIBUTION_HOLD = "独立 FFmpeg CLI 的完整对应源码（含外部编码库及构建材料）未齐。"
PUBLIC_RELEASE_HOLDS = (
    "尚未确认 Qt/PySide6/Qt Multimedia 对应源码、许可文本和 DLL 替换验证。",
    CLI_DISTRIBUTION_HOLD,
    "尚未核实 OpenCV 内置 FFmpeg 二进制的对应源码与再分发材料。",
    "尚未审完 PyAV 所用 LGPL FFmpeg 对应源码、构建材料与最终产物。",
)
GPL_QT_DLL_PREFIXES = (
    "qt6canvaspainter", "qt6charts", "qt6datavisualization", "qt6graphs",
    "qt6grpc", "qt6httpserver", "qt6lottie", "qt6networkauth", "qt6qmlcompiler",
    "qt6quick3d", "qt6quicktimeline", "qt6virtualkeyboard", "qtvirtualkeyboard", "qt6waylandcompositor",
)


def public_release_blockers(normalized_entries, *, reviewed_distribution=False):
    blockers = [hold for hold in PUBLIC_RELEASE_HOLDS
                if (hold == CLI_DISTRIBUTION_HOLD and "external-ffmpeg.txt" not in normalized_entries)
                or (hold != CLI_DISTRIBUTION_HOLD and not reviewed_distribution)]
    if "local-test-only.txt" in normalized_entries:
        blockers.append("发行包含隔离测试入口。")
    if any(re.search(r"(?:^|/)av\.libs/(?:lib)?x26[45][^/]*\.dll$", entry) for entry in normalized_entries):
        blockers.append("PyAV wheel 捆绑 x264/x265：闭源发行须换成经验证的 LGPL-only 构建，不能只看 wheel 的 BSD 声明。")
    modules = sorted({entry.rsplit("/", 1)[-1] for entry in normalized_entries
                      if entry.endswith(".dll") and entry.rsplit("/", 1)[-1].startswith(GPL_QT_DLL_PREFIXES)})
    if modules:
        blockers.append("发现待排除或单独授权的 Qt DLL：" + "、".join(modules))
    return blockers


def missing_required_files(seen):
    # PyInstaller 6.22 with newer PySide6 puts the Qt runtime DLLs at the
    # internal root; plugins remain under PySide6. Older packages put both
    # libraries under PySide6. Accept the complete pair, not mixed locations.
    missing = REQUIRED_FILES - seen
    if "external-ffmpeg.txt" in seen:
        missing -= {name for name in REQUIRED_FILES if name.startswith("_internal/runtime/ffmpeg/")}
    relocated = {"_internal/pyside6/qt6core.dll", "_internal/pyside6/qt6multimedia.dll"}
    if {"_internal/qt6core.dll", "_internal/qt6multimedia.dll"} <= seen:
        missing -= relocated
    return missing


def validate_release_archive(path: str | Path, *, public=False, verify_media=False) -> int:
    """Return the entry count or raise ValueError without showing file data."""
    archive_path = Path(path)
    if not archive_path.is_file():
        raise ValueError(f"发布包不存在：{archive_path}")
    mismatches = []
    evidence_error = None
    reviewed_distribution = False
    try:
        with ZipFile(archive_path) as archive:
            entries = archive.infolist()
            seen = set()
            file_entries = set()
            directories = set()
            violations = []
            for info in entries:
                name = info.filename.replace("\\", "/")
                parts = [part.casefold() for part in name.split("/") if part]
                if (
                    name.startswith("/")
                    or any(part in (".", "..") for part in parts)
                    or any(":" in part or part.endswith((" ", ".")) for part in parts)
                    or stat.S_ISLNK(info.external_attr >> 16)
                ):
                    violations.append(name)
                    continue
                normalized = "/".join(parts)
                parent_paths = {"/".join(parts[:i]) for i in range(1, len(parts))}
                is_dir = name.endswith("/")
                if (parent_paths & file_entries or normalized in file_entries
                        or (not is_dir and normalized in directories)):
                    violations.append(name)
                    continue
                directories.update(parent_paths)
                if is_dir:
                    directories.add(normalized)
                else:
                    file_entries.add(normalized)
                    seen.add(normalized)
                # Project developer docs are source-only. Do not reject legal
                # README/license files supplied by third-party dependencies.
                if any(parts[index:index + 2] == ['docs', 'developer']
                       for index in range(len(parts) - 1)):
                    violations.append(name)
                    continue
                if (
                    any(part in PRIVATE_DIRECTORIES or part in RETIRED_COMPONENT_DIRECTORIES for part in parts)
                    or any(part in {'pyqt5', 'pyqt6'} or part.startswith(('pyqt5-', 'pyqt6-')) for part in parts)
                    or (parts and parts[-1] in PRIVATE_FILES)
                    or (len(parts) == 1 and parts[0] == "config.json")
                    or (parts and (parts[-1] == ".env" or
                        (parts[-1].startswith('.env.') and parts[-1] != '.env.example')))
                    # Program-owned config is private; a dependency's own
                    # nested config/schema resources are not user settings.
                    or (parts and parts[0] in {'config', 'externaldata', 'legacydata'})
                    or (len(parts) > 1 and parts[0] == '_internal'
                        and parts[1] in {'config', 'externaldata', 'legacydata'})
                    or any(part.startswith('.assistanttooldata-migration-') for part in parts)
                    or any(part.startswith('组内分享配置') for part in parts)
                    or (parts and parts[-1].startswith('config') and '.json.bak' in parts[-1])
                    or (parts and parts[-1].startswith('.~lock.'))
                    or (parts and parts[-1].startswith(('deliverytodos.sqlite3', 'dailyquantitystats.sqlite3')))
                    or (len(parts) == 1 and parts[0].startswith('config')
                        and parts[0][6:-5].isdigit() and parts[0].endswith('.json'))
                ):
                    violations.append(name)
            external_cli = "external-ffmpeg.txt" in file_entries
            if external_cli:
                violations.extend(name for name in file_entries if
                    name.startswith(("_internal/runtime/ffmpeg/", "runtime/ffmpeg/")) or
                    name.rsplit("/", 1)[-1] in {"ffmpeg.exe", "ffprobe.exe", "ffplay.exe"})
            if (public or verify_media) and not violations and not missing_required_files(seen):
                mismatches = (verify_archive_media(archive, external_cli=True) if external_cli
                              else verify_archive_media(archive))
                if public and external_cli and not mismatches:
                    try:
                        require_reviewed_distribution(archive)
                    except (KeyError, OSError, ValueError, TypeError, AttributeError) as error:
                        evidence_error = str(error)
                    else:
                        reviewed_distribution = True
    except BadZipFile as error:
        raise ValueError("发布包不是有效的 ZIP 文件或媒体条目损坏") from error

    missing = sorted(missing_required_files(seen))
    if missing or violations:
        details = []
        if missing:
            details.append("缺少必要文件：" + "、".join(missing))
        if violations:
            details.append("发现私有数据、仅供源码的开发文档或不安全路径：" + "、".join(violations[:10]))
        raise ValueError("；".join(details))
    blockers = public_release_blockers(seen, reviewed_distribution=reviewed_distribution) if public else []
    if evidence_error:
        blockers.append("发行证据未匹配：" + evidence_error)
    if mismatches:
        pyav = [name for name in mismatches if name.startswith("av")]
        opencv = [name for name in mismatches if name.startswith("cv2/")]
        if pyav:
            blockers.append("PyAV 固定媒体文件字节校验失败：" + "、".join(pyav))
        if opencv:
            blockers.append("OpenCV 固定视频后端字节校验失败：" + "、".join(opencv))
        cli = [name for name in mismatches if name.startswith("runtime/ffmpeg/")]
        if cli:
            blockers.append("独立 FFmpeg 固定文件字节校验失败：" + "、".join(cli))
        other = [name for name in mismatches if name not in set(pyav + opencv + cli)]
        if other:
            blockers.append("Qt/media isolation or other pinned bytes verification failed: " + ", ".join(other))
    if blockers:
        if public:
            raise ValueError("此包仅供本机测试，禁止发布：\n- " + "\n- ".join(blockers))
        raise ValueError("；".join(blockers))
    return len(entries)


def check_public_preflight(*, external_cli=False):
    """Reject unresolved distribution obligations before installing/building."""
    entries = {"external-ffmpeg.txt"} if external_cli else set()
    holds = public_release_blockers(entries)
    if holds:
        raise ValueError("Unresolved public distribution holds:\n- " + "\n- ".join(holds))


def main() -> int:
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", nargs="?")
    parser.add_argument("--external-cli", action="store_true", help="plan an external CLI build (preflight only)")
    parser.add_argument("--preflight", action="store_true", help="check static public release holds before building")
    parser.add_argument("--public", action="store_true", help="另外检查闭源对外发行的授权阻断项")
    parser.add_argument("--verify-media", action="store_true", help="检查已固定 PyAV 媒体字节，不等同于发行许可放行")
    args = parser.parse_args()
    if args.preflight:
        if args.archive or args.public or args.verify_media:
            parser.error("--preflight takes no archive or other options")
        try:
            check_public_preflight(external_cli=args.external_cli)
        except ValueError as error:
            print(str(error), file=sys.stderr)
            return 1
        print("Static public release preflight passed; artifact verification is still required.")
        return 0
    if args.external_cli:
        parser.error("--external-cli is for preflight only; the archive must prove its own mode")
    if not args.archive:
        parser.error("archive is required")
    try:
        count = validate_release_archive(args.archive, public=args.public, verify_media=args.verify_media)
    except (OSError, ValueError) as error:
        print(f"发布包检查失败：{error}", file=sys.stderr)
        return 1
    print(f"发布包检查通过：{count} 个条目，未发现已知本地状态文件。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
