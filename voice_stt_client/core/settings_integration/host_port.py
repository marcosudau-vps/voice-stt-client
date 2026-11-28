"""Explicit host contract of the settings page (no Qt types in the signature).

The page never reaches into MainWindow, OverviewPage, LogPage or private
application state. Everything it needs from the running client is one
``SettingsHostPort`` object, injected by the composition root. All methods are
called on the GUI thread; every ``done`` callback is invoked on the GUI thread
exactly once (or never, if the method returned False).

``ui.settings_v2.app_host.V2ApplicationHostPort`` maps this contract onto the
existing V2DesktopApplication / V2CoreBridge behaviour; tests use fakes.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Optional, Protocol, Sequence, runtime_checkable


@dataclass(frozen=True)
class LocalApplyOutcome:
    """Actual result of the existing local apply transaction."""
    success: bool
    status: str               # applied | local_apply_failed | core_unavailable | refused | ...
    config: Any = None        # authoritative AppConfig after a successful apply
    message: str = ""


@dataclass(frozen=True)
class MicrophoneTestOutcome:
    ok: bool
    message: str
    rms: Optional[float] = None
    peak_percent: Optional[float] = None


@dataclass(frozen=True)
class HostCapabilities:
    """Which optional host connections are wired (honest, per composition)."""
    local_apply: bool = True
    history: bool = True
    audio_devices: bool = True
    microphone_test: bool = True
    led_reconnect: bool = True
    diagnostics_clear: bool = True
    diagnostics_status: bool = False     # result text of "Diagnosehistorie löschen"
    server_switch: bool = True
    missing: tuple[str, ...] = field(default=())


@runtime_checkable
class SettingsHostPort(Protocol):
    capabilities: HostCapabilities

    # -- authoritative local configuration (Qt-owned AppConfig) ----------
    def current_config(self) -> Any: ...
    def apply_local(self, candidate: Any, policies: frozenset, done: Callable[[LocalApplyOutcome], None]) -> bool: ...
    def last_apply_error(self) -> str: ...

    # -- one settings lease on the existing core loop ---------------------
    def settings_bridge(self, parent: Any = None) -> Any: ...   # V2SettingsBridge | None

    # -- AP-04A connection port -------------------------------------------
    def server_switch_context(self) -> Any: ...
    def test_server_candidate(self, base_url: str, route: str, done: Callable[[Any], None]) -> bool: ...
    def switch_server(self, base_url: str, route: str, *, context: Any, choice: Any, drain_choice: Any,
                      done: Callable[[Any], None]) -> bool: ...
    def reconnect_server(self, done: Callable[[Any], None]) -> bool: ...

    # -- devices / history / diagnostics ----------------------------------
    def request_audio_devices(self, done: Callable[[Sequence[dict]], None]) -> bool: ...
    def microphone_test(self, device: Optional[int], sample_rate: int,
                        done: Callable[[MicrophoneTestOutcome], None]) -> bool: ...
    def reconnect_led_device(self) -> bool: ...
    def request_history(self, limit: int, done: Callable[[Optional[Sequence[Any]]], None]) -> bool: ...
    def reinsert_history_entry(self, entry_id: str, done: Callable[[bool], None]) -> bool: ...
    def delete_history_entry(self, entry_id: str, done: Callable[[bool], None]) -> bool: ...
    def clear_history(self, done: Callable[[Optional[int]], None]) -> bool: ...
    def clear_diagnostics(self, done: Callable[[bool, str], None]) -> bool: ...
    def hotkey_suggestion(self, excluded: Sequence[str]) -> Optional[str]: ...
