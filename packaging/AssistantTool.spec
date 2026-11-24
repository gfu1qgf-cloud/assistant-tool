# -*- mode: python ; coding: utf-8 -*-
import sys
import os
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_submodules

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

waste_data = project_root / "app_plugins" / "builtin" / "waste_reminder" / "data"
for data_file in waste_data.rglob("*"):
    if data_file.is_file():
        destination = data_file.parent.relative_to(project_root).as_posix()
        datas.append((str(data_file), destination))

# Prompt SKILL is runtime data, not developer documentation. Bundle only its
# reviewed text resources; never collect private jobs/reference snapshots.
image_skill = project_root / 'app_plugins/builtin/image_remix/skills/lzx4-biblical-image-prompts'
for relative in ('SKILL.md', 'agents/openai.yaml', 'references/jesus-appearance.md',
                 'references/biblical-continuity.md', 'references/scene-playbook.md',
                 'references/reference-fidelity.md', 'references/output-examples.md'):
    resource = image_skill / relative
    if not resource.is_file():
        raise SystemExit('Missing image prompt SKILL resource: ' + relative)
    datas.append((str(resource), resource.parent.relative_to(project_root).as_posix()))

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

# Bundle the standard, pinned FFmpeg processes and their original notices.
ffmpeg_runtime = project_root / "runtime" / "ffmpeg"
required_ffmpeg_files = ("ffmpeg.exe", "ffprobe.exe", "ffplay.exe", "LICENSE", "README.txt", "BUILD_INFO.txt")
missing_ffmpeg_files = [name for name in required_ffmpeg_files if not (ffmpeg_runtime / name).is_file()]
if missing_ffmpeg_files:
    raise SystemExit("Missing pinned FFmpeg runtime: " + ", ".join(missing_ffmpeg_files)
                     + ". Run: python packaging/fetch_ffmpeg.py")
for runtime_name in required_ffmpeg_files:
    datas.append((str(ffmpeg_runtime / runtime_name), "runtime/ffmpeg"))

# Native DNxHR alpha decoder and complete source/licence provenance.
dnx_runtime = project_root / "app_plugins" / "builtin" / "batch_text_video" / "native"
for resource in ("dnx-alpha.exe", "LICENSE-APACHE.txt", "THIRD_PARTY_NOTICES.txt", "RUST-THIRD-PARTY.html", "BUILD_INFO.json"):
    if not (dnx_runtime / resource).is_file():
        raise SystemExit("Missing DNxHR alpha resource: " + resource)
for resource in dnx_runtime.rglob("*"):
    if resource.is_file() and resource.suffix in {".exe", ".txt", ".html", ".json", ".toml", ".lock", ".rs"}:
        datas.append((str(resource), resource.parent.relative_to(project_root).as_posix()))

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

# Qt's GUI hook discovers all platform input contexts. This app uses the
# native Windows input context and does not use GPL-only Qt Virtual Keyboard.
def is_virtual_keyboard(entry):
    return "virtualkeyboard" in Path(entry[0]).name.casefold()


a.binaries = [entry for entry in a.binaries if not is_virtual_keyboard(entry)]
a.datas = [entry for entry in a.datas if not is_virtual_keyboard(entry)]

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

# Chrome must load this editable/unpacked resource beside the EXE, not from
# PyInstaller's internal Python directory. Build from pinned upstream inputs;
# do not copy the developer's currently active extension or private settings.
from runpy import run_path
stage_flow_bridge = run_path(str(project_root / 'packaging/flow_bridge_resources.py'))['stage_flow_bridge']
stage_flow_bridge(project_root, Path(DISTPATH) / 'AssistantTool')
if local_media_probe:
    (Path(DISTPATH) / 'AssistantTool' / 'LOCAL-TEST-ONLY.txt').write_text(
        'Internal PySide6 migration verification build. Do not distribute.\n', encoding='utf-8')
