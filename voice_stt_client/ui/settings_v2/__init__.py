"""Productive settings component (AP-04C_02A) on Dynamic Settings Widget 1.2.0.

Public entry point for the composition root::

    from voice_stt_client.ui.settings_v2 import V2ApplicationHostPort, create_settings_page

    host = V2ApplicationHostPort(app)
    page = create_settings_page(host, parent=main_window)
    page.logs_requested.connect(main_window.show_log_page)   # host navigation
    page.activate()      # when the settings tab becomes visible
    page.deactivate()    # when another tab is shown (drafts are kept)
    if page.request_close():
        page.shutdown()  # on application exit

Layers: ``resources/`` (catalog bindings + layout JSON), ``catalog`` (domain
catalog from the real metadata), ``adapters`` (one per authority),
``editors`` (page widgets), ``page`` (lifecycle/composition), ``app_host``
(host port over the existing application).
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from voice_stt_client.core.settings_integration.host_port import (
    HostCapabilities, LocalApplyOutcome, MicrophoneTestOutcome, SettingsHostPort,
)


def create_settings_page(host: SettingsHostPort, parent=None, *, decision_provider: Optional[Callable] = None,
                         configurator_factory: Optional[Callable[[Any], Any]] = None,
                         confirm: Optional[Callable[[str], bool]] = None):
    """Build the settings page widget (``QWidget``) for ``host``; not yet active."""
    from .page import SettingsPage
    return SettingsPage(host, parent, decision_provider=decision_provider,
                        configurator_factory=configurator_factory, confirm=confirm)


def __getattr__(name: str):
    if name == "V2ApplicationHostPort":
        from .app_host import V2ApplicationHostPort
        return V2ApplicationHostPort
    if name == "SettingsPage":
        from .page import SettingsPage
        return SettingsPage
    raise AttributeError(name)


__all__ = ["HostCapabilities", "LocalApplyOutcome", "MicrophoneTestOutcome", "SettingsHostPort",
           "V2ApplicationHostPort", "SettingsPage", "create_settings_page"]
