"""Client settings vocabulary shared by local and remote authorities."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum, StrEnum, auto
import math
import re
from typing import Any, Mapping


class Missing(Enum):
    # Keep an identity sentinel distinct from all valid values, including null.
    UNSET = auto()


UNSET = Missing.UNSET


class Facet(StrEnum):
    LOCAL = "local"
    SERVER = "server"
    SESSION = "session"


class Operation(StrEnum):
    GET = "get"
    INFO = "info"
    SCHEMA = "schema"
    CATEGORIES = "categories"
    SET = "set"
    UPDATE = "update"
    REMOVE = "remove"
    RESET = "reset"
    DELETE = "delete"
    BATCH = "batch"
    UNDO = "undo"
    REFRESH = "refresh"


READS = frozenset({Operation.GET, Operation.INFO, Operation.SCHEMA})
VALUE_OPERATIONS = frozenset({Operation.SET, Operation.UPDATE, Operation.REMOVE})
WRITES = VALUE_OPERATIONS | {Operation.RESET, Operation.DELETE}
ACTIONS = frozenset({Operation.UNDO, Operation.REFRESH})
ADDRESS_PATTERN = re.compile(r"[a-zA-Z0-9_]+(?:\.[a-zA-Z0-9_]+)*(?:\[[a-zA-Z0-9._:-]{1,180}\])?\Z")


class ValueType(StrEnum):
    INT = "int"
    FLOAT = "float"
    BOOL = "bool"
    STRING = "string"
    STRING_LIST = "string_list"
    INT_LIST = "int_list"
    FLOAT_LIST = "float_list"
    STRING_MAP = "string_map"
    OBJECT = "object"
    OBJECT_LIST = "object_list"


LIST_ITEMS = {
    ValueType.STRING_LIST: ValueType.STRING,
    ValueType.INT_LIST: ValueType.INT,
    ValueType.FLOAT_LIST: ValueType.FLOAT,
    ValueType.OBJECT_LIST: ValueType.OBJECT,
}
SCALARS = frozenset({ValueType.INT, ValueType.FLOAT, ValueType.BOOL, ValueType.STRING})


def has_type(value: Any, kind: ValueType, *, nullable=False, constraints=None) -> bool:
    constraints = constraints or {}
    if value is None:
        return nullable
    if kind == ValueType.FLOAT:
        return type(value) is int or (type(value) is float and math.isfinite(value))
    if kind == ValueType.INT:
        return type(value) is int
    if kind == ValueType.BOOL:
        return type(value) is bool
    if kind == ValueType.STRING:
        return type(value) is str
    if kind in LIST_ITEMS:
        return isinstance(value, list) and all(
            has_type(item, LIST_ITEMS[kind], constraints=constraints.get("items")) for item in value)
    if kind == ValueType.STRING_MAP:
        return isinstance(value, dict) and all(type(k) is str and type(v) is str for k, v in value.items())
    if kind != ValueType.OBJECT or not isinstance(value, dict):
        return False
    properties = constraints.get("properties")
    if properties is None:
        return json_value(value)
    try:
        return value.keys() == properties.keys() and all(
            has_type(value[key], ValueType(shape["type"]), nullable=shape.get("nullable", False),
                     constraints=shape.get("constraints")) for key, shape in properties.items())
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def json_value(value: Any) -> bool:
    if value is None or type(value) in (str, bool, int):
        return True
    if type(value) is float:
        return math.isfinite(value)
    if isinstance(value, list):
        return all(json_value(item) for item in value)
    return isinstance(value, dict) and all(type(k) is str and json_value(v) for k, v in value.items())


def valid_revision(value: Any) -> bool:
    return type(value) is int and value >= 0


@dataclass(frozen=True)
class SettingsContext:
    facet: Facet
    origin: str | None = None
    generation: int | None = None
    session_id: str | None = None
    channel: str = "local"
    # Prevent reuse after a stopped runtime replaces its HTTP transport, even
    # when the spelling of the origin and the generation have not changed.
    binding: object | None = field(default=None, repr=False)

    def __deepcopy__(self, _memo):
        return self

    @property
    def authority(self) -> str:
        return "local" if self.facet == Facet.LOCAL else "remote"


@dataclass(frozen=True)
class Address:
    context: SettingsContext
    id: str


@dataclass(frozen=True)
class Definition:
    address: Address
    type: ValueType
    description: str = ""
    constraints: Mapping[str, Any] = field(default_factory=dict)
    nullable: bool = False
    multiple: bool = False
    default: Any = field(default=UNSET, repr=False)
    sources: tuple[str, ...] = ()
    read_auth: str = "local"
    write_auth: str | None = None
    operations: frozenset[Operation] = READS
    apply_policy: str | None = None
    rules: tuple[str, ...] = ()
    secret: bool = False
    selector_pattern: str | None = None
    selector_syntax: str | None = None
    has_server_default: bool = False
    declared_scope: str | None = None
    setup_only: bool = False
    option_source: str | None = None
    label: str = ""
    writable: bool = True
    declared_auth: str | None = None

    def accepts(self, value: Any) -> bool:
        return has_type(value, self.type, nullable=self.nullable, constraints=self.constraints)

    def validation_error(self, value: Any) -> str | None:
        if not self.accepts(value):
            return "invalid_type"
        if value is None:
            return None
        limits = self.constraints
        if self.type in (ValueType.INT, ValueType.FLOAT) and (
                "min" in limits and value < limits["min"] or "max" in limits and value > limits["max"]):
            return "out_of_range"
        allowed = limits.get("allowedValues", limits.get("allowed"))
        if allowed is not None and value not in allowed:
            return "value_not_allowed"
        if self.type in LIST_ITEMS and len(value) < limits.get("minItems", 0):
            return "too_few_items"
        return None


def cross_field_errors(definitions, values):
    """Evaluate the declared lessThanKeys rule on one complete candidate."""
    for key, definition in definitions.items():
        left = values.get(key, UNSET)
        if type(left) not in (int, float):
            continue
        for other in definition.constraints.get("lessThanKeys", ()):
            right = values.get(other, UNSET)
            if type(right) in (int, float) and left >= right:
                yield key, other


@dataclass(frozen=True)
class ValueState:
    definition: Definition
    revision: int
    requested: Any = field(default=UNSET, repr=False)
    effective: Any = field(default=UNSET, repr=False)
    requested_source: str | None = None
    effective_source: str | None = None
    application_status: str = "unavailable"

    @property
    def available(self) -> bool:
        return self.effective is not UNSET


@dataclass(frozen=True)
class FieldError:
    field: str
    code: str
    message: str = field(default="", repr=False)


@dataclass(frozen=True)
class Change:
    address: Address
    operation: Operation
    value: Any = field(default=UNSET, repr=False)


@dataclass(frozen=True)
class Transaction:
    accepted: bool
    result: str
    revision: int
    changed_keys: tuple[str, ...] = ()
    errors: tuple[FieldError, ...] = ()
    requested: Mapping[str, Any] = field(default_factory=dict, repr=False)
    effective: Mapping[str, Any] = field(default_factory=dict, repr=False)
    apply_policies: Mapping[str, str] = field(default_factory=dict)
    requires_restart: bool = False
    unconfirmed: tuple[str, ...] = ()


@dataclass(frozen=True)
class Result:
    context: SettingsContext
    operation: Operation
    status: int
    code: str
    revision: int | None = None
    value: Any = field(default=UNSET, repr=False)
    errors: tuple[FieldError, ...] = ()
    transaction: Transaction | None = None
    results: Mapping[str, Result] = field(default_factory=dict)
    # Authoritative INFO read after a 409. It never authorizes a retry.
    readback: Result | None = field(default=None, repr=False)

    @property
    def success(self) -> bool:
        return 200 <= self.status < 300


def rejected(context: SettingsContext, operation: Operation, status: int, code: str,
             key: str = "request", *, revision: int | None = None) -> Result:
    return Result(context, operation, status, code, revision, errors=(FieldError(key, code),))
