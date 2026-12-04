# -*- mode: python ; coding: utf-8 -*-

import os
from pathlib import Path
import PySide6
from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, copy_metadata


ROOT = Path.cwd()
PACKAGE_ROOT = ROOT / "voice_stt_client"
FEEDBACK_SOUNDS = PACKAGE_ROOT / "assets" / "feedback_sounds" / "debug"
PYSIDE_DIR = Path(PySide6.__file__).resolve().parent
version_file = os.environ.get("VOICE_STT_VERSION_FILE")
if not version_file:
    raise RuntimeError("VOICE_STT_VERSION_FILE must be provided by scripts/build.py")
# AP-FINAL-DELIVERY: scripts/build.py names every EXE through
# scripts/artifact_names.py and chooses the variant; the spec never invents a
# name of its own. onedir is the Setup payload, portable the single-file EXE.
build_kind = os.environ.get("VOICE_STT_BUILD_KIND")
exe_name = os.environ.get("VOICE_STT_EXE_NAME")
variant_file = os.environ.get("VOICE_STT_VARIANT_FILE")
if build_kind not in {"onedir", "portable"} or not exe_name or not variant_file:
    raise RuntimeError("VOICE_STT_BUILD_KIND/EXE_NAME/VARIANT_FILE must be provided by scripts/build.py")
APP_ICON = PACKAGE_ROOT / "assets" / "icons" / "VoiceSTT.ico"
ONEDIR_FOLDER = "onedir"

# The effect catalogues are data, not code: lefx.sets.<name>.package_file()
# returns a path beside its own module, so the archives have to land at the same
# relative place inside the bundle. collect_data_files puts them there.
lefx_catalogues = collect_data_files("lefx", includes=["**/*.lefxset"])
engine_assets = collect_data_files("dynamic_icon_engine")
if not engine_assets:
    raise RuntimeError("Dynamic Icon Engine symbol resources are missing.")
if not lefx_catalogues:
    raise RuntimeError(
        "No .lefxset archives found in the installed lefx package. The build "
        "would produce a client whose every LED rule fails to resolve."
    )

a = Analysis(
    [str(PACKAGE_ROOT / "app.py")],
    pathex=[str(ROOT)],
    binaries=collect_dynamic_libs("libusb_package"),
    datas=[
        (str(PACKAGE_ROOT / "config.yaml"), "voice_stt_client"),
        (str(ROOT / "VERSION"), "voice_stt_client"),
        (os.environ['VOICE_STT_BUILD_IDENTITY_FILE'], "voice_stt_client"),
        # Explicit, embedded variant marker (core/data_paths.py); never a file name.
        (variant_file, "voice_stt_client"),
        (str(APP_ICON), "voice_stt_client/assets/icons"),
        (str(PACKAGE_ROOT / 'resources'), 'voice_stt_client/resources'),
        (
            str(FEEDBACK_SOUNDS),
            "voice_stt_client/assets/feedback_sounds/debug",
        ),
        *lefx_catalogues,
        *engine_assets,
        # The configurator discovers the packaged effect sets via LEFX entry points.
        *copy_metadata("led-controller-version-3"),
        (str(PACKAGE_ROOT / "ui" / "settings_v2" / "resources"),
         "voice_stt_client/ui/settings_v2/resources"),
    ],
    hiddenimports=[
        "PySide6.QtMultimedia",
        "usb.core",
        "usb.util",
        "libusb_package",
        # Reached through importlib by name, so static analysis cannot see them.
        "lefx.sets.core_set",
        "lefx.sets.smartspeaker_set",
        # The hardware output is built directly rather than looked up through
        # entry points, because a frozen build carries no distribution metadata.
        "lefx.device.respeaker.registration",
        # What the effects themselves import. They live inside the .lefxset
        # archives and are extracted and imported at run time, so no static
        # analysis can see them -- a frozen build without these loads the
        # catalogue halfway and says so only in a log line. Kept in step with
        # the sets: an effect that imports something new needs it named here.
        "colorsys",
        "math",
        "random",
    ],
    hookspath=[],
    hooksconfig={},
    # Runs at bootstrap, before the application imports anything. Python's
    # Windows platform probes reach for WMI, which is slow on the first call and
    # can be far worse on a managed machine -- and libusb_package asks for
    # platform.system() while it is being imported. Neutralised once, up front,
    # rather than worked around at each call site.
    runtime_hooks=[str(ROOT / "scripts" / "pyinstaller_runtime_platform.py")],
    # The embedded controller never serves HTTP. Since lefx.interfaces resolves
    # create_app lazily, nothing imports this chain any more -- excluding it
    # keeps that true rather than trusting it to stay true.
    excludes=[
        "fastapi",
        "starlette",
        "uvicorn",
        "pydantic",
        "lefx.interfaces.api",
        "lefx.interfaces.cli",
        # The simulator is a diagnostic tool and a separate program; it has no
        # place in a release build.
        "lefx.device.simulated_respeaker",
        "lefx.config_widget.testlab",
        "dynamic_settings_widget.testlab",
        "voice_stt_client.ui.floating_overlay.testlab",
    ],
    noarchive=False,
    optimize=0,
)

# Python distributions can carry their own Universal CRT and VC runtime. In a
# one-file build those DLLs land at the extraction root and win Windows' DLL
# lookup before the newer copies shipped with PySide6. QtCore then fails with
# ERROR_PROC_NOT_FOUND. Windows 10/11 provide the UCRT/API-set forwarders; keep
# those out of the bundle and use PySide6's qualified VC runtime at the root.
root_runtime_names = {"vcruntime140.dll", "vcruntime140_1.dll"}
filtered_binaries = []
for entry in a.binaries:
    destination = Path(entry[0])
    name = destination.name.lower()
    is_root = len(destination.parts) == 1
    if is_root and (
        name == "ucrtbase.dll"
        or name.startswith("api-ms-win-")
        or name in {"icuuc.dll", "icuin.dll"}
        or name.startswith("icudt")
    ):
        continue
    if is_root and name in root_runtime_names:
        continue
    filtered_binaries.append(entry)
a.binaries = filtered_binaries
a.binaries += [
    (runtime_name, str(PYSIDE_DIR / runtime_name), "BINARY")
    for runtime_name in sorted(root_runtime_names)
]

pyz = PYZ(a.pure)

common = dict(
    name=exe_name,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    version=version_file,
    icon=str(APP_ICON),
)

if build_kind == "portable":
    exe = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.datas,
        [],
        upx_exclude=[],
        runtime_tmpdir=None,
        **common,
    )
else:
    exe = EXE(pyz, a.scripts, [], exclude_binaries=True, **common)
    # The folder keeps a short fixed name (MAX_PATH of deep Qt/PortAudio files);
    # the label already names the enclosing dist/<label>/ folder and the EXE.
    coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=True, upx_exclude=[], name=ONEDIR_FOLDER)
