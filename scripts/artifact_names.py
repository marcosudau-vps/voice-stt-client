"""The one naming function for every client EXE (AP-FINAL-DELIVERY §5).

Stdlib only: ``build.py``, ``release.py``, the release guard (which runs on a
bare Linux runner), the NSIS contract and the tests all import this module.

Schema (VERSION from the validated VERSION file only):

    VoiceSTT-Client-<VERSION><suffix>.exe            onedir main EXE
    VoiceSTT-Client-Setup-<VERSION><suffix>.exe      NSIS setup
    VoiceSTT-Client-Portable-<VERSION><suffix>.exe   onefile portable
    Uninstall-VoiceSTT-Client-<VERSION><suffix>.exe  uninstaller of that setup

``<suffix>`` is empty only in the qualified release mode (clean, exact 40-hex
client commit). Otherwise ``-dev-<7 hex>`` for a clean commit,
``-dev-<7 hex>-dirty-<UTC build id>`` for modified sources and
``-unknown-<UTC build id>`` without any Git identity: a dirty or unknown state
never claims a clean commit and never reuses another build's name.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

PRODUCT_STEM = "VoiceSTT-Client"
PRODUCT_NAME = "Voice STT Client"
# Existing verified project identity (previous PE CompanyName, GitHub owner).
PUBLISHER = "marcosudau-vps"
KINDS = {
    "app": PRODUCT_STEM,
    "setup": f"{PRODUCT_STEM}-Setup",
    "portable": f"{PRODUCT_STEM}-Portable",
    "uninstall": f"Uninstall-{PRODUCT_STEM}",
}
DESCRIPTIONS = {
    "app": "Voice STT Client",
    "setup": "Voice STT Client Setup",
    "portable": "Voice STT Client (Portable)",
    "uninstall": "Voice STT Client Deinstallation",
}
VERSION_PATTERN = re.compile(r"\d+\.\d+\.\d+")
COMMIT_PATTERN = re.compile(r"[0-9a-f]{40}")
BUILD_ID_PATTERN = re.compile(r"\d{8}T\d{6}Z")
SUFFIX_PATTERN = r"(?:-dev-[0-9a-f]{7}(?:-dirty-\d{8}T\d{6}Z)?|-unknown-\d{8}T\d{6}Z)?"
NAME_PATTERN = re.compile(
    r"(?P<kind>Uninstall-VoiceSTT-Client|VoiceSTT-Client-Setup|VoiceSTT-Client-Portable|VoiceSTT-Client)"
    r"-(?P<version>\d+\.\d+\.\d+)(?P<suffix>" + SUFFIX_PATTERN + r")\.exe")


class NamingError(ValueError):
    """The requested name would misrepresent the build identity."""


def utc_build_id(now: datetime | None = None) -> str:
    moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return moment.strftime("%Y%m%dT%H%M%SZ")


@dataclass(frozen=True)
class BuildLabel:
    version: str
    mode: str                 # release | dev | dirty | unknown
    source_commit: str        # 40 hex or "unknown"
    build_id: str | None      # UTC id for dirty/unknown

    @property
    def suffix(self) -> str:
        if self.mode == "release":
            return ""
        if self.mode == "dev":
            return f"-dev-{self.source_commit[:7]}"
        if self.mode == "dirty":
            return f"-dev-{self.source_commit[:7]}-dirty-{self.build_id}"
        return f"-unknown-{self.build_id}"

    @property
    def text(self) -> str:
        """``<VERSION>`` or ``<VERSION>-dev-<hash>[...]``: folder name and provenance text."""
        return self.version + self.suffix

    @property
    def numeric(self) -> tuple[int, int, int, int]:
        major, minor, patch = (int(part) for part in self.version.split("."))
        return major, minor, patch, 0

    def exe_name(self, kind: str) -> str:
        if kind not in KINDS:
            raise NamingError(f"unknown artifact kind: {kind!r}")
        return f"{KINDS[kind]}-{self.text}.exe"

    def provenance(self) -> str:
        if self.mode == "release":
            return f"Release {self.version} ({self.source_commit})"
        if self.mode == "dev":
            return f"Entwicklungsbuild {self.text} (Commit {self.source_commit})"
        if self.mode == "dirty":
            return (f"Entwicklungsbuild {self.text} (Basis {self.source_commit}, "
                    f"geänderte Quellen, Build {self.build_id})")
        return f"Entwicklungsbuild {self.text} (ohne Git-Identität, Build {self.build_id})"


def build_label(identity: dict, *, release: bool = False, build_id: str | None = None) -> BuildLabel:
    """Derive the label from ``setup.py identity()``; never from a guess or env."""
    version = identity.get("version")
    if not isinstance(version, str) or VERSION_PATTERN.fullmatch(version) is None:
        raise NamingError(f"invalid version: {version!r}")
    client = identity.get("clientCommit")
    source = identity.get("sourceCommit")
    dirty = identity.get("sourceDirty")
    clean = isinstance(client, str) and COMMIT_PATTERN.fullmatch(client) is not None and dirty is False
    if release:
        if not clean or client != source:
            raise NamingError("release names require a clean, exact client commit")
        return BuildLabel(version, "release", client, None)
    if clean:
        return BuildLabel(version, "dev", client, None)
    if build_id is None:
        build_id = utc_build_id()
    if BUILD_ID_PATTERN.fullmatch(build_id) is None:
        raise NamingError(f"invalid build id: {build_id!r}")
    if isinstance(source, str) and COMMIT_PATTERN.fullmatch(source) and dirty is True:
        return BuildLabel(version, "dirty", source, build_id)
    return BuildLabel(version, "unknown", "unknown", build_id)


def parse_exe_name(name: str) -> dict | None:
    match = NAME_PATTERN.fullmatch(name)
    if match is None:
        return None
    kind = next(key for key, stem in KINDS.items() if stem == match["kind"])
    return dict(kind=kind, version=match["version"], suffix=match["suffix"], release=match["suffix"] == "")


def output_dir(dist_root: Path, label: BuildLabel) -> Path:
    """One folder per build label; an existing folder is never reused."""
    return Path(dist_root) / label.text
