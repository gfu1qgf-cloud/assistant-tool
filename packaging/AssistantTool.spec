# -*- mode: python ; coding: utf-8 -*-
import sys
import os
from pathlib import Path
from runpy import run_path

from PyInstaller.utils.hooks import collect_all, collect_submodules, copy_metadata

from comtypes.client import GetModule


sys.setrecursionlimit(max(sys.getrecursionlimit(), 5000))

project_root = Path(SPECPATH).parent
datas = []
binaries = []
hiddenimports = ["PySide6.QtMultimedia", "PySide6.QtMultimediaWidgets", "PySide6.QtWebSockets"]
local_media_probe = os.environ.get("ASSISTANTTOOL_LOCAL_MEDIA_SMOKE") == "1"
runtime_hooks = [str(project_root / "packaging/local_media_smoke.py")] if local_media_probe else []

# Offline first-frame face positioning uses the classifiers already in OpenCV.
from importlib.util import find_spec
face_data_spec = find_spec("cv2.data")
if face_data_spec is None or not face_data_spec.origin:
    raise SystemExit("Missing OpenCV face positioning data")
face_model_dir = Path(face_data_spec.origin).parent
hiddenimports.append("cv2.data")
for classifier_name in ("haarcascade_frontalface_default.xml", "haarcascade_profileface.xml"):
    classifier_file = face_model_dir / classifier_name
    if not classifier_file.is_file():
        raise SystemExit("Missing face positioning classifier: " + classifier_name)
    datas.append((str(classifier_file), "cv2/data"))

app_icon = project_root / "app_icon.ico"
if not app_icon.is_file():
    raise SystemExit("Missing application icon: app_icon.ico")
for icon_name in ("app_icon.ico", "app_icon.png"):
    datas.append((str(project_root / icon_name), "."))

task_table_template = project_root / "任务登记表格.ods"
if task_table_template.is_file():
    datas.append((str(task_table_template), "."))

def collect_reviewed_data(directory, names):
    """Package only reviewed paths, never local additions or redirected files."""
    for name in names:
        resource = directory / name
        if not resource.is_file() or resource.resolve() != resource.absolute():
            raise SystemExit("Missing or redirected release resource: " + name)
        destination = resource.parent.relative_to(project_root).as_posix()
        datas.append((str(resource), destination))


waste_data = project_root / "app_plugins" / "builtin" / "waste_reminder" / "data"
collect_reviewed_data(waste_data, (
    "category_details.json", "extraction_report_2026.json", "guidance_2026.json",
    "schedule_2026.json", "weekday_templates.json",
    "sources/comune_calendar_2026.jpg", "sources/comune_instructions_2026.jpg",
    "sources/notice_black_bags_2026.pdf", "sources/valle_lomellina_2026.pdf",
))

# LEX uses the version-pinned offline Monaco runtime. Its license and notices
# are runtime distribution materials, not developer docs.
lex_assets = project_root / "PYUI" / "lex_assets"
collect_reviewed_data(lex_assets, ("index.html", "schema.js", "studio.css", "studio.js",
    "vendor/LICENSE", "vendor/ThirdPartyNotices.txt", "vendor/VERSION",
    "vendor/vs/loader.js", "vendor/vs/editor/editor.main.js"))
if (lex_assets / "vendor/VERSION").read_text(encoding="ascii").strip() != "0.52.2":
    raise SystemExit("Unexpected Monaco editor version; run tools/fetch_lex_editor.py.")
lex_vs = lex_assets / "vendor" / "vs"
for resource in sorted(lex_vs.rglob("*")):
    if resource.resolve() != resource.absolute():
        raise SystemExit("Redirected LEX runtime resource: " + str(resource))
    if resource.is_file() and resource.relative_to(lex_vs).as_posix() not in {"loader.js", "editor/editor.main.js"}:
        datas.append((str(resource), resource.parent.relative_to(project_root).as_posix()))

# Prompt SKILL is runtime data, not developer documentation. Bundle only its
# reviewed text resources; never collect private jobs/reference snapshots.
image_skill_resources = {
    'lzx4-biblical-image-prompts': ('SKILL.md', 'agents/openai.yaml', 'references/jesus-appearance.md', 'references/biblical-continuity.md', 'references/scene-playbook.md', 'references/reference-fidelity.md', 'references/output-examples.md'),
    'style-preserving-image-prompts': ('SKILL.md', 'references/style-preservation.md', 'references/reference-fidelity.md', 'references/jesus-appearance.md', 'references/biblical-continuity.md'),
    'solemn-style-explore': ('SKILL.md',),
    'solemn-classical-oil': ('SKILL.md',),
    'solemn-fine-art-watercolor': ('SKILL.md',),
    'solemn-digital-fine-art': ('SKILL.md',),
    'solemn-stained-glass': ('SKILL.md',),
    'solemn-fresco-tempera': ('SKILL.md',),
    'solemn-mosaic-art': ('SKILL.md',),
    'solemn-marble-relief': ('SKILL.md',),
    'solemn-engraved-art': ('SKILL.md',),
}
for identifier, filenames in image_skill_resources.items():
    image_skill = project_root / 'app_plugins/builtin/image_remix/skills' / identifier
    for relative in filenames:
        resource = image_skill / relative
        if not resource.is_file() or resource.resolve() != resource.absolute():
            raise SystemExit('Missing or redirected image prompt SKILL resource: ' + identifier + '/' + relative)
        datas.append((str(resource), resource.parent.relative_to(project_root).as_posix()))

# A single reviewed, generated style reference atlas; no task images or output files.
image_style_preview = project_root / 'app_plugins/builtin/image_remix/assets/style-examples.jpg'
if not image_style_preview.is_file() or image_style_preview.resolve() != image_style_preview.absolute():
    raise SystemExit('Missing or redirected bundled style preview')
datas.append((str(image_style_preview), image_style_preview.parent.relative_to(project_root).as_posix()))

# Preserve all real Poppins weights (including italic) and their OFL notice.
font_data = project_root / "app_plugins" / "builtin" / "batch_text_video" / "fonts" / "poppins"
for style in ("Thin", "ThinItalic", "ExtraLight", "ExtraLightItalic", "Light", "LightItalic",
              "Regular", "Italic", "Medium", "MediumItalic", "SemiBold", "SemiBoldItalic",
              "Bold", "BoldItalic", "ExtraBold", "ExtraBoldItalic", "Black", "BlackItalic"):
    if not (font_data / ("Poppins-" + style + ".ttf")).is_file():
        raise SystemExit("Missing bundled Poppins font: " + style)
for notice in ("OFL.txt", "METADATA.pb", "SOURCE.txt"):
    if not (font_data / notice).is_file():
        raise SystemExit("Missing bundled font notice: " + notice)
for data_file in font_data.iterdir():
    if data_file.is_file() and data_file.suffix.lower() in {".ttf", ".txt", ".pb"}:
        datas.append((str(data_file), data_file.parent.relative_to(project_root).as_posix()))

# Open Sans variable axes include all 300–800 weights, upright and italic.
open_sans_data = project_root / "app_plugins" / "builtin" / "batch_text_video" / "fonts" / "opensans"
for resource in ("OpenSans[wdth,wght].ttf", "OpenSans-Italic[wdth,wght].ttf", "OFL.txt", "METADATA.pb", "SOURCE.txt"):
    data_file = open_sans_data / resource
    if not data_file.is_file():
        raise SystemExit("Missing bundled Open Sans resource: " + resource)
    datas.append((str(data_file), data_file.parent.relative_to(project_root).as_posix()))

# Title preset faces, with unchanged upstream font files and OFL notices.
for family, filename in (("playball", "Playball-Regular.ttf"), ("cinzel", "Cinzel[wght].ttf"),
                         ("lobster", "Lobster-Regular.ttf")):
    font_dir = project_root / "app_plugins" / "builtin" / "batch_text_video" / "fonts" / family
    for resource in (filename, "OFL.txt", "METADATA.pb", "SOURCE.txt"):
        data_file = font_dir / resource
        if not data_file.is_file():
            raise SystemExit("Missing bundled title font resource: " + str(data_file))
        datas.append((str(data_file), data_file.parent.relative_to(project_root).as_posix()))

# Legacy private QA bundle only; public packages use a user-installed CLI.
external_cli = os.environ.get("ASSISTANTTOOL_EXTERNAL_CLI", "1") == "1"
ffmpeg_runtime = project_root / "runtime" / "ffmpeg"
required_ffmpeg_files = ("ffmpeg.exe", "ffprobe.exe", "ffplay.exe", "LICENSE", "README.txt", "BUILD_INFO.txt")
missing_ffmpeg_files = [name for name in required_ffmpeg_files if not (ffmpeg_runtime / name).is_file()]
if missing_ffmpeg_files and not external_cli:
    raise SystemExit("Missing pinned FFmpeg runtime: " + ", ".join(missing_ffmpeg_files)
                     + ". Run: python packaging/fetch_ffmpeg.py")
if os.environ.get("ASSISTANTTOOL_VERIFIED_MEDIA") == "1":
    _media = run_path(str(project_root / "packaging/media_provenance.py"))
    _expected_cli = _media["CLI_FILES"]
    _errors = [] if external_cli else _media["directory_mismatches"](project_root, _expected_cli)
    if _errors:
        raise SystemExit("Verified FFmpeg candidate bytes do not match: " + ", ".join(_errors))
    _prepare = run_path(str(project_root / "packaging/prepare_verified_media.py"))
    _qt_archive = os.environ.get("ASSISTANTTOOL_QT_MEDIA_CANDIDATE_ZIP")
    if not _qt_archive:
        raise SystemExit("Verified Qt LGPL media ZIP is required")
    _qt_media = _prepare["stage_qt_media"](_qt_archive, project_root / "runtime/qt-ffmpeg")
    # Ensure the dependency scanner resolves Qt against LGPL, not the GPL CLI.
    os.environ["PATH"] = str(_qt_media) + os.pathsep + os.environ.get("PATH", "")
    for _name in _prepare["PINNED"]["qt_media"]["files"]:
        _source = _qt_media / _name
        if _name.lower().endswith(".dll"):
            binaries.append((str(_source), "."))
        else:
            datas.append((str(_source), Path(_name).parent.as_posix()))
    if not external_cli:
        for _relative in _expected_cli:
            _file = Path(_relative)
            datas.append((str(project_root / _file), str(_file.parent).replace(chr(92), "/")))
elif not external_cli:
    for runtime_name in required_ffmpeg_files:
        datas.append((str(ffmpeg_runtime / runtime_name), "runtime/ffmpeg"))

# Native DNxHR alpha decoder and complete source/licence provenance.
dnx_runtime = project_root / "app_plugins" / "builtin" / "batch_text_video" / "native"
collect_reviewed_data(dnx_runtime, (
    "dnx-alpha.exe", "LICENSE-APACHE.txt", "THIRD_PARTY_NOTICES.txt",
    "RUST-THIRD-PARTY.html", "BUILD_INFO.json", "Cargo.toml", "Cargo.lock",
    "src/main.rs",
))

# Generate and collect the Windows UI Automation wrapper used by the external
# Flow parameter guard. This avoids trying to create comtypes.gen files beside
# the installed executable at runtime.
GetModule("UIAutomationCore.dll")

for package_name in (
    "stable_whisper",
    "faster_whisper",
    "onnxruntime",
    "ctranslate2",
    "tokenizers",
    "av",
    "elevenlabs",
    "PIL",
    "transformers",
    "pycaw",
    "comtypes",
    "yt_dlp",
):
    package_datas, package_binaries, package_hiddenimports = collect_all(package_name)
    datas += package_datas
    binaries += package_binaries
    hiddenimports += package_hiddenimports

hiddenimports += collect_submodules("googleapiclient")
hiddenimports += collect_submodules("google_auth_oauthlib")
hiddenimports += collect_submodules("comtypes.gen")
hiddenimports += collect_submodules("app_plugins")
datas += copy_metadata("av")

a = Analysis(
    [str(project_root / "main.py")],
    pathex=[str(project_root)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=runtime_hooks,
    excludes=[
        "IPython",
        "PyQt5",
        "PyQt5_sip",
        "PyQt6",
        "PyQt6_sip",
        "jupyter",
        "jupyter_client",
        "jupyter_core",
        "jupyterlab",
        "keras",
        "notebook",
        "pandas",
        "tensorboard",
        "tensorflow",
    ],
    noarchive=False,
    optimize=0,
)

# Qt hooks discover optional QML plugins this Widgets/WebEngine app does not
# use. Keep Qt Multimedia, Quick/Quick Controls, and WebEngine intact.
prune_qt = run_path(str(project_root / "packaging/prune_qt.py"))["prune_qt"]
a.binaries, a.datas = prune_qt(a.binaries, a.datas)
if os.environ.get("ASSISTANTTOOL_VERIFIED_MEDIA") == "1":
    a.binaries = _prepare["isolate_cli_toc"](a.binaries, ffmpeg_runtime, _qt_media, binary_entries=True)
    a.datas = _prepare["isolate_cli_toc"](a.datas, ffmpeg_runtime, _qt_media)
    # Once CLI-origin duplicates are removed, put back only CPython's own
    # version-pinned libffi and zlib for _ctypes.pyd and Tcl respectively.
    _python_bins, _python_data = _prepare["python_runtime_entries"](sys.base_prefix)
    a.binaries = _prepare["replace_python_runtime_toc"](a.binaries, _python_bins)
    a.datas = _prepare["replace_python_runtime_toc"](a.datas, _python_data)

if external_cli:
    def exclude_independent_cli(entries):
        cli = ffmpeg_runtime.resolve()
        for dest, source, kind in entries:
            norm = str(dest).replace(chr(92), "/").casefold()
            if (Path(source).resolve().is_relative_to(cli) or norm.startswith("runtime/ffmpeg/")
                    or norm.rsplit("/", 1)[-1] in {"ffmpeg.exe", "ffprobe.exe", "ffplay.exe"}):
                continue
            yield dest, source, kind
    a.binaries = list(exclude_independent_cli(a.binaries))
    a.datas = list(exclude_independent_cli(a.datas))

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="AssistantTool",
    icon=str(app_icon),
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="AssistantTool",
)

if external_cli:
    (Path(DISTPATH) / 'AssistantTool' / 'EXTERNAL-FFMPEG.txt').write_text(
        'Independent FFmpeg is not supplied. Install a Windows static build from https://ffmpeg.org/download.html#build-windows\n'
        'Put ffmpeg.exe, ffprobe.exe and ffplay.exe in runtime/ffmpeg beside AssistantTool.exe, or on PATH.\n', encoding='utf-8')

if local_media_probe:
    (Path(DISTPATH) / 'AssistantTool' / 'LOCAL-TEST-ONLY.txt').write_text(
        'Internal PySide6 migration verification build. Do not distribute.\n', encoding='utf-8')
