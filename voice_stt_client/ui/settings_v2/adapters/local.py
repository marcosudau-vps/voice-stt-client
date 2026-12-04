"""Local AppConfig fields through the existing local apply path.

Authority: the Qt-owned ``AppConfig`` of the application. A write builds one
full candidate from the *current* configuration (``settings_metadata
.build_candidate``), hands it to the established ``on_apply`` callback
(``V2DesktopApplication._apply_settings`` via the host port) and reports
APPLIED only after the confirmed ``complete_apply`` equivalent. Fields with
ApplyPolicy ``app_restart`` stay PENDING: the running process keeps its
startup value until restart.
"""
from __future__ import annotations

from typing import Any, Callable, Mapping, Optional

from dynamic_settings_widget import UNSET, AdapterDescription, KeyMeta, Option, WriteResult, WriteStatus

from voice_stt_client.core.settings_integration.host_port import LocalApplyOutcome
from voice_stt_client.core.settings_integration.inventory import local_definitions
from voice_stt_client.core.settings_integration.outcomes import message
from voice_stt_client.core.settings_integration.values import (
    AUDIO_SYSTEM_DEFAULT, from_audio_choice, to_audio_choice,
)
from voice_stt_client.core.settings_metadata import ApplyPolicy, build_candidate, get_config_value

from ..catalog import EFFECT_TEXT
from .base import PageAdapter, rejected

STATUS_KEY = "status"


def config_value(config, path: str) -> Any:
    value = get_config_value(config, path)
    return to_audio_choice(value) if path == "audio.device" else value


def stored_value(path: str, value: Any) -> Any:
    return from_audio_choice(value) if path == "audio.device" else value


class LocalAdapter(PageAdapter):
    def __init__(self, coordinator, host, datatypes: Mapping[str, str], *,
                 optional: frozenset = frozenset(),
                 on_config_applied: Optional[Callable[[Any], None]] = None):
        super().__init__("local", coordinator)
        self.host = host
        self.definitions = {d.path: d for d in local_definitions() if d.path in datatypes}
        self.datatypes = dict(datatypes)
        # Paths whose AppConfig default is None ("not set"): the catalog marks
        # them optional, the adapter confirms it (DSW intersects both).
        self.optional = frozenset(optional)
        self.on_config_applied = on_config_applied
        self._startup = None
        self._devices: tuple[Option, ...] = (Option(AUDIO_SYSTEM_DEFAULT, "Systemstandard"),)
        self._status = ""

    # -- GUI thread --------------------------------------------------------------
    def refresh(self, config, *, emit: bool = True) -> None:
        if self._startup is None:
            self._startup = config
        reports = []
        for path, definition in self.definitions.items():
            current = config_value(config, path)
            if definition.apply_policy is ApplyPolicy.APP_RESTART:
                startup = config_value(self._startup, path)
                pending = startup != current
                reports.append(self.make_report(
                    path, effective=startup, requested=current if pending else UNSET,
                    effective_from=EFFECT_TEXT[ApplyPolicy.APP_RESTART] if pending else "",
                    message_text="Gespeichert; wirksam nach Neustart der Anwendung." if pending else ""))
            else:
                reports.append(self.make_report(path, effective=current))
        reports.append(self.make_report(STATUS_KEY, effective=self._status or "Keine offene lokale Übernahme."))
        self.publish(reports, emit=emit)

    def set_status(self, text: str) -> None:
        self._status = text
        self.publish([self.make_report(STATUS_KEY, effective=text)])

    def set_audio_devices(self, devices) -> None:
        options = [Option(AUDIO_SYSTEM_DEFAULT, "Systemstandard")]
        for device in devices:
            try:
                options.append(Option(str(int(device["index"])), str(device["name"])))
            except (KeyError, TypeError, ValueError):
                continue
        with self.lock:
            # A configured device that is not listed stays selectable (marked).
            current = self.current("audio.device")
            value = current.effective if current is not None else UNSET
            if isinstance(value, str) and not any(o.value == value for o in options):
                options.append(Option(value, f"Gerät {value} (nicht gefunden)", available=False,
                                      unavailable_reason="Derzeit nicht angeschlossen"))
            self._devices = tuple(options)
        from dynamic_settings_widget import ChoicesChanged
        self.emit(ChoicesChanged("audio_devices"))

    # -- worker threads ------------------------------------------------------------
    def describe(self):
        keys = {path: KeyMeta(self.datatypes[path], definition.label, definition.description, writable=True,
                              effect=EFFECT_TEXT[definition.apply_policy],
                              constraints={"optional": True} if path in self.optional else {})
                for path, definition in self.definitions.items()}
        keys[STATUS_KEY] = KeyMeta("string", "Status", writable=False)
        return AdapterDescription(keys=keys, complete=True)

    def choices(self, list_name):
        if list_name != "audio_devices":
            return super().choices(list_name)
        with self.lock:
            return list(self._devices)

    def write(self, changes):
        unknown = [c for c in changes if c.key not in self.definitions]
        if unknown:
            return rejected(changes, message("unsupported_key"))
        conflicts = self.check_revisions(changes)
        if conflicts:
            return [WriteResult(c.key, WriteStatus.CONFLICT if c.key in conflicts else WriteStatus.REJECTED,
                                message("stale_revision") if c.key in conflicts
                                else "Zusammen mit einem Konflikt eingereicht – nichts übernommen.",
                                self.current(c.key)) for c in changes]
        try:
            values = {c.key: stored_value(c.key, c.value) for c in changes}
        except ValueError:
            return rejected(changes, message("invalid_value"))
        keys = [c.key for c in changes]
        return self.submit("local.apply", keys, lambda completion: self._start_apply(completion, values, tuple(changes)))

    # -- GUI thread (job) -------------------------------------------------------------
    def _start_apply(self, completion, values: dict, changes) -> None:
        keys = list(values)
        config = self.host.current_config()
        self.refresh(config)
        conflicts = self.check_revisions(changes)
        if conflicts:
            completion.resolve([WriteResult(key, WriteStatus.CONFLICT if key in conflicts else WriteStatus.REJECTED,
                                            message("stale_revision"), self.current(key)) for key in keys])
            return
        changed = {path: value for path, value in values.items() if get_config_value(config, path) != value}
        if not changed:
            completion.resolve(self._results(keys, config))
            return
        try:
            candidate = build_candidate(config, changed)
        except (TypeError, ValueError, KeyError):
            completion.resolve([WriteResult(k, WriteStatus.REJECTED, "Ungültige Einstellung: "
                                            + self.definitions[k].label, self.current(k)) for k in keys])
            return
        policies = frozenset(self.definitions[path].apply_policy for path in changed)

        def done(outcome: LocalApplyOutcome) -> None:
            config_now = outcome.config if outcome.success and outcome.config is not None else self.host.current_config()
            self.refresh(config_now)
            if self.on_config_applied is not None:
                self.on_config_applied(config_now)
            if outcome.success:
                self.set_status("Lokale Einstellungen übernommen.")
                results = self._results(keys, config_now)
                if outcome.status == "applied_led_restart_failed":
                    text = message(outcome.status)
                    self.set_status(text)
                    results = [WriteResult(r.key, WriteStatus.PENDING, text, r.report)
                               if r.key.startswith("led.") else r for r in results]
                completion.resolve(results)
            else:
                unknown = outcome.status == "outcome_unknown"
                text = message(outcome.status) + (f" {outcome.message}" if outcome.message else "")
                self.set_status(text)
                completion.resolve([WriteResult(k, WriteStatus.UNKNOWN if unknown else WriteStatus.REJECTED, text, self.current(k)) for k in keys])

        self.set_status("Lokale Einstellungen werden geprüft und angewendet …")
        if not self.host.apply_local(candidate, policies, done):
            reason = self.host.last_apply_error() or message("core_unavailable")
            self.set_status(reason)
            completion.resolve([WriteResult(k, WriteStatus.FAILED, reason, self.current(k)) for k in keys])

    def _results(self, keys, config) -> list:
        results = []
        for key in keys:
            report = self.current(key)
            pending = report is not None and report.requested is not UNSET
            results.append(WriteResult(key, WriteStatus.PENDING if pending else WriteStatus.APPLIED,
                                       report.effective_from if pending else "Übernommen.", report))
        return results
