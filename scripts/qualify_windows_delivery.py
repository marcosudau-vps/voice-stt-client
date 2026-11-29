"""Qualify the real Windows delivery artifacts (AP-FINAL-DELIVERY).

Subcommands (all evidence goes to ``--work``; nothing touches the real
installed client, the real profile's data or the registry):

``host``     PE/ICO metadata of all EXEs; onedir data layout with an isolated
             VOICESTT_CLIENT_HOME; portable from an empty folder with spaces/
             Unicode, foreign cwd, relative start, restart, rename, move, EXE
             swap and a write-protected folder. Only the hidden
             ``--verify-data-layout`` probe runs (no tray, network, hotkeys or
             LED). The real profile locations are compared before/after by
             metadata only.
``fixture``  test-only second setup with a higher VERSION from a copy of the
             onedir build (production VERSION unchanged; never a deliverable).
``sandbox``  runs scripts/qualification/windows_sandbox_delivery_test.ps1 in a
             disposable Windows Sandbox without network: interactive install,
             update, running-app refusal, downgrade, uninstall, data deletion
             and portable incl. real client starts and screenshots.
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import artifact_names, installer

REPO_ROOT = Path(__file__).resolve().parents[1]
SANDBOX_SCRIPT = REPO_ROOT / "scripts" / "qualification" / "windows_sandbox_delivery_test.ps1"
ICON_FILE = REPO_ROOT / "voice_stt_client" / "assets" / "icons" / "VoiceSTT.ico"
CLEAN_ENV_PREFIXES = ("VOICESTT_", "VOICE_STT_", "QT_", "PYTHON", "GIT_")


def sha256(path: Path) -> str:
    return installer.sha256_file(path)


class Recorder:
    def __init__(self, path: Path):
        self.path, self.checks, self.facts = path, [], {}

    def check(self, name: str, ok: bool, detail="") -> bool:
        self.checks.append(dict(id=name, ok=bool(ok), detail=str(detail)))
        print(("PASS " if ok else "FAIL ") + name + (f"  {detail}" if detail else ""), flush=True)
        self.save()
        return ok

    def fact(self, name: str, value) -> None:
        self.facts[name] = value
        self.save()

    def save(self) -> None:
        failed = [c["id"] for c in self.checks if not c["ok"]]
        self.path.write_text(json.dumps(dict(checks=self.checks, facts=self.facts,
                                             summary=dict(total=len(self.checks), failed=failed)),
                                        indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


# ----------------------------------------------------------------------------- PE metadata
def version_info(path: Path) -> dict:
    """FixedFileInfo + string table of a PE file via version.dll (no third party)."""
    api = ctypes.WinDLL("version")
    api.GetFileVersionInfoSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
    api.GetFileVersionInfoW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
    api.VerQueryValueW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p),
                                   ctypes.POINTER(wintypes.UINT)]
    size = api.GetFileVersionInfoSizeW(str(path), None)
    if not size:
        return {}
    buffer = ctypes.create_string_buffer(size)
    api.GetFileVersionInfoW(str(path), 0, size, buffer)
    pointer, length = ctypes.c_void_p(), wintypes.UINT()
    api.VerQueryValueW(buffer, "\\", ctypes.byref(pointer), ctypes.byref(length))
    fixed = ctypes.cast(pointer, ctypes.POINTER(wintypes.DWORD * 13)).contents
    numeric = lambda high, low: f"{high >> 16}.{high & 0xFFFF}.{low >> 16}.{low & 0xFFFF}"
    api.VerQueryValueW(buffer, "\\VarFileInfo\\Translation", ctypes.byref(pointer), ctypes.byref(length))
    translation = ctypes.cast(pointer, ctypes.POINTER(wintypes.WORD * 2)).contents
    block = f"{translation[0]:04x}{translation[1]:04x}"
    strings = {}
    for key in ("ProductName", "ProductVersion", "FileVersion", "CompanyName", "FileDescription",
                "OriginalFilename", "InternalName", "Comments", "LegalCopyright"):
        if api.VerQueryValueW(buffer, f"\\StringFileInfo\\{block}\\{key}", ctypes.byref(pointer), ctypes.byref(length)) \
                and length.value:
            strings[key] = ctypes.wstring_at(pointer, length.value).rstrip("\x00")
    return dict(file=path.name, fileVersion=numeric(fixed[2], fixed[3]), productVersion=numeric(fixed[4], fixed[5]),
                strings=strings)


def icon_group_sizes(path: Path) -> list[int]:
    """Sizes of the first RT_GROUP_ICON resource of a PE file."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.LoadLibraryExW.restype = wintypes.HMODULE
    kernel.LoadLibraryExW.argtypes = [wintypes.LPCWSTR, wintypes.HANDLE, wintypes.DWORD]
    kernel.FindResourceW.restype = wintypes.HRSRC
    kernel.FindResourceW.argtypes = [wintypes.HMODULE, ctypes.c_void_p, ctypes.c_void_p]
    kernel.LoadResource.restype = wintypes.HGLOBAL
    kernel.LoadResource.argtypes = [wintypes.HMODULE, wintypes.HRSRC]
    kernel.LockResource.restype = ctypes.c_void_p
    kernel.LockResource.argtypes = [wintypes.HGLOBAL]
    kernel.SizeofResource.argtypes = [wintypes.HMODULE, wintypes.HRSRC]
    kernel.FreeLibrary.argtypes = [wintypes.HMODULE]
    EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HMODULE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)
    kernel.EnumResourceNamesW.argtypes = [wintypes.HMODULE, ctypes.c_void_p, EnumProc, ctypes.c_void_p]
    module = kernel.LoadLibraryExW(str(path), None, 0x00000002 | 0x00000020)  # DATAFILE | IMAGE_RESOURCE
    if not module:
        return []
    names = []
    try:
        def collect(_module, _type, name, _param):
            names.append(name)
            return False
        kernel.EnumResourceNamesW(module, ctypes.c_void_p(14), EnumProc(collect), None)
        if not names:
            return []
        resource = kernel.FindResourceW(module, ctypes.c_void_p(names[0]), ctypes.c_void_p(14))
        data = ctypes.string_at(kernel.LockResource(kernel.LoadResource(module, resource)),
                                kernel.SizeofResource(module, resource))
    finally:
        kernel.FreeLibrary(module)
    count = int.from_bytes(data[4:6], "little")
    sizes = []
    for index in range(count):
        width = data[6 + index * 14]
        sizes.append(256 if width == 0 else width)
    return sorted(sizes)


def ico_sizes(path: Path) -> list[int]:
    data = path.read_bytes()
    count = int.from_bytes(data[4:6], "little")
    return sorted(256 if data[6 + i * 16] == 0 else data[6 + i * 16] for i in range(count))


def check_pe(rec: Recorder, path: Path, kind: str, label) -> None:
    info = version_info(path)
    rec.fact(f"pe:{path.name}", info)
    strings = info.get("strings", {})
    numeric = ".".join(str(part) for part in label.numeric)
    rec.check(f"pe.name.{kind}", path.name == label.exe_name(kind), path.name)
    rec.check(f"pe.numeric.{kind}", info.get("fileVersion") == numeric and info.get("productVersion") == numeric,
              f"{info.get('fileVersion')} / {info.get('productVersion')}")
    rec.check(f"pe.strings.{kind}", strings.get("ProductName") == artifact_names.PRODUCT_NAME
              and strings.get("CompanyName") == artifact_names.PUBLISHER
              and strings.get("ProductVersion") == label.text
              and strings.get("FileVersion") == label.version
              and strings.get("LegalCopyright") == artifact_names.PUBLISHER, json.dumps(strings, ensure_ascii=False))
    rec.check(f"pe.original_filename.{kind}", strings.get("OriginalFilename") == path.name,
              strings.get("OriginalFilename"))
    sizes = icon_group_sizes(path)
    rec.check(f"pe.icon.{kind}", sizes == ico_sizes(ICON_FILE), sizes)


# ----------------------------------------------------------------------------- host checks
def clean_env(**extra) -> dict:
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith(CLEAN_ENV_PREFIXES)}
    env.update(extra)
    return env


def probe(exe: Path, out: Path, *, cwd: Path, env: dict, write=False, command=None) -> tuple[int, dict | None]:
    arguments = ["--verify-data-layout", "--verification-output", str(out)] + (["--verification-write"] if write else [])
    if command is None:
        command = [str(exe), *arguments]
    else:
        command = [*command, *arguments]
    result = subprocess.run(command, cwd=cwd, env=env, timeout=180, capture_output=True, text=True,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    data = json.loads(out.read_text(encoding="utf-8")) if out.is_file() else None
    return result.returncode, data


def metadata_snapshot(paths: list[Path]) -> dict:
    """Names, sizes and mtimes only: proves that nothing changed, reads no content."""
    snapshot = {}
    for root in paths:
        if not root.exists():
            snapshot[str(root)] = None
            continue
        snapshot[str(root)] = sorted((str(p.relative_to(root)), p.stat().st_size, p.stat().st_mtime_ns)
                                     for p in root.rglob("*") if p.is_file())
    return snapshot


def registry_snapshot(key: str) -> str:
    result = subprocess.run(["reg", "query", key, "/s"], capture_output=True, text=True, check=False)
    return result.stdout if result.returncode == 0 else "<absent>"


def host(args) -> int:
    work = Path(args.work).resolve()
    work.mkdir(parents=True, exist_ok=True)
    rec = Recorder(work / "host-results.json")
    build = Path(args.build).resolve()
    info = json.loads((build / "build-info.json").read_text(encoding="utf-8"))
    label = artifact_names.build_label(info["identity"], release=info["mode"] == "release",
                                       build_id=info.get("buildId"))
    rec.check("label.matches_build_info", label.text == info["label"], info["label"])
    onedir_exe = build / "onedir" / label.exe_name("app")
    portable_exe = build / label.exe_name("portable")
    setup_exe = build / label.exe_name("setup")
    for kind, path in (("app", onedir_exe), ("portable", portable_exe), ("setup", setup_exe)):
        if path.is_file():
            check_pe(rec, path, kind, label)
        else:
            rec.check(f"artifact.{kind}", False, f"missing {path}")
    rec.check("ico.source", sha256(ICON_FILE) == "fe5923437115097f91e0b6a99026ab280d2873d78f44e33f6f9810dca5fad5d5"
              and ico_sizes(ICON_FILE) == [16, 20, 24, 32, 40, 48, 64, 96, 128, 256], ico_sizes(ICON_FILE))

    real = [Path.home() / ".voice-stt" / "client", Path(os.environ["LOCALAPPDATA"]) / "RealtimeSTT Client",
            Path(os.environ["LOCALAPPDATA"]) / "RealtimeSTT_Client"]
    real_before = metadata_snapshot(real)
    qt_key = r"HKCU\Software\MarcoSudau\RealtimeSTT Client"
    registry_before = registry_snapshot(qt_key)
    scratch = work / "host-scratch"
    if scratch.exists():
        raise SystemExit(f"host scratch already exists (evidence is never overwritten): {scratch}")
    bait = scratch / "Köder"
    foreign = scratch / "fremdes cwd"
    foreign.mkdir(parents=True)
    env = clean_env(VOICESTT_CLIENT_HOME=str(bait / "home"), VOICESTT_CLIENT_CONFIG=str(bait / "c.yaml"),
                    LOCALAPPDATA=str(bait / "local"), APPDATA=str(bait / "roaming"))

    # onedir (installed variant): honours VOICESTT_CLIENT_HOME, never writes beside the EXE.
    onedir_before = metadata_snapshot([onedir_exe.parent])
    installed_env = clean_env(VOICESTT_CLIENT_HOME=str(scratch / "installed-home"), LOCALAPPDATA=str(scratch / "installed-local"))
    code, data = probe(onedir_exe, scratch / "onedir-write.json", cwd=foreign, env=installed_env, write=True)
    rec.check("onedir.layout", code == 0 and data and data["variant"] == "installed"
              and Path(data["dataHome"]) == scratch / "installed-home" and data["qtSettingsFormat"] == "NativeFormat"
              and data["qtProbeValue"] is None, data and data.get("dataHome"))
    rec.check("onedir.no_writes_beside_exe", metadata_snapshot([onedir_exe.parent]) == onedir_before, "onedir unverändert")

    # portable from an empty folder with spaces and Unicode, foreign cwd, bait environment.
    first = scratch / "Portable Prüfung ü 測試"
    first.mkdir()
    exe = first / portable_exe.name
    shutil.copy2(portable_exe, exe)
    code, data = probe(exe, scratch / "p1-first-start.json", cwd=foreign, env=env, write=True)
    rec.check("portable.first_start", code == 0 and data["variant"] == "portable" and Path(data["dataHome"]) == first / "Data"
              and (first / "Data" / "config.yaml").is_file(), data and data.get("dataHome"))
    data_home = first / "Data"
    inside = all(Path(data[key]).resolve().is_relative_to(data_home.resolve())
                 for key in ("configPath", "historyDb", "cursorPath", "logDir", "observabilityDb", "lefxState", "qtSettings"))
    rec.check("portable.all_stores_in_data", inside, {k: data[k] for k in ("configPath", "historyDb", "cursorPath",
                                                                              "logDir", "observabilityDb", "lefxState", "qtSettings")})
    rec.check("portable.ignores_environment", not bait.exists() and data["credentialPrefix"].startswith("VoiceSTTClient/v2/portable/"),
              "Köderpfade nicht angelegt")

    def persisted(name, exe_path, cwd, command=None):
        code, data = probe(exe_path, scratch / f"{name}.json", cwd=cwd, env=env, command=command)
        return code == 0 and data and data["overlayOpacity"] == 0.37 and data["historyProbeEntries"] == 1 \
            and data["qtProbeValue"] == "portable", data

    ok, data = persisted("p2-restart", exe, foreign)
    rec.check("portable.restart_keeps_data", ok, data and data.get("dataHome"))
    renamed = first / "Mein umbenannter Client.exe"
    exe.rename(renamed)
    ok, data = persisted("p3-renamed", renamed, foreign)
    rec.check("portable.renamed_keeps_data", ok and Path(data["dataHome"]) == data_home, data and data.get("dataHome"))
    moved_root = scratch / "verschoben" / "Ziel ä"
    moved_root.parent.mkdir(parents=True)
    shutil.move(str(first), str(moved_root))
    moved_exe = moved_root / renamed.name
    ok, data = persisted("p4-moved", moved_exe, foreign)
    rec.check("portable.moved_with_data", ok and Path(data["dataHome"]) == moved_root / "Data", data and data.get("dataHome"))
    ok, data = persisted("p5-relative", moved_exe, moved_root.parent,
                         command=["cmd.exe", "/c", str(Path(moved_root.name) / moved_exe.name)])
    rec.check("portable.relative_start", ok and Path(data["dataHome"]) == moved_root / "Data", data and data.get("dataHome"))
    if args.swap_exe:
        swap = Path(args.swap_exe).resolve()
        moved_exe.unlink()
        replacement = moved_root / swap.name
        shutil.copy2(swap, replacement)
        ok, data = persisted("p6-swapped", replacement, foreign)
        rec.check("portable.exe_swap_keeps_data", ok and sha256(replacement) == sha256(swap), swap.name)
        rec.fact("swapExe", dict(name=swap.name, sha256=sha256(swap)))

    locked = scratch / "Schreibgeschützt"
    locked.mkdir()
    locked_exe = locked / portable_exe.name
    shutil.copy2(portable_exe, locked_exe)
    user = os.environ["USERNAME"]
    subprocess.run(["icacls", str(locked), "/deny", f"{user}:(OI)(CI)(WD,AD)"], check=True, capture_output=True)
    try:
        code, data = probe(locked_exe, scratch / "p7-readonly.json", cwd=foreign, env=env)
        rec.check("portable.readonly_stops", code == 8 and data and data["result"] == "DATA_PATH_ERROR"
                  and not (locked / "Data").exists() and not bait.exists(), data and data.get("error"))
    finally:
        subprocess.run(["icacls", str(locked), "/remove:d", user], check=False, capture_output=True)

    rec.check("real_profile.unchanged", metadata_snapshot(real) == real_before, [str(p) for p in real])
    rec.check("real_registry.unchanged", registry_snapshot(qt_key) == registry_before, qt_key)
    failed = [c for c in rec.checks if not c["ok"]]
    print(f"host: {len(rec.checks) - len(failed)}/{len(rec.checks)} PASS")
    return 1 if failed else 0


# ----------------------------------------------------------------------------- fixture + sandbox
def fixture(args) -> int:
    """Second setup with a higher VERSION, test-only, from a copy of the onedir build."""
    build = Path(args.build).resolve()
    info = json.loads((build / "build-info.json").read_text(encoding="utf-8"))
    base = artifact_names.build_label(info["identity"], release=info["mode"] == "release", build_id=info.get("buildId"))
    major, minor, patch, _ = base.numeric
    version = f"{major}.{minor}.{patch + 1}"
    label = artifact_names.BuildLabel(version, base.mode, base.source_commit, base.build_id)
    out = Path(args.work).resolve() / "TESTFIXTURE-NICHT-AUSLIEFERN"
    if out.exists():
        raise SystemExit(f"fixture folder exists (never overwritten): {out}")
    onedir = out / "onedir"
    shutil.copytree(build / "onedir", onedir)
    (onedir / base.exe_name("app")).rename(onedir / label.exe_name("app"))
    setup = installer.build_setup(out, label, onedir, Path(args.makensis))
    (out / "README.txt").write_text(
        f"Testfixture für Update-/Downgrade-Prüfungen: Setup {label.text} aus einer Kopie des onedir-Builds "
        f"{base.text} mit umbenannter Haupt-EXE. Die EXE selbst meldet weiterhin {base.version}. "
        "Kein Lieferartefakt; die produktive VERSION wurde nicht geändert.\n", encoding="utf-8")
    print(setup)
    return 0


SANDBOX_COMMAND = (r"cmd.exe /c powershell.exe -NoProfile -ExecutionPolicy Bypass -File "
                   r"C:\QualIn\windows_sandbox_delivery_test.ps1 > C:\QualOut\powershell.log 2>&1")


def render_wsb(run_in: Path, run_out: Path) -> str:
    """Windows Sandbox configuration: no network, read-only input, XML-escaped values."""
    from xml.sax.saxutils import escape
    lines = ["<Configuration>"]
    lines += [f"  <{name}>Disable</{name}>" for name in ("Networking", "vGPU", "AudioInput", "VideoInput",
                                                       "ClipboardRedirection", "PrinterRedirection")]
    lines.append("  <MappedFolders>")
    for host, guest, readonly in ((run_in, r"C:\QualIn", "true"), (run_out, r"C:\QualOut", "false")):
        lines.append(f"    <MappedFolder><HostFolder>{escape(str(host))}</HostFolder>"
                     f"<SandboxFolder>{guest}</SandboxFolder><ReadOnly>{readonly}</ReadOnly></MappedFolder>")
    lines.append("  </MappedFolders>")
    lines.append(f"  <LogonCommand><Command>{escape(SANDBOX_COMMAND)}</Command></LogonCommand>")
    lines.append("</Configuration>")
    return "".join(line + "\n" for line in lines)


def sandbox(args) -> int:
    work = Path(args.work).resolve()
    build = Path(args.build).resolve()
    info = json.loads((build / "build-info.json").read_text(encoding="utf-8"))
    base = artifact_names.build_label(info["identity"], release=info["mode"] == "release", build_id=info.get("buildId"))
    fixture_dir = work / "TESTFIXTURE-NICHT-AUSLIEFERN"
    fixture_setup = next(fixture_dir.glob("VoiceSTT-Client-Setup-*.exe"))
    parsed = artifact_names.parse_exe_name(fixture_setup.name)
    v2 = artifact_names.BuildLabel(parsed["version"], base.mode, base.source_commit, base.build_id)
    run_in, run_out = work / "sandbox-in", work / "sandbox-out"
    for folder in (run_in, run_out):
        if folder.exists():
            raise SystemExit(f"sandbox folder exists (evidence is never overwritten): {folder}")
        folder.mkdir(parents=True)
    shutil.copy2(build / base.exe_name("setup"), run_in)
    shutil.copy2(build / base.exe_name("portable"), run_in)
    shutil.copy2(fixture_setup, run_in)
    shutil.copy2(SANDBOX_SCRIPT, run_in)

    def describe(label):
        major, minor, patch, _ = label.numeric
        return dict(label=label.text, setup=label.exe_name("setup"), app=label.exe_name("app"),
                    uninstall=label.exe_name("uninstall"), major=major, minor=minor, patch=patch)

    (run_in / "manifest.json").write_text(json.dumps(dict(v1=describe(base), v2=describe(v2),
                                                          portable=base.exe_name("portable")), indent=2),
                                          encoding="utf-8")
    wsb = render_wsb(run_in, run_out)
    config = work / "voice-stt-delivery.wsb"
    config.write_text(wsb, encoding="utf-8")
    subprocess.Popen(["WindowsSandbox.exe", str(config)])
    deadline = time.monotonic() + args.timeout
    while time.monotonic() < deadline and not (run_out / "done.json").is_file():
        time.sleep(5)
    if not (run_out / "done.json").is_file():
        print("sandbox: no done.json before timeout", file=sys.stderr)
        return 2
    results = json.loads((run_out / "results.json").read_text(encoding="utf-8-sig"))
    failed = [check for check in results["checks"] if not check["ok"]]
    for check in results["checks"]:
        print(("PASS " if check["ok"] else "FAIL ") + check["id"] + "  " + check["detail"])
    print(f"sandbox: {len(results['checks']) - len(failed)}/{len(results['checks'])} PASS")
    return 1 if failed else 0


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="mode", required=True)
    for name in ("host", "fixture", "sandbox"):
        item = sub.add_parser(name)
        item.add_argument("--build", required=True, help="dist/<label> folder of the build under test")
        item.add_argument("--work", required=True, help="evidence folder")
        if name == "host":
            item.add_argument("--swap-exe", help="another portable EXE for the EXE replacement case")
        if name == "fixture":
            item.add_argument("--makensis", required=True)
        if name == "sandbox":
            item.add_argument("--timeout", type=int, default=1800)
    args = parser.parse_args(argv)
    return {"host": host, "fixture": fixture, "sandbox": sandbox}[args.mode](args)


if __name__ == "__main__":
    raise SystemExit(main())
