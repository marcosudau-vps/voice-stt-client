"""Inventory of every real setting/action source the settings page must cover.

The inventory is *derived* from the client's actual authorities -- the local
``SettingDefinition`` tuples, ``ControlConfig``, ``V2Profile`` trigger flags,
the existing V2 page bindings and the feedback event catalogue of AP-04B.
Config-capable servers supply the live definitions, operations and values.

``check_bindings`` compares an explicit binding resource (the page's
``catalog_bindings.json``) with this inventory, so a field can neither be lost
silently nor be bound to a source that does not exist.
"""
from __future__ import annotations

from dataclasses import dataclass, fields
from typing import Iterable, Mapping

from voice_stt_client.core.logging_settings_metadata import ALL_SETTING_DEFINITIONS
from voice_stt_client.core.model_admin import LIFECYCLE_FIELDS
from voice_stt_client.core.settings_metadata import SettingDefinition, SettingType
from voice_stt_client.core.settings_service import (
    NA_KEYS, SERVER_DEFAULT_KEYS, SESSION_KEYS, SUPPRESSION_KEYS, UNSUPPORTED_SESSION,
)
from voice_stt_client.core.v2_controls import ControlConfig
from voice_stt_client.core.v2_overlay_config import OVERLAY_PREFERENCES

# Prefixes the V2 local dialog never shows (``SettingsDialog(v2_local=True)``):
# their authority moved to the V2 profile/session/server or they are V1 paths
# that must not be revived.
V1_ONLY_PREFIXES = ("session.", "dictation_window.", "hotkey.", "server.", "overlay.")

_OVERLAY_CHOICES = {
    "right": "Rechts", "left": "Links", "continuous": "Fortlaufend", "segments": "Segmentweise",
    "current": "Nur aktuelles Segment", "full": "Vollständig", "reduced": "Reduziert",
    "off": "Aus", "auto": "System", "light": "Hell", "dark": "Dunkel",
}
_OVERLAY_TYPES = {
    "int": SettingType.INTEGER, "float": SettingType.FLOAT, "bool": SettingType.BOOLEAN,
    "choice": SettingType.CHOICE, "color?": SettingType.STRING, "str": SettingType.STRING,
}
OVERLAY_DEFINITIONS = (
    SettingDefinition("v2_overlay.visible", "Overlay anzeigen", "Sichtbarkeit des Statuskreises.",
                      SettingType.BOOLEAN, "Erscheinungsbild", "Overlay", 0),
    SettingDefinition("v2_overlay.show_realtime_text", "Vorläufigen Text anzeigen",
                      "Bestätigte Transkripte bleiben auch ohne vorläufigen Text sichtbar.",
                      SettingType.BOOLEAN, "Erscheinungsbild", "Overlay", 1),
    *(SettingDefinition(
        f"v2_overlay.appearance.{name}", spec.label, spec.description, _OVERLAY_TYPES[spec.kind],
        "Erscheinungsbild", "Overlay", order + 2, minimum=spec.minimum, maximum=spec.maximum,
        step={"int": 1, "float": 0.01}.get(spec.kind), unit=spec.unit or None,
        options=tuple((_OVERLAY_CHOICES[value], value) for value in spec.choices),
    ) for order, (name, spec) in enumerate(OVERLAY_PREFERENCES.items())),
)

# Local definitions whose authority is the shared feedback candidate (S04):
# the sound part of FeedbackConfig. Edited together with event sounds and LED
# rules, applied through the same local apply path.
FEEDBACK_LOCAL_PATHS = (
    "feedback.sounds_enabled", "feedback.wake_word_sound", "feedback.start_sound",
    "feedback.stop_sound", "feedback.complete_sound", "feedback.cancel_sound",
    "feedback.warning_sound", "feedback.error_sound", "feedback.timeout_tick_sound",
)

PROFILE_FLAGS = ("manual", "wake_word")

# Actions of the previous V2 dialog composition (V2SettingsDialog + local
# SettingsDialog(v2_local=True)) and the AP-04A server-switch port.
LEGACY_ACTIONS = {
    "load": "V2SettingsDialog: Serverwerte und Katalog neu laden",
    "verify": "V2SettingsDialog: Admin-Key prüfen",
    "load_credential": "V2SettingsDialog: Gespeicherten Key laden",
    "delete_credential": "V2SettingsDialog: Gespeicherten Key löschen",
    "patch_server": "V2SettingsDialog: Serverdefaults ändern",
    "apply_profile": "V2SettingsDialog: Trigger und Sessionwünsche übernehmen",
    "profile_repair": "V2SettingsDialog: Migrationskorrektur bestätigen",
    "local_apply": "SettingsDialog: Übernehmen (lokale Einstellungen)",
    "history_refresh": "SettingsDialog/Verlauf: Aktualisieren",
    "history_reinsert": "SettingsDialog/Verlauf: Erneut einfügen",
    "history_delete": "SettingsDialog/Verlauf: Eintrag löschen",
    "history_clear": "SettingsDialog/Verlauf: Alles löschen",
    "microphone_test": "SettingsDialog/Geräte: Mikrofon 3 Sekunden testen",
    "audio_devices": "V2DesktopApplication: dynamische Audiogeräteliste",
    "led_reconnect": "SettingsDialog/Geräte: ReSpeaker neu verbinden",
    "show_logs": "SettingsDialog/Logging: Logs anzeigen",
    "open_sounds_folder": "AP-FINAL-CONNECTION-R03: Soundordner öffnen",
    "clear_diagnostics": "SettingsDialog/Logging: Diagnosehistorie löschen",
    "reconnect_server": "V2DesktopApplication.reconnect_server",
    "test_server_candidate": "AP-04A V2CoreBridge.test_server_candidate",
    "switch_server": "AP-04A V2CoreBridge.switch_server",
}

# AP-FINAL-DELIVERY: separate admin model operations (core/model_admin.py),
# not keys of the 15-key server settings PATCH.
MODEL_SELECTION_REFS = ("models.final", "models.realtime_shared", "models.realtime")
MODEL_LIFECYCLE_REFS = tuple(f"models.lifecycle.{name}" for name in LIFECYCLE_FIELDS)
MODEL_ACTIONS = {
    "models_read": "Admin: GET /api/models (Katalog, aktive Lanes, Lifecycle, Verwaltung)",
    "models_load": "Admin: POST /api/models/load nach Bestätigung",
    "models_unload": "Admin: POST /api/models/unload nach Bestätigung (409 bei Busy)",
}
# Inventoried admin facets outside this package (no client write, decision later).
OUT_OF_SCOPE_ADMIN = (
    "Kroko-Lizenz (POST /api/kroko/license/refresh, Lizenz-Key in Engine-Optionen)",
    "Generische Serverlimits/Konfiguration (PATCH /api/config)",
    "Logging-/Event-Ausweitung",
    "Sprache (PUT /api/language) und Wake-Word-Serverkonfiguration (PUT /api/wake-word)",
    "Modellkatalog-Aktualisierung (POST /api/models/refresh)",
)


@dataclass(frozen=True)
class SourceItem:
    """One required source, independent of how the page presents it."""
    kind: str      # local | control | profile | session | admin | connection | feedback | action
    ref: str       # path, field or protocol key
    adapter: str   # local | profile | admin | connection | feedback | app
    authority: str
    writable: str  # human readable write rule (no value)


CONNECTION_DEFINITIONS = (
    # AP-FINAL-CONNECTION-R03 (WP8): the only local server.* preference; the
    # address itself changes through the connection widget's explicit apply.
    SettingDefinition(
        "server.connection_fallback", "Connection Fallback",
        "Nach wiederholten Fehlern einmalig weitere konfigurierte Adressen (Kommandozeile, Umgebung, "
        "gespeichert, mitgeliefert, Standard) testen. Nie unverschlüsselt statt wss, nie gespeichert.",
        SettingType.BOOLEAN, "Verbindung", "Verbindungsverhalten", 0),
)


def local_definitions() -> tuple[SettingDefinition, ...]:
    """Local DSW definitions for the V2 desktop composition."""
    return tuple(
        definition for definition in ALL_SETTING_DEFINITIONS
        if definition.show_in_dialog and not definition.path.startswith(V1_ONLY_PREFIXES)
    ) + OVERLAY_DEFINITIONS + CONNECTION_DEFINITIONS


def control_fields() -> tuple[str, ...]:
    return tuple(field.name for field in fields(ControlConfig))


def source_inventory() -> tuple[SourceItem, ...]:
    items: list[SourceItem] = []
    for definition in local_definitions():
        feedback = definition.path in FEEDBACK_LOCAL_PATHS
        items.append(SourceItem(
            "local", definition.path, "feedback" if feedback else "local",
            "AppConfig + SettingDefinition (core/settings_metadata.py)"
            if not definition.path.startswith("logging.observability.")
            else "AppConfig + LOGGING_SETTING_DEFINITIONS",
            f"lokal, ApplyPolicy {definition.apply_policy.value}"))
    for name in control_fields():
        items.append(SourceItem("control", name, "profile", "V2Profile.controls / ControlConfig",
                                "Profilkandidat über SettingsUISession.apply_profile"))
    for name in PROFILE_FLAGS:
        items.append(SourceItem("profile", name, "profile", "V2Profile",
                                "Profilkandidat über SettingsUISession.apply_profile"))
    for key in SESSION_KEYS:
        if key in NA_KEYS:
            rule = "Profilwunsch (desired_settings), Apply und Bestätigung nach Session-Schema"
        elif key in UNSUPPORTED_SESSION:
            rule = "nur lesbar (nicht einzeln startbar, Serverdefault)"
        elif key in SUPPRESSION_KEYS:
            rule = "nur lesbar (Laufzeitautorität trigger_suppression.set)"
        else:
            rule = "Profilwunsch (wake_word_ids), Config-Apply oder Hello nach Bindung und Policy"
        items.append(SourceItem("session", key, "profile", "Serverschema + SettingsReport", rule))
    items.append(SourceItem(
        "session", "recorder.language", "profile", "Serverschema + SettingsReport",
        "Profilwunsch (desired_settings), Session-Setup über Hello bei nächster Verbindung"))
    for key in SERVER_DEFAULT_KEYS:
        items.append(SourceItem("admin", key, "admin", "Serverfacette von Schema und INFO",
                                "Admin: bestätigte Freigabe und Config-Schreibrechte"))
    for key in MODEL_SELECTION_REFS:
        items.append(SourceItem("admin_model", key, "admin", "GET/PUT /api/models/active + GET /api/models",
                                "Admin: models_switch nach Bestätigung, Readback"))
    for key in MODEL_LIFECYCLE_REFS:
        items.append(SourceItem("admin_model", key, "admin", "GET/PUT /api/models/lifecycle",
                                "Admin: models_lifecycle nach Bestätigung, Readback"))
    items.append(SourceItem("connection", "server.url", "connection", "AppConfig.server.url + AP-04A",
                            "explizit: test_server_candidate / switch_server"))
    items.append(SourceItem("feedback", "feedback_mappings.events[*].sound", "feedback",
                            "FeedbackMappingConfig (AP-04B FeedbackSoundDraft)", "gemeinsamer Feedback-Kandidat"))
    items.append(SourceItem("feedback", "feedback_mappings.events[*].led", "feedback",
                            "FeedbackMappingConfig über LEFX FeedbackDocument", "gemeinsamer Feedback-Kandidat"))
    for name, origin in LEGACY_ACTIONS.items():
        items.append(SourceItem("action", name, "app", origin, "Aktion"))
    for name, origin in MODEL_ACTIONS.items():
        items.append(SourceItem("action", name, "admin", origin, "Admin-Aktion"))
    return tuple(items)


def required_refs() -> dict[str, set[str]]:
    result: dict[str, set[str]] = {}
    for item in source_inventory():
        result.setdefault(item.kind, set()).add(item.ref)
    return result


def binding_ref(entry: Mapping) -> tuple[str, str] | None:
    """(kind, ref) a binding entry claims, or None for page-only info entries."""
    source = entry.get("source")
    if not isinstance(source, Mapping):
        return None
    kind = source.get("kind")
    ref = source.get("ref")
    if not isinstance(kind, str) or not isinstance(ref, str):
        return None
    return kind, ref


def check_bindings(entries: Mapping[str, Mapping]) -> tuple[list[tuple[str, str]], list[str]]:
    """(missing source items, unknown/duplicate binding IDs) – both must be empty."""
    required = required_refs()
    seen: dict[tuple[str, str], str] = {}
    bad: list[str] = []
    for entry_id, entry in entries.items():
        claim = binding_ref(entry)
        if claim is None:
            continue
        kind, ref = claim
        if ref not in required.get(kind, set()) or claim in seen:
            bad.append(entry_id)
            continue
        seen[claim] = entry_id
    missing = sorted((kind, ref) for kind, refs in required.items() for ref in refs if (kind, ref) not in seen)
    return missing, bad


def bound_entry_ids(entries: Mapping[str, Mapping], kinds: Iterable[str]) -> dict[str, str]:
    """{source ref: entry id} for the given kinds."""
    wanted = set(kinds)
    return {claim[1]: entry_id for entry_id, entry in entries.items()
            if (claim := binding_ref(entry)) is not None and claim[0] in wanted}
