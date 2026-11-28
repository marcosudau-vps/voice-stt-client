"""Qt- and DSW-free building blocks of the productive V2 settings page.

AP-04C_02A. Nothing in this package imports the Qt bindings or the DSW library: the
inventory of real setting sources, exact value conversion, the mapping of the
client's safe error codes to write outcomes, the serialized request
coordinator, the shared feedback candidate and the host-port contract are pure
Python and testable without a GUI. The DSW-facing page lives in
``voice_stt_client.ui.settings_v2``.
"""
