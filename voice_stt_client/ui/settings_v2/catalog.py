"""Domain catalog of the settings page, built from the client's real metadata.

``resources/catalog_bindings.json`` names each stable ID, its adapter, its
binding key and the source it covers. Everything else is taken from the
existing authorities at load time -- never copied into a resource:

* local fields: ``SettingDefinition`` (label, description, type, limits,
  choices, ApplyPolicy) and the ``AppConfig`` default;
* controls: ``ControlConfig`` defaults and the existing hotkey labels;
* trigger flags: ``V2Profile`` defaults;
* server keys: only label and expected datatype here; limits, defaults and
  apply policy arrive at runtime from the server schema (adapter ``describe``).

The DSW catalog/layout loader validates the composition; any diagnostic error
makes ``load_settings_catalog`` fail closed.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from dynamic_settings_widget import LoadResult, Severity, TypeRegistry, default_registry, load_catalog_layout

from voice_stt_client.core.config import AppConfig
from voice_stt_client.core.settings_integration.inventory import check_bindings, local_definitions
from voice_stt_client.core.settings_integration.values import to_audio_choice
from voice_stt_client.core.settings_metadata import ApplyPolicy, SettingType, get_config_value
from voice_stt_client.core.v2_controls import ActiveAction, ControlConfig
from voice_stt_client.core.v2_profile import V2Profile
from voice_stt_client.ui.v2_settings_dialog import HOTKEY_LABELS, LABELS

RESOURCES = Path(__file__).with_name("resources")
BINDINGS_PATH = RESOURCES / "catalog_bindings.json"
LAYOUT_PATH = RESOURCES / "layout.json"

_TYPES = {SettingType.BOOLEAN: "bool", SettingType.INTEGER: "int", SettingType.FLOAT: "float",
          SettingType.CHOICE: "choice", SettingType.STRING: "string"}
EFFECT_TEXT = {
    ApplyPolicy.IMMEDIATE: "sofort nach bestätigter Übernahme",
    ApplyPolicy.HOTKEY_REREGISTER: "nach erneuter Hotkey-Registrierung",
    ApplyPolicy.AUDIO_RESTART: "nach Neustart der Audioaufnahme",
    ApplyPolicy.SESSION_RECONNECT: "nach neuem Verbindungsaufbau",
    ApplyPolicy.APP_RESTART: "nach Neustart der Anwendung",
}
ACTION_LABELS = {ActiveAction.REFRESH: "Aufnahme auffrischen", ActiveAction.FINISH: "Eingabe fertigstellen",
                 ActiveAction.CANCEL: "Diktat abbrechen", ActiveAction.NONE: "Keine Aktion"}
CONTROL_LABELS = {**HOTKEY_LABELS, "primary_action": "Aktion des primären Hotkeys im Diktat",
                  "secondary_action": "Aktion des sekundären Hotkeys im Diktat",
                  "enabled": "Diktat-Hotkeys aktiv"}
CUSTOM_WIDGETS = {"event_sounds": {"string"}, "lefx_rules": {"string"}, "client_hotkey": {"hotkey"},
                  "server_slider_spin": {"int", "float"}}
CUSTOM_ELEMENTS = ("history_table", "connection_status")


class CatalogError(RuntimeError):
    """The page definition is inconsistent; the page must not be shown."""


@dataclass(frozen=True)
class SettingsCatalog:
    bindings: Mapping[str, Mapping]
    catalog: dict
    loaded: LoadResult

    @property
    def tree(self):
        return self.loaded.tree

    def entry_id(self, adapter: str, key: str) -> Optional[str]:
        for entry_id, entry in self.bindings["entries"].items():
            if entry.get("adapter") == adapter and entry.get("key") == key:
                return entry_id
        return None

    def keys(self, adapter: str) -> tuple[str, ...]:
        return tuple(entry["key"] for entry in self.bindings["entries"].values()
                     if entry.get("type") == "setting" and entry.get("adapter") == adapter)


def read_bindings(path: Path = BINDINGS_PATH) -> dict:
    with open(path, encoding="utf-8") as handle:
        bindings = json.load(handle)
    if bindings.get("format") != "voice-stt-settings-bindings" or bindings.get("version") != 1:
        raise CatalogError("Unbekanntes Bindungsformat")
    missing, bad = check_bindings({**bindings["entries"], **bindings.get("implicit", {})})
    if missing or bad:
        raise CatalogError(f"Bindungen unvollständig: fehlend={missing} ungültig={bad}")
    return bindings


def _default(value: Any) -> Any:
    return None if value == "" else value


def _local_fact(entry: Mapping, definition) -> dict:
    defaults = AppConfig()
    datatype = entry.get("datatype") or _TYPES[definition.setting_type]
    fact = {"type": "setting", "datatype": datatype, "label": definition.label,
            "description": definition.description, "effect": EFFECT_TEXT[definition.apply_policy]}
    for name, source in (("min", "minimum"), ("max", "maximum"), ("step", "step"), ("unit", "unit")):
        value = getattr(definition, source)
        if value is not None:
            fact[name] = value
    if definition.options and datatype == "choice":
        fact["choices"] = [{"value": value, "label": label} for label, value in definition.options]
    if "choices_from" in entry:
        fact["choices_from"] = entry["choices_from"]
    default = get_config_value(defaults, definition.path)
    if definition.path == "audio.device":
        default = to_audio_choice(default)
    if default is None:
        fact["optional"] = True
    fact["default"] = default
    return fact


def _control_fact(name: str) -> dict:
    defaults = ControlConfig()
    value = getattr(defaults, name)
    fact = {"type": "setting", "label": CONTROL_LABELS[name], "description": "",
            "effect": "nach Speichern und Registrierung im Profil"}
    if name.endswith("_key"):
        fact.update(datatype="hotkey", optional=True, default=_default(value),
                    description="Leer = kein Hotkey. Wird beim Übernehmen registriert; bei Konflikt bleibt der "
                                "bisherige Hotkey aktiv.")
    elif name.endswith("_action"):
        fact.update(datatype="choice", default=str(value),
                    choices=[{"value": action.value, "label": ACTION_LABELS[action]} for action in ActiveAction])
    else:
        fact.update(datatype="bool", default=value)
    return fact


def build_catalog(bindings: Mapping) -> dict:
    definitions = {definition.path: definition for definition in local_definitions()}
    profile_defaults = V2Profile()
    entries: dict[str, dict] = {}
    for entry_id, entry in bindings["entries"].items():
        kind = entry["type"]
        if kind == "action":
            fact = {"type": "action", "label": entry["label"], "action": dict(entry["action"])}
            if "confirm" in entry:
                fact["confirm"] = entry["confirm"]
            entries[entry_id] = fact
            continue
        if kind == "info":
            entries[entry_id] = {key: value for key, value in entry.items() if key in ("type", "label", "text", "source")}
            continue
        source = entry.get("source", {})
        ref, source_kind = source.get("ref"), source.get("kind")
        if source_kind == "local":
            fact = _local_fact(entry, definitions[ref])
        elif source_kind == "control":
            fact = _control_fact(ref)
        elif source_kind == "profile":
            fact = {"type": "setting", "datatype": "bool", "label": entry["label"],
                    "default": getattr(profile_defaults, ref),
                    "description": "Wird im Profil gespeichert; eine geänderte Triggerauswahl wirkt mit der "
                                   "nächsten Verbindung (offene Diktate nur nach ausdrücklicher Entscheidung).",
                    "effect": "nächste Verbindung"}
        elif source_kind in ("session", "admin"):
            fact = {"type": "setting", "datatype": entry["datatype"], "label": LABELS.get(ref, ref),
                    "description": ""}
            if entry["datatype"] == "multi_choice":
                fact["default"] = []
        else:
            fact = {"type": "setting", "datatype": entry["datatype"], "label": entry["label"],
                    "description": entry.get("description", "")}
            if source_kind == "connection":
                url = AppConfig().server.url
                fact["default"] = split_server_url(url)
        for name in ("choices_from", "permission", "apply", "actions", "options"):
            if name in entry:
                fact[name] = entry[name]
        if source_kind not in ("local", "control"):
            for name in ("label", "description"):
                if name in entry:
                    fact[name] = entry[name]
        fact["bind"] = {"adapter": entry["adapter"], "key": entry["key"]}
        entries[entry_id] = fact
    return {"format": "dynamic-settings-catalog", "version": 1, "adapters": dict(bindings["adapters"]),
            "default_adapter": bindings["default_adapter"], "entries": entries}


def split_server_url(url: str) -> dict:
    """``wss://host:port/ws/v2`` -> ServerConnectionEditor value (no request)."""
    from urllib.parse import urlsplit
    from voice_stt_client.core.server_metadata import display_endpoint
    safe = display_endpoint(url, configured=True)
    if safe is None:
        return {"address": "", "endpoint": "/ws/v2"}
    parts = urlsplit(safe)
    return {"address": f"{parts.scheme}://{parts.netloc}", "endpoint": parts.path}


def register_types(registry: TypeRegistry, *, widget_factory: Callable[[str, Any], Any] | None = None,
                   element_factory: Callable[[str, Any], Any] | None = None) -> TypeRegistry:
    """Register the page's own editor/element types (factories receive the DSW BuildContext)."""
    for name, datatypes in CUSTOM_WIDGETS.items():
        factory = (lambda context, n=name: widget_factory(n, context)) if widget_factory else (lambda context: None)
        registry.register_widget(name, factory, datatypes=datatypes, options=None)
    for name in CUSTOM_ELEMENTS:
        builder = (lambda context, n=name: element_factory(n, context)) if element_factory else (lambda context: None)
        registry.register_element(name, builder, options=None)
    return registry


def load_settings_catalog(registry: TypeRegistry | None = None, *, bindings_path: Path = BINDINGS_PATH,
                          layout_path: Path = LAYOUT_PATH) -> SettingsCatalog:
    bindings = read_bindings(bindings_path)
    registry = registry if registry is not None else register_types(default_registry())
    alternatives = {entry_id: alternative for entry_id, entry in bindings["entries"].items()
                    if (alternative := entry.get("editor_when_available"))
                    and alternative["widget"] in registry.widgets}
    layout = layout_path
    if alternatives:
        with open(layout_path, encoding="utf-8") as handle:
            layout = json.load(handle)

        def place_editors(node):
            if alternative := alternatives.get(node.get("ref")):
                node["widget"] = alternative["widget"]
            for child in node.get("children", ()):
                place_editors(child)

        place_editors(layout["root"])
        for entry_id, alternative in alternatives.items():
            bindings["entries"][entry_id]["datatype"] = alternative["datatype"]
    catalog = build_catalog(bindings)
    loaded = load_catalog_layout(catalog, layout, registry=registry, use_env=False)
    errors = [d for d in loaded.diagnostics if d.severity is Severity.ERROR]
    if errors or loaded.tree is None:
        raise CatalogError("; ".join(f"{d.code}: {d.message} ({d.location})" for d in errors[:8]))
    return SettingsCatalog(bindings, catalog, loaded)


__all__ = ["CatalogError", "SettingsCatalog", "build_catalog", "load_settings_catalog", "read_bindings",
           "register_types", "split_server_url"]
