"""Build and smoke-test the Windows executable with PyInstaller."""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import re
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import artifact_names


REPO_ROOT = Path(__file__).resolve().parents[1]
VERSION_FILE = REPO_ROOT / "VERSION"
SPEC_FILE = REPO_ROOT / "voice-stt-client.spec"
DIST_DIR = REPO_ROOT / "dist"
BUILD_DIR = REPO_ROOT / "build"
ICON_FILE = REPO_ROOT / "voice_stt_client" / "assets" / "icons" / "VoiceSTT.ico"
VARIANTS = {"onedir": "installed", "portable": "portable"}
ONEDIR_FOLDER = "onedir"  # must match voice-stt-client.spec
VERSION_PATTERN = re.compile(r"\d+\.\d+\.\d+")
PYINSTALLER_BOOTSTRAP = (
    "import platform; "
    "platform.system=lambda:'Windows'; "
    "platform.machine=lambda:'AMD64'; "
    "platform.win32_ver=lambda *args,**kwargs:('11','','','Multiprocessor Free'); "
    "platform._get_machine_win32=lambda:'AMD64'; "
    "platform._Processor.get=lambda:'AMD64'; "
    "from PyInstaller.__main__ import run; run()"
)
REQUIRED_BUILD_PYTHON = (3, 12, 10)


class BuildError(RuntimeError):
    """Raised when a reproducible executable cannot be produced."""


def verify_build_python(version_info: object | None = None) -> None:
    """Require the interpreter used by the verified Windows V1 build."""
    info = sys.version_info if version_info is None else version_info
    actual = tuple(info[:3])
    if actual != REQUIRED_BUILD_PYTHON:
        expected = ".".join(str(part) for part in REQUIRED_BUILD_PYTHON)
        found = ".".join(str(part) for part in actual)
        raise BuildError(
            f"Windows release builds require Python {expected}; found {found}. "
            "The GUI runtime must be requalified before changing this pin."
        )


def read_version(path: Path = VERSION_FILE) -> str:
    value = path.read_text(encoding="utf-8").strip()
    if VERSION_PATTERN.fullmatch(value) is None:
        raise BuildError(f"Invalid version in {path}: {value!r}")
    return value


def _pe_text(value: str) -> str:
    if "'" in value or "\\" in value or "\n" in value:
        raise BuildError(f"Unsupported character in PE text: {value!r}")
    return value


def render_windows_version_info(version: str, *, kind: str = "app", label=None) -> str:
    """Return a PyInstaller version resource derived from ``VERSION``.

    The numeric file/product version is exactly the SemVer of ``VERSION``;
    the textual ProductVersion carries the full build label (dev/dirty
    suffix) and ``Comments`` the provenance, so Explorer, file name, client
    build information and the installer registration say the same thing.
    """
    if label is None:
        label = artifact_names.BuildLabel(version, "release", "unknown", None)
    if label.version != version:
        raise BuildError("PE version and build label disagree")
    major, minor, patch, build_number = label.numeric
    tuple_value = f"({major}, {minor}, {patch}, {build_number})"
    file_name = label.exe_name(kind)
    strings = [
        ("CompanyName", artifact_names.PUBLISHER),
        ("FileDescription", artifact_names.DESCRIPTIONS[kind]),
        ("FileVersion", version),
        ("InternalName", file_name[:-4]),
        ("OriginalFilename", file_name),
        ("ProductName", artifact_names.PRODUCT_NAME),
        ("ProductVersion", label.text),
        ("Comments", label.provenance()),
        ("LegalCopyright", artifact_names.PUBLISHER),
    ]
    rendered = ",\n".join(f"        StringStruct('{key}', '{_pe_text(value)}')" for key, value in strings)
    return f"""# UTF-8
VSVersionInfo(
  ffi=FixedFileInfo(
    filevers={tuple_value},
    prodvers={tuple_value},
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
  ),
  kids=[
    StringFileInfo([
      StringTable('040704B0', [
{rendered}
      ])
    ]),
    VarFileInfo([VarStruct('Translation', [1031, 1200])])
  ]
)
"""


def _validated_output_dir(path: Path) -> Path:
    resolved = path.resolve()
    if resolved.parent != REPO_ROOT.resolve() or resolved.name != "build":
        raise BuildError(f"Refusing to clean unexpected path: {resolved}")
    return resolved


def clean_outputs() -> None:
    """Remove only PyInstaller's work folder; finished builds are never deleted."""
    target = _validated_output_dir(BUILD_DIR)
    if target.exists():
        shutil.rmtree(target)


def run(command: list[str], *, env: dict[str, str] | None = None) -> None:
    result = subprocess.run(command, cwd=REPO_ROOT, env=env, check=False)
    if result.returncode != 0:
        raise BuildError(f"Command failed with exit code {result.returncode}: {' '.join(command)}")


def expected_package_assets() -> set[str]:
    source = REPO_ROOT / "voice_stt_client" / "assets" / "feedback_sounds" / "debug"
    sounds = sorted(source.glob("*.wav"))
    if not sounds:
        raise BuildError("No packaged feedback WAV files found")
    expected = {"voice_stt_client/config.yaml", "voice_stt_client/build_identity.json",
                "voice_stt_client/distribution_variant.json", "voice_stt_client/assets/icons/VoiceSTT.ico"}
    expected |= {f"voice_stt_client/assets/feedback_sounds/debug/{sound.name}" for sound in sounds}
    expected |= {f"voice_stt_client/resources/{path.name}" for path in
                 (REPO_ROOT / 'voice_stt_client/resources').glob('*.json')}
    expected |= {f"voice_stt_client/ui/settings_v2/resources/{path.name}" for path in
                 (REPO_ROOT / 'voice_stt_client/ui/settings_v2/resources').glob('*.json')}
    return expected


def verify_frozen_feedback_assets(exe_path: Path, *, onedir: bool = False) -> None:
    """Check the paths that the frozen resolvers will actually use."""
    expected = expected_package_assets()
    if onedir:
        internal = exe_path.parent / "_internal"
        bundled = {path.relative_to(internal).as_posix() for path in internal.rglob("*") if path.is_file()}
    else:
        from PyInstaller.archive.readers import CArchiveReader
        bundled = {name.replace("\\", "/") for name in CArchiveReader(str(exe_path)).toc}
    missing = expected - bundled
    if missing:
        raise BuildError(f"Frozen client is missing package assets: {', '.join(sorted(missing))}")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sanitized_build_path() -> str:
    """Return a PATH that cannot leak unrelated native DLLs into the bundle."""
    windows_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    candidates = (
        Path(sys.executable).resolve().parent,
        Path(sys.base_prefix).resolve(),
        windows_root / "System32",
        windows_root,
    )
    unique: list[str] = []
    for candidate in candidates:
        value = str(candidate)
        if value.casefold() not in {item.casefold() for item in unique}:
            unique.append(value)
    return os.pathsep.join(unique)


def run_frozen_smoke(command: list[str], folder: str, env: dict[str, str], *, timeout: float = 60):
    """Keep the bootloader alive until timeout cleanup kills its whole tree."""
    process = subprocess.Popen(command, cwd=folder, env=env, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        output, _ = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        # subprocess.run kills only the onefile parent; its child can retain
        # the temporary cwd and mask the timeout with WinError32 on cleanup.
        subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'],
            capture_output=True, check=False, creationflags=subprocess.CREATE_NO_WINDOW)
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=10)
        raise BuildError('Frozen smoke timed out: '+command[1]) from exc
    if output:
        print(output, end='')
    return subprocess.CompletedProcess(command, process.returncode, output)


def source_identity() -> dict:
    """Same stamp logic as wheel/sdist; never a guessed release SHA."""
    import runpy
    # setup.py's identity is deliberately independent of application imports.
    return runpy.run_path(str(REPO_ROOT / 'setup.py'))['identity']()


def resolve_dist_root(dist_dir: Path | None) -> Path:
    if dist_dir is None:
        return DIST_DIR
    dist_dir = Path(dist_dir).resolve()
    if dist_dir.parent != REPO_ROOT.resolve() or not dist_dir.name.startswith("dist-"):
        raise BuildError("Alternate dist directory must be a named dist-* folder inside the repository")
    return dist_dir


def pyinstaller_environment(stamps: dict[str, Path], kind: str, exe_stem: str) -> dict[str, str]:
    env = os.environ.copy()
    env.update(VOICE_STT_VERSION_FILE=str(stamps["version"]), VOICE_STT_BUILD_IDENTITY_FILE=str(stamps["identity"]),
               VOICE_STT_VARIANT_FILE=str(stamps["variant"]), VOICE_STT_BUILD_KIND=kind,
               VOICE_STT_EXE_NAME=exe_stem)
    env["PATH"] = sanitized_build_path()
    site_dir = REPO_ROOT / "scripts" / "pyinstaller_site"
    # Only the build's own hook directory: an inherited PYTHONPATH (e.g. a
    # user-wide tools folder) would let foreign packages into the analysis.
    env["PYTHONPATH"] = str(site_dir)
    return env


def freeze_variant(kind: str, label, identity: dict, out_dir: Path, folder: Path) -> Path:
    """One PyInstaller run for ``onedir`` or ``portable`` with private stamps."""
    import json
    variant_dir = folder / kind
    variant_dir.mkdir()
    exe_kind = "app" if kind == "onedir" else "portable"
    exe_stem = label.exe_name(exe_kind)[:-4]
    # Keep the stamps private to this invocation, including when a build
    # test runs alongside PyInstaller and supplies its own fixture stamp.
    stamps = {"version": variant_dir / "version.txt", "identity": variant_dir / "build_identity.json",
              "variant": variant_dir / "distribution_variant.json"}
    stamps["version"].write_text(render_windows_version_info(label.version, kind=exe_kind, label=label),
                                 encoding="utf-8")
    stamps["identity"].write_text(json.dumps(identity, indent=2) + '\n', encoding='utf-8')
    stamps["variant"].write_text(json.dumps({"schemaVersion": 1, "variant": VARIANTS[kind]}) + "\n",
                                 encoding="utf-8")
    command = [sys.executable, "-c", PYINSTALLER_BOOTSTRAP, "--noconfirm", "--clean",
               "--distpath", str(out_dir), "--workpath", str(BUILD_DIR / label.text / kind),
               str(SPEC_FILE)]
    run(command, env=pyinstaller_environment(stamps, kind, exe_stem))
    exe_path = (out_dir / ONEDIR_FOLDER / f"{exe_stem}.exe") if kind == "onedir" else out_dir / f"{exe_stem}.exe"
    if not exe_path.is_file() or exe_path.stat().st_size == 0:
        raise BuildError(f"Expected executable was not created: {exe_path}")
    return exe_path


def verify_probe(probe: dict, *, kind: str, label, exe_path: Path) -> None:
    identity = probe.get('buildIdentity') or {}
    commit = identity.get('clientCommit')
    if probe.get('result') != 'PASS':
        raise BuildError('Frozen GUI probe did not pass')
    if label.mode in ("release", "dev"):
        if commit != label.source_commit:
            raise BuildError('Frozen candidate has no qualified source identity')
    elif commit != 'unknown':
        raise BuildError('A dirty/unknown build must not claim a clean commit')
    distribution = probe.get('distribution') or {}
    if distribution.get('variant') != VARIANTS[kind]:
        raise BuildError(f"Frozen variant marker mismatch: {distribution.get('variant')!r}")
    if distribution.get('iconSha256') != sha256_file(ICON_FILE):
        raise BuildError('Frozen application icon differs from the released ICO')
    if distribution.get('iconSizes') != [16, 20, 24, 32, 40, 48, 64, 96, 128, 256]:
        raise BuildError('Frozen application icon lacks the ten released sizes')
    if kind == "portable":
        expected_home = exe_path.resolve().parent / "Data"
        if Path(distribution.get('dataHome', '')) != expected_home:
            raise BuildError('Portable data home is not beside the started EXE')
        if expected_home.exists():
            raise BuildError('The probe created a portable Data folder')


def smoke_variant(kind: str, label, exe_path: Path) -> dict:
    """Start the real EXE from a foreign cwd: --version and the GUI probe."""
    import json
    with tempfile.TemporaryDirectory(prefix='voice-stt-frozen-smoke-') as folder:
        for smoke_argument in ("--version", "--verify-gui-runtime"):
            command = [str(exe_path), smoke_argument]
            if smoke_argument == '--verify-gui-runtime':
                command += ['--verification-output', str(Path(folder) / 'probe.json')]
            smoke_env = os.environ.copy()
            smoke_env['QT_QPA_PLATFORM'] = 'offscreen'
            result = run_frozen_smoke(command, folder, smoke_env)
            if result.returncode != 0:
                failure_path = Path(folder) / 'probe.json'
                detail = failure_path.read_text(encoding='utf8') if failure_path.is_file() else result.stdout
                raise BuildError(f"Executable smoke test {smoke_argument} failed with exit code "
                                 f"{result.returncode}: {detail}")
        probe = json.loads((Path(folder) / 'probe.json').read_text(encoding='utf-8'))
    verify_probe(probe, kind=kind, label=label, exe_path=exe_path)
    return probe


def write_manifest(out_dir: Path, label, identity: dict, artifacts: dict[str, Path]) -> Path:
    """build-info.json + SHA256SUMS.txt of everything this build produced."""
    import json
    import platform
    import PyInstaller
    files = sorted(path for path in out_dir.rglob("*") if path.is_file()
                   and path.name not in {"build-info.json", "SHA256SUMS.txt"})
    sums = {path.relative_to(out_dir).as_posix(): sha256_file(path) for path in files}
    (out_dir / "SHA256SUMS.txt").write_text("".join(f"{digest}  {name}\n" for name, digest in sums.items()),
                                            encoding="utf-8")
    described = {}
    for kind, path in artifacts.items():
        name = path.relative_to(out_dir).as_posix()
        described[kind] = dict(name=name, sha256=sums[name], size=path.stat().st_size)
    info = dict(schemaVersion=1, product=artifact_names.PRODUCT_NAME, publisher=artifact_names.PUBLISHER,
                version=label.version, label=label.text, mode=label.mode, buildId=label.build_id,
                provenance=label.provenance(), identity=identity, builtAtUtc=artifact_names.utc_build_id(),
                python=platform.python_version(), pyinstaller=PyInstaller.__version__, artifacts=described)
    path = out_dir / "build-info.json"
    path.write_text(json.dumps(info, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def build(*, clean: bool = False, smoke_test: bool = True, dist_dir: Path | None = None,
          release: bool = False, variants: tuple[str, ...] = ("onedir", "portable"),
          build_id: str | None = None, installer: bool = False, makensis: Path | None = None) -> dict[str, Path]:
    """Build the requested variants of one source state into ``dist/<label>/``.

    Returns ``{"app": onedir main EXE, "portable": ..., "setup": ...}``.
    An existing label folder is never reused or overwritten.
    """
    if os.name != "nt":
        raise BuildError("The Windows executable must be built on Windows.")
    verify_build_python()
    unknown = set(variants) - set(VARIANTS)
    if unknown or not variants:
        raise BuildError(f"Unknown build variants: {sorted(unknown)}")
    if installer and "onedir" not in variants:
        raise BuildError("The setup is built from the onedir variant")
    dist_root = resolve_dist_root(dist_dir)
    if clean:
        clean_outputs()

    version = read_version()
    identity = source_identity()
    if identity.get("version") != version:
        raise BuildError("Build identity and VERSION disagree")
    try:
        label = artifact_names.build_label(identity, release=release, build_id=build_id)
    except artifact_names.NamingError as exc:
        raise BuildError(str(exc)) from exc
    out_dir = artifact_names.output_dir(dist_root, label)
    if out_dir.exists():
        raise BuildError(f"Build output already exists and is never overwritten: {out_dir}")
    out_dir.mkdir(parents=True)
    artifacts: dict[str, Path] = {}
    with tempfile.TemporaryDirectory(prefix="voice-stt-build-") as folder:
        for kind in ("onedir", "portable"):
            if kind in variants:
                artifacts["app" if kind == "onedir" else "portable"] = freeze_variant(
                    kind, label, identity, out_dir, Path(folder))

    if smoke_test:
        for key, exe_path in artifacts.items():
            kind = "onedir" if key == "app" else "portable"
            verify_frozen_feedback_assets(exe_path, onedir=kind == "onedir")
            smoke_variant(kind, label, exe_path)

    if installer:
        from scripts import installer as setup_builder
        artifacts["setup"] = setup_builder.build_setup(out_dir, label, artifacts["app"].parent, makensis)

    write_manifest(out_dir, label, identity, artifacts)
    for key, exe_path in artifacts.items():
        print(f"Built {key}: {exe_path} ({exe_path.stat().st_size} bytes) SHA-256 {sha256_file(exe_path)}")
    print(f"Version {version}; label {label.text}; {label.provenance()}")
    return artifacts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--clean", action="store_true", help="remove PyInstaller's work folder first")
    parser.add_argument("--no-smoke", action="store_true", help="skip starting the built executables")
    parser.add_argument("--dist-dir", type=Path, help="build into a separate dist-* folder")
    parser.add_argument("--release", action="store_true",
                        help="qualified release names (clean exact commit only; otherwise refused)")
    parser.add_argument("--variant", action="append", choices=sorted(VARIANTS),
                        help="build only this variant (repeatable; default: onedir and portable)")
    parser.add_argument("--installer", action="store_true", help="also build the NSIS setup from onedir")
    parser.add_argument("--makensis", type=Path, help="verified makensis.exe (see scripts/installer.py)")
    args = parser.parse_args(argv)
    try:
        build(clean=args.clean, smoke_test=not args.no_smoke, dist_dir=args.dist_dir, release=args.release,
              variants=tuple(args.variant or ("onedir", "portable")), installer=args.installer,
              makensis=args.makensis)
        return 0
    except (BuildError, OSError, subprocess.SubprocessError) as exc:
        print(f"build stopped: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
