"""Manage hardware resources and metadata in a local data directory."""

import argparse
import fcntl
import json
import os
import re
import sys
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum
from itertools import groupby
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TypeVar
from uuid import UUID, uuid4

import yaml


class Revision(Enum):
    V1_0 = (1, 0)
    V1_1 = (1, 1)
    V1_2 = (1, 2)

    def __str__(self) -> str:
        major, minor = self.value
        return f"{major}.{minor}"


MIN_REVISION = Revision.V1_0
MAX_REVISION = Revision.V1_2


class Feature(Enum):
    BLUEPRINT_GET_BY_NAME = ("blueprint get-by-name", Revision.V1_2)
    TENANT_ID_IN_BIND = ("tenant_id in allocation bind", Revision.V1_1)

    def available_at(self, revision: Revision) -> bool:
        _, minimum = self.value
        return revision.value >= minimum.value


@dataclass(frozen=True)
class MalformedRevision:
    detail: str


@dataclass(frozen=True)
class UnsupportedRevision:
    value: str


@dataclass(frozen=True)
class RevisionTooLow:
    feature: Feature


@dataclass(frozen=True)
class VersionDiscovery:
    pass


def parse_revision(value: str) -> Revision | MalformedRevision | UnsupportedRevision:
    if value == "latest":
        return MAX_REVISION
    components = re.fullmatch(r"([0-9]+)\.([0-9]+)", value)
    if components is None:
        return MalformedRevision(f"Invalid revision {value!r}. Expected <major>.<minor> or latest.")
    major, minor = (component.lstrip("0") or "0" for component in components.groups())
    canonical = f"{major}.{minor}"
    return next(
        (revision for revision in Revision if str(revision) == canonical),
        UnsupportedRevision(value),
    )


@dataclass(frozen=True)
class Requirement:
    resource_type: str
    resource_count: int


@dataclass(frozen=True)
class ConstrainedRequirement(Requirement):
    capabilities: tuple[str, ...]


@dataclass(frozen=True)
class Definition:
    name: str
    requirement_sets: tuple[Requirement, ...]


@dataclass(frozen=True)
class Blueprint:
    uuid: UUID
    definition: Definition
    created_at: datetime


@dataclass(frozen=True)
class BlueprintName:
    value: str


@dataclass(frozen=True)
class AllocationRequest:
    blueprint_name: str


@dataclass(frozen=True)
class RequirementSetReference:
    blueprint_name: str
    requirement_set_index: int


@dataclass(frozen=True)
class Unassigned:
    pass


@dataclass(frozen=True)
class Assigned:
    identifier: str


@dataclass(frozen=True)
class NoTenant:
    pass


@dataclass(frozen=True)
class TenantId:
    value: str


@dataclass(frozen=True)
class Allocation:
    uuid: UUID
    source: RequirementSetReference
    binding_status: str
    assignment: Unassigned | Assigned
    created_at: datetime
    tenant: NoTenant | TenantId = NoTenant()


@dataclass(frozen=True)
class UnitDetails:
    category: str
    manufacturer: str
    host: str
    capacity: int
    capabilities: frozenset[str]


@dataclass(frozen=True)
class UnitReference:
    identifier: str


@dataclass(frozen=True)
class TopLevel:
    pass


@dataclass(frozen=True)
class UnitRequest:
    details: UnitDetails
    parent: TopLevel | UnitReference


class UnitStatus(Enum):
    ACTIVE = "active"
    INACTIVE = "inactive"


@dataclass(frozen=True)
class Unit:
    uuid: UUID
    details: UnitDetails
    status: UnitStatus
    parent: TopLevel | UnitReference
    module_uuids: tuple[UUID, ...]
    created_at: datetime

    @property
    def reserved_capacity(self) -> int:
        return self.details.capacity if self.status is UnitStatus.INACTIVE else 0


@dataclass(frozen=True)
class Invalid:
    violations: tuple[str, ...]


@dataclass(frozen=True)
class FirmwareImage:
    uuid: UUID


@dataclass(frozen=True)
class NoFirmware:
    pass


@dataclass(frozen=True)
class ModuleRequest:
    unit: UnitReference
    component_type: str
    firmware: FirmwareImage | NoFirmware


@dataclass(frozen=True)
class ModuleReference:
    identifier: str


@dataclass(frozen=True)
class Module:
    uuid: UUID
    unit_uuid: UUID
    component_type: str
    firmware: FirmwareImage | NoFirmware
    created_at: datetime


@dataclass(frozen=True)
class TagDetails:
    key: str
    value: str


@dataclass(frozen=True)
class TagRequest:
    module: ModuleReference
    details: TagDetails


@dataclass(frozen=True)
class TagReference:
    identifier: str


@dataclass(frozen=True)
class Tag:
    uuid: UUID
    module_uuid: UUID
    details: TagDetails
    created_at: datetime


@dataclass(frozen=True)
class InvalidImage:
    pass


LOWERCASE_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def parse_image(raw: object) -> FirmwareImage | InvalidImage:
    if isinstance(raw, str) and LOWERCASE_UUID.fullmatch(raw):
        return FirmwareImage(UUID(raw))
    return InvalidImage()


def parse_required_text(raw: object, field: str) -> str | Invalid:
    if isinstance(raw, str) and raw:
        return raw
    return Invalid((f"{field} must be a non-empty string",))


def parse_module_request(raw: object) -> ModuleRequest | Invalid | InvalidImage:
    if not isinstance(raw, dict):
        return Invalid(("The module must be a JSON object",))
    unit = parse_required_text(raw.get("unit_uuid"), "unit_uuid")
    if isinstance(unit, Invalid):
        return unit
    component = parse_required_text(raw.get("component_type"), "component_type")
    if isinstance(component, Invalid):
        return component
    image = raw.get("firmware_image")
    firmware = NoFirmware() if image is None else parse_image(image)
    if isinstance(firmware, InvalidImage):
        return firmware
    return ModuleRequest(UnitReference(unit), component, firmware)


def parse_tag_request(raw: object) -> TagRequest | Invalid:
    if not isinstance(raw, dict):
        return Invalid(("The tag must be a JSON object",))
    module = parse_required_text(raw.get("module_uuid"), "module_uuid")
    if isinstance(module, Invalid):
        return module
    key = parse_required_text(raw.get("key"), "key")
    if isinstance(key, Invalid):
        return key
    value = parse_required_text(raw.get("value"), "value")
    if isinstance(value, Invalid):
        return value
    return TagRequest(ModuleReference(module), TagDetails(key, value))


def parse_requirement(raw: object, index: int) -> Requirement | Invalid:
    path = f"requirement_sets[{index}]"
    if not isinstance(raw, dict):
        return Invalid((f"{path} must be an object",))

    resource_type = raw.get("resource_type")
    count = raw.get("resource_count")
    capabilities = raw.get("capabilities", [])
    type_valid = isinstance(resource_type, str)
    count_valid = type(count) is int and count >= 1
    capabilities_valid = isinstance(capabilities, list) and all(
        isinstance(capability, str) for capability in capabilities
    )
    supported = {"resource_type", "resource_count", "capabilities"}
    violations = (
        (() if type_valid else (f"{path}.resource_type must be a string",))
        + (() if count_valid else (f"{path}.resource_count must be a positive integer",))
        + (() if capabilities_valid else (f"{path}.capabilities must be an array of strings",))
        + tuple(f"{path} contains unsupported key {key!r}" for key in sorted(raw.keys() - supported))
    )
    if violations:
        return Invalid(violations)
    if "capabilities" in raw:
        return ConstrainedRequirement(resource_type, count, tuple(capabilities))
    return Requirement(resource_type, count)


def parse_definition(raw: object) -> Definition | Invalid:
    if not isinstance(raw, dict):
        return Invalid(("The blueprint must be a JSON object",))

    name = raw.get("name")
    requirements = raw.get("requirement_sets")
    name_errors = () if isinstance(name, str) and name else (
        "name must be a non-empty string",
    )
    if not isinstance(requirements, list) or not requirements:
        return Invalid(name_errors + ("requirement_sets must be a non-empty array",))

    parsed = tuple(parse_requirement(item, index) for index, item in enumerate(requirements))
    violations = name_errors + tuple(
        violation
        for item in parsed
        if isinstance(item, Invalid)
        for violation in item.violations
    )
    if violations:
        return Invalid(violations)
    return Definition(name, tuple(item for item in parsed if isinstance(item, Requirement)))


def parse_allocation_request(raw: object) -> AllocationRequest | Invalid:
    if not isinstance(raw, dict):
        return Invalid(("The allocation request must be a JSON object",))
    name = raw.get("blueprint_name")
    if not isinstance(name, str) or not name:
        return Invalid(("blueprint_name must be a non-empty string",))
    return AllocationRequest(name)


def parse_unit_details(raw: dict) -> UnitDetails | Invalid:
    text_fields = ("category", "manufacturer", "host")
    invalid_text = tuple(
        f"{field} must be a non-empty string"
        for field in text_fields
        if not isinstance(raw.get(field), str) or not raw[field]
    )
    capacity = raw.get("capacity")
    capabilities = raw.get("capabilities", [])
    capacity_valid = type(capacity) is int and capacity >= 0
    capabilities_valid = isinstance(capabilities, list) and all(
        isinstance(capability, str) for capability in capabilities
    )
    violations = (
        invalid_text
        + (() if capacity_valid else ("capacity must be a non-negative integer",))
        + (() if capabilities_valid else ("capabilities must be an array of strings",))
    )
    if violations:
        return Invalid(violations)
    return UnitDetails(raw["category"], raw["manufacturer"], raw["host"], capacity, frozenset(capabilities))


def parse_parent(raw: object) -> UnitReference | Invalid:
    if isinstance(raw, str) and raw:
        return UnitReference(raw)
    return Invalid(("parent_uuid must be a non-empty string",))


def parse_unit_request(raw: object) -> UnitRequest | Invalid:
    if not isinstance(raw, dict):
        return Invalid(("The unit must be a JSON object",))

    details = parse_unit_details(raw)
    parent = parse_parent(raw["parent_uuid"]) if "parent_uuid" in raw else TopLevel()
    system_violations = tuple(
        f"{field} is system-assigned"
        for field in ("uuid", "status", "module_uuids", "created_at")
        if field in raw
    )
    if isinstance(details, Invalid) or isinstance(parent, Invalid) or system_violations:
        field_violations = tuple(
            violation
            for item in (details, parent)
            if isinstance(item, Invalid)
            for violation in item.violations
        )
        return Invalid(field_violations + system_violations)
    return UnitRequest(details, parent)


def reject_json_constant(constant: str) -> None:
    raise ValueError(f"{constant} is not JSON")


def parse_json(source: str) -> object | Invalid:
    try:
        return json.loads(source, parse_constant=reject_json_constant)
    except (ValueError, RecursionError):
        return Invalid(("Input must be valid JSON",))


def timestamp(value: datetime) -> str:
    return value.isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_metadata(raw: dict) -> tuple[UUID, datetime] | Invalid:
    try:
        identifier = UUID(raw["uuid"])
        created_at = datetime.fromisoformat(raw["created_at"])
        if (
            identifier.version == 4
            and str(identifier) == raw["uuid"]
            and created_at.tzinfo == timezone.utc
            and timestamp(created_at) == raw["created_at"]
        ):
            return identifier, created_at
    except (KeyError, TypeError, ValueError, AttributeError):
        pass
    return Invalid(("invalid uuid or created_at",))


def parse_stored_blueprint(raw: object) -> Blueprint | Invalid:
    if not isinstance(raw, dict):
        return Invalid(("Stored blueprint must be a JSON object",))
    definition = parse_definition(raw)
    if isinstance(definition, Invalid):
        return definition

    metadata = parse_metadata(raw)
    if isinstance(metadata, Invalid):
        return Invalid(("Stored blueprint has an invalid uuid or created_at",))
    identifier, created_at = metadata
    return Blueprint(identifier, definition, created_at)


def parse_stored_allocation(raw: object) -> Allocation | Invalid:
    if not isinstance(raw, dict):
        return Invalid(("Stored allocation must be a JSON object",))
    name = raw.get("blueprint_name")
    index = raw.get("requirement_set_index")
    status = raw.get("binding_status")
    if (
        not isinstance(name, str)
        or not name
        or type(index) is not int
        or index < 0
        or not isinstance(status, str)
        or "assignment_id" not in raw
    ):
        return Invalid(("Stored allocation has invalid fields",))
    assignment_id = raw["assignment_id"]
    if assignment_id is not None and not isinstance(assignment_id, str):
        return Invalid(("Stored allocation has an invalid assignment_id",))
    tenant_id = raw.get("tenant_id")
    if tenant_id is not None and not isinstance(tenant_id, str):
        return Invalid(("Stored allocation has an invalid tenant_id",))
    metadata = parse_metadata(raw)
    if isinstance(metadata, Invalid):
        return Invalid(("Stored allocation has an invalid uuid or created_at",))
    identifier, created_at = metadata
    assignment = Unassigned() if assignment_id is None else Assigned(assignment_id)
    tenant = NoTenant() if tenant_id is None else TenantId(tenant_id)
    return Allocation(identifier, RequirementSetReference(name, index), status, assignment, created_at, tenant)


def parse_stored_unit(raw: object) -> Unit | Invalid:
    if not isinstance(raw, dict):
        return Invalid(("Stored unit must be a JSON object",))
    details = parse_unit_details(raw)
    if isinstance(details, Invalid):
        return details
    metadata = parse_metadata(raw)
    if isinstance(metadata, Invalid):
        return Invalid(("Stored unit has an invalid uuid or created_at",))
    identifier, created_at = metadata

    parent = TopLevel() if "parent_uuid" in raw and raw["parent_uuid"] is None else (
        parse_parent(raw.get("parent_uuid"))
    )
    modules = raw.get("module_uuids")
    if isinstance(parent, Invalid) or not isinstance(modules, list):
        return Invalid(("Stored unit has invalid parent_uuid, status, or module_uuids",))
    try:
        status = UnitStatus(raw.get("status"))
    except ValueError:
        return Invalid(("Stored unit has invalid parent_uuid, status, or module_uuids",))
    try:
        module_uuids = tuple(sorted(map(UUID, modules), key=str))
    except (AttributeError, TypeError, ValueError):
        return Invalid(("Stored unit has an invalid module UUID",))
    return Unit(identifier, details, status, parent, module_uuids, created_at)


def parse_stored_module(raw: object) -> Module | Invalid:
    if not isinstance(raw, dict):
        return Invalid(("Stored module must be a JSON object",))
    request = parse_module_request(raw)
    if isinstance(request, Invalid):
        return request
    if isinstance(request, InvalidImage):
        return Invalid(("Stored module has an invalid firmware_image",))
    metadata = parse_metadata(raw)
    if isinstance(metadata, Invalid):
        return metadata
    unit_uuid = request.unit.identifier
    if not LOWERCASE_UUID.fullmatch(unit_uuid):
        return Invalid(("Stored module has an invalid unit_uuid",))
    identifier, created_at = metadata
    return Module(identifier, UUID(unit_uuid), request.component_type, request.firmware, created_at)


def parse_stored_tag(raw: object) -> Tag | Invalid:
    if not isinstance(raw, dict):
        return Invalid(("Stored tag must be a JSON object",))
    request = parse_tag_request(raw)
    if isinstance(request, Invalid):
        return request
    metadata = parse_metadata(raw)
    if isinstance(metadata, Invalid):
        return metadata
    module_uuid = request.module.identifier
    if not LOWERCASE_UUID.fullmatch(module_uuid):
        return Invalid(("Stored tag has an invalid module_uuid",))
    identifier, created_at = metadata
    return Tag(identifier, UUID(module_uuid), request.details, created_at)


State = tuple[Blueprint, ...]
AllocationState = tuple[Allocation, ...]
UnitState = tuple[Unit, ...]
ModuleState = tuple[Module, ...]
TagState = tuple[Tag, ...]
Record = TypeVar("Record")


def parse_records(
    source: str, resource: str, parse_record: Callable[[object], Record | Invalid]
) -> tuple[Record, ...] | Invalid:
    raw = parse_json(source)
    if not isinstance(raw, list):
        return Invalid((f"Stored {resource} must be a JSON array",))
    parsed = tuple(map(parse_record, raw))
    violations = tuple(
        violation for item in parsed if isinstance(item, Invalid) for violation in item.violations
    )
    if violations:
        return Invalid(violations)
    return tuple(item for item in parsed if not isinstance(item, Invalid))


def parse_state(source: str) -> State | Invalid:
    return parse_records(source, "blueprints", parse_stored_blueprint)


def parse_allocation_state(source: str) -> AllocationState | Invalid:
    return parse_records(source, "allocations", parse_stored_allocation)


def parse_unit_state(source: str) -> UnitState | Invalid:
    return parse_records(source, "units", parse_stored_unit)


def parse_module_state(source: str) -> ModuleState | Invalid:
    return parse_records(source, "modules", parse_stored_module)


def parse_tag_state(source: str) -> TagState | Invalid:
    return parse_records(source, "tags", parse_stored_tag)


@dataclass(frozen=True)
class Conflict:
    name: str


@dataclass(frozen=True)
class MissingIdentifier:
    identifier: str


@dataclass(frozen=True)
class MissingNames:
    names: tuple[str, ...]


@dataclass(frozen=True)
class MissingBlueprint:
    name: str


@dataclass(frozen=True)
class MissingAllocation:
    identifier: str


@dataclass(frozen=True)
class MissingUnit:
    reference: UnitReference


@dataclass(frozen=True)
class InvalidUnitTransition:
    reference: UnitReference
    status: UnitStatus


@dataclass(frozen=True)
class InvalidBindingOperation:
    identifier: str


@dataclass(frozen=True)
class DuplicateAssignment:
    assignment: UUID


@dataclass(frozen=True)
class AllocationList:
    allocations: AllocationState


@dataclass(frozen=True)
class AllocationsCreated:
    allocations: AllocationState


@dataclass(frozen=True)
class UnitList:
    units: UnitState


@dataclass(frozen=True)
class UnitChange:
    state: UnitState
    unit: Unit


@dataclass(frozen=True)
class LedgerCapabilities:
    capabilities: frozenset[str]


@dataclass(frozen=True)
class Added:
    state: State
    blueprint: Blueprint


@dataclass(frozen=True)
class Deleted:
    state: State
    count: int


@dataclass(frozen=True)
class BindingAccepted:
    state: AllocationState


@dataclass(frozen=True)
class AllocationsDeleted:
    state: AllocationState
    count: int


@dataclass(frozen=True)
class MissingModule:
    reference: ModuleReference


@dataclass(frozen=True)
class MissingTag:
    reference: TagReference


@dataclass(frozen=True)
class UnknownImage:
    firmware: FirmwareImage


@dataclass(frozen=True)
class DuplicateTag:
    module_uuid: UUID
    key: str


@dataclass(frozen=True)
class UnknownCommand:
    resource: str
    command: str


@dataclass(frozen=True)
class ModuleList:
    modules: ModuleState


@dataclass(frozen=True)
class TagList:
    tags: TagState


@dataclass(frozen=True)
class ModuleChange:
    state: ModuleState
    module: Module


@dataclass(frozen=True)
class TagCreated:
    state: TagState
    tag: Tag


@dataclass(frozen=True)
class TagDeleted:
    state: TagState


@dataclass(frozen=True)
class ConfigurationError:
    detail: str


@dataclass(frozen=True)
class RulesFile:
    path: Path


@dataclass(frozen=True)
class NoRulesFile:
    pass


@dataclass(frozen=True)
class Configuration:
    rules_file: RulesFile | NoRulesFile
    enabled_plugins: tuple[str, ...]


class Scope(Enum):
    PROJECT = "project"
    SYSTEM = "system"


@dataclass(frozen=True)
class Caller:
    scope: Scope
    role: str | None


class ProtectedOperation(Enum):
    CREATE = "blueprint:create"
    DELETE = "blueprint:delete"


@dataclass(frozen=True)
class AccessRule:
    operation: ProtectedOperation
    role: str


@dataclass(frozen=True)
class Forbidden:
    detail: str


class CheckResult(Enum):
    PASS = "pass"
    FAIL = "fail"


@dataclass(frozen=True)
class ReadinessCheck:
    name: str
    result: CheckResult
    detail: str


@dataclass(frozen=True)
class Readiness:
    checks: tuple[ReadinessCheck, ...]

    @property
    def status(self) -> CheckResult:
        if all(check.result is CheckResult.PASS for check in self.checks):
            return CheckResult.PASS
        return CheckResult.FAIL


class RulesFileFormat(Enum):
    NOT_CONFIGURED = (CheckResult.PASS, "No rules file configured")
    YAML = (CheckResult.PASS, "Rules file uses YAML")
    JSON = (CheckResult.FAIL, "JSON rules files are unsupported")
    UNKNOWN = (CheckResult.FAIL, "Rules file must have a .yaml or .yml extension")
    MISSING = (CheckResult.FAIL, "Rules file does not exist or is not a regular file")
    UNREADABLE = (CheckResult.FAIL, "Rules file could not be read")


class SchemaAction(Enum):
    INIT = "init"
    VERSION = "version"
    UPGRADE = "upgrade"


SCHEMA_HEAD = 1


@dataclass(frozen=True)
class StoredSchema:
    version: int


@dataclass(frozen=True)
class SchemaVersion:
    version: int


class SchemaChange(Enum):
    CREATED = "created"
    UPGRADED = "upgraded"
    UP_TO_DATE = "up_to_date"


@dataclass(frozen=True)
class SchemaAlreadyExists:
    pass


@dataclass(frozen=True)
class SchemaNotFound:
    pass


SchemaResult = SchemaVersion | SchemaChange | SchemaAlreadyExists | SchemaNotFound | Invalid


BlueprintResult = State | Blueprint | Added | Deleted | Invalid | Conflict | MissingIdentifier | MissingNames
AllocationResult = (
    AllocationList | AllocationsCreated | Allocation | BindingAccepted | AllocationsDeleted | Invalid
    | MissingBlueprint | MissingAllocation | InvalidBindingOperation | DuplicateAssignment
)
UnitResult = Unit | UnitList | UnitChange | LedgerCapabilities | Invalid | MissingUnit | InvalidUnitTransition
ModuleResult = Module | ModuleList | ModuleChange | Invalid | InvalidImage | MissingUnit | MissingModule | UnknownImage
TagResult = Tag | TagList | TagCreated | TagDeleted | Invalid | MissingModule | MissingTag | DuplicateTag
CommandResult = (
    BlueprintResult | AllocationResult | UnitResult | ModuleResult | TagResult | UnknownCommand
    | MalformedRevision | UnsupportedRevision | RevisionTooLow
    | ConfigurationError | Forbidden | Readiness | SchemaResult
)


@dataclass(frozen=True)
class RevisionResponse:
    revision: Revision
    result: CommandResult


Operation = Callable[[State], BlueprintResult]
AllocationPredicate = Callable[[Allocation], bool]
UnitOperation = Callable[[UnitState], UnitResult]
ModuleOperation = Callable[[ModuleState], ModuleResult]
TagOperation = Callable[[TagState], TagResult]


@dataclass(frozen=True)
class FieldFilter:
    field: str
    value: str

    def matches(self, fields: Mapping[str, str | int | None]) -> bool:
        if self.field not in fields:
            return False
        value = fields[self.field]
        return self.value == ("null" if value is None else str(value))


UNIT_NAMED_FILTERS = ("category", "manufacturer", "host")


def parse_filter(expression: str) -> FieldFilter | Invalid:
    field, separator, value = expression.partition("=")
    if not separator:
        return Invalid((f"filter {expression!r} must have the form key=value",))
    return FieldFilter(field, value)


def parse_filters(
    named: tuple[FieldFilter, ...], expressions: tuple[str, ...]
) -> tuple[FieldFilter, ...] | Invalid:
    generic = tuple(map(parse_filter, expressions))
    violations = tuple(
        violation
        for item in generic
        if isinstance(item, Invalid)
        for violation in item.violations
    )
    if violations:
        return Invalid(violations)
    return named + tuple(item for item in generic if isinstance(item, FieldFilter))


def filter_records(
    state: tuple[Record, ...],
    filters: tuple[FieldFilter, ...],
    fields: Callable[[Record], Mapping[str, str | int | None]],
) -> tuple[Record, ...]:
    def matches(record: Record) -> bool:
        values = fields(record)
        return all(criterion.matches(values) for criterion in filters)

    return tuple(filter(matches, state))


@dataclass(frozen=True)
class AllocationListQuery:
    predicates: tuple[AllocationPredicate, ...]


@dataclass(frozen=True)
class AllocationGet:
    identifier: str


class BindingOperation(Enum):
    ADD = "add"
    REMOVE = "remove"


AllocationReference = UUID | MissingAllocation
BindingEntry = tuple[AllocationReference, BindingOperation]


@dataclass(frozen=True)
class AllocationBind:
    assignment: UUID
    operations: tuple[BindingEntry, ...]


@dataclass(frozen=True)
class AllocationBindWithTenant(AllocationBind):
    tenant: TenantId


@dataclass(frozen=True)
class AllocationDeleteAssignment:
    assignment: UUID


@dataclass(frozen=True)
class AllocationDeleteIds:
    identifiers: tuple[AllocationReference, ...]


AllocationStateCommand = (
    AllocationListQuery | AllocationGet | AllocationBind
    | AllocationDeleteAssignment | AllocationDeleteIds
)
AllocationCommand = AllocationRequest | AllocationStateCommand


def parse_allocation_reference(identifier: str) -> AllocationReference:
    try:
        return UUID(identifier)
    except ValueError:
        return MissingAllocation(identifier)


def parse_assignment(raw: object) -> UUID | Invalid:
    if isinstance(raw, str):
        try:
            return UUID(raw)
        except ValueError:
            pass
    return Invalid(("assignment_id must be a UUID",))


def parse_binding_entry(identifier: str, value: object) -> BindingEntry | InvalidBindingOperation:
    try:
        operation = BindingOperation(value)
    except ValueError:
        return InvalidBindingOperation(identifier)
    return parse_allocation_reference(identifier), operation


def parse_allocation_bind(
    raw: object, revision: Revision,
) -> AllocationBind | Invalid | InvalidBindingOperation | RevisionTooLow:
    if not isinstance(raw, dict):
        return Invalid(("The bind request must be a JSON object",))
    feature = Feature.TENANT_ID_IN_BIND
    if "tenant_id" in raw and not feature.available_at(revision):
        return RevisionTooLow(feature)
    assignment = parse_assignment(raw.get("assignment_id"))
    if isinstance(assignment, Invalid):
        return assignment
    operations = raw.get("allocations")
    if not isinstance(operations, dict) or not operations:
        return Invalid(("allocations must be a non-empty object",))

    entries = tuple(parse_binding_entry(identifier, value) for identifier, value in operations.items())
    invalid = next((entry for entry in entries if isinstance(entry, InvalidBindingOperation)), None)
    if invalid is not None:
        return invalid
    bindings = tuple(entry for entry in entries if isinstance(entry, tuple))
    if "tenant_id" not in raw:
        return AllocationBind(assignment, bindings)
    tenant_id = raw["tenant_id"]
    if not isinstance(tenant_id, str):
        return Invalid(("tenant_id must be a string",))
    return AllocationBindWithTenant(assignment, bindings, TenantId(tenant_id))


def create(state: State, blueprint: Blueprint) -> Added | Conflict:
    if any(item.definition.name == blueprint.definition.name for item in state):
        return Conflict(blueprint.definition.name)
    return Added((*state, blueprint), blueprint)


def list_blueprints(state: State) -> State:
    return tuple(sorted(state, key=lambda item: (item.created_at, item.definition.name, str(item.uuid))))


def parse_blueprint_get(
    identifier: str, revision: Revision,
) -> UUID | BlueprintName | RevisionTooLow:
    if LOWERCASE_UUID.fullmatch(identifier):
        return UUID(identifier)
    feature = Feature.BLUEPRINT_GET_BY_NAME
    if not feature.available_at(revision):
        return RevisionTooLow(feature)
    return BlueprintName(identifier)


def get(state: State, identifier: UUID) -> Blueprint | MissingIdentifier:
    return next((item for item in state if item.uuid == identifier), MissingIdentifier(str(identifier)))


def get_blueprint_by_name(state: State, name: BlueprintName) -> Blueprint | MissingBlueprint:
    return next(
        (item for item in state if item.definition.name == name.value),
        MissingBlueprint(name.value),
    )


def delete(state: State, identifier: UUID | MissingIdentifier) -> Deleted | MissingIdentifier:
    if isinstance(identifier, MissingIdentifier):
        return identifier
    found = get(state, identifier)
    if isinstance(found, MissingIdentifier):
        return found
    return Deleted(tuple(item for item in state if item.uuid != found.uuid), 1)


def delete_names(state: State, names: tuple[str, ...]) -> Deleted | MissingNames:
    existing = frozenset(item.definition.name for item in state)
    missing = tuple(name for name in names if name not in existing)
    if missing:
        return MissingNames(missing)
    selected = frozenset(names)
    remaining = tuple(item for item in state if item.definition.name not in selected)
    return Deleted(remaining, len(state) - len(remaining))


def allocation_count(requirement: Requirement) -> int:
    if isinstance(requirement, ConstrainedRequirement) and "category=TYPE_A" in requirement.capabilities:
        return 2
    return 1


def plan_allocations(
    state: State, request: AllocationRequest
) -> tuple[RequirementSetReference, ...] | MissingBlueprint:
    name = request.blueprint_name
    blueprint = get_blueprint_by_name(state, BlueprintName(name))
    if isinstance(blueprint, MissingBlueprint):
        return blueprint
    return tuple(
        RequirementSetReference(name, index)
        for index, requirement in enumerate(blueprint.definition.requirement_sets)
        for _ in range(allocation_count(requirement))
    )


def create_allocation(
    source: RequirementSetReference, identifier: UUID, created_at: datetime
) -> Allocation:
    return Allocation(identifier, source, "unbound", Unassigned(), created_at)


def assigned_to(identifier: str) -> AllocationPredicate:
    assignment = Assigned(identifier)
    return lambda allocation: allocation.assignment == assignment


def has_status(status: str) -> AllocationPredicate:
    return lambda allocation: allocation.binding_status == status


def list_allocations(state: AllocationState, query: AllocationListQuery) -> AllocationList:
    selected = (
        item for item in state if all(predicate(item) for predicate in query.predicates)
    )
    ordered = sorted(selected, key=lambda item: (item.created_at, str(item.uuid)))
    return AllocationList(tuple(ordered))


def get_allocation(state: AllocationState, query: AllocationGet) -> Allocation | MissingAllocation:
    identifier = query.identifier
    return next((item for item in state if str(item.uuid) == identifier), MissingAllocation(identifier))


def missing_allocation(
    state: AllocationState, identifiers: tuple[AllocationReference, ...]
) -> MissingAllocation | None:
    existing = frozenset(allocation.uuid for allocation in state)
    for identifier in identifiers:
        if isinstance(identifier, MissingAllocation):
            return identifier
        if identifier not in existing:
            return MissingAllocation(str(identifier))
    return None


def apply_binding(
    allocation: Allocation, operation: BindingOperation, assignment: Assigned,
) -> Allocation:
    if operation is BindingOperation.ADD:
        return replace(allocation, binding_status="bound", assignment=assignment)
    if allocation.binding_status == "unbound":
        return allocation
    return replace(allocation, binding_status="unbound", assignment=Unassigned())


def bind_allocations(
    state: AllocationState, request: AllocationBind
) -> BindingAccepted | MissingAllocation | DuplicateAssignment:
    missing = missing_allocation(state, tuple(identifier for identifier, _ in request.operations))
    if missing is not None:
        return missing

    matches_assignment = assigned_to(str(request.assignment))
    is_bound = has_status("bound")
    has_add = any(operation is BindingOperation.ADD for _, operation in request.operations)
    if has_add and any(
        matches_assignment(allocation) and is_bound(allocation) for allocation in state
    ):
        return DuplicateAssignment(request.assignment)

    operations = dict(request.operations)
    assignment = Assigned(str(request.assignment))

    def apply(allocation: Allocation) -> Allocation:
        operation = operations.get(allocation.uuid)
        if operation is None:
            return allocation
        updated = apply_binding(allocation, operation, assignment)
        if isinstance(request, AllocationBindWithTenant):
            return replace(updated, tenant=request.tenant)
        return updated

    return BindingAccepted(tuple(map(apply, state)))


def delete_matching_allocations(
    state: AllocationState, matches: AllocationPredicate
) -> AllocationsDeleted:
    remaining = tuple(allocation for allocation in state if not matches(allocation))
    return AllocationsDeleted(remaining, len(state) - len(remaining))


def delete_allocation_ids(
    state: AllocationState, request: AllocationDeleteIds
) -> AllocationsDeleted | MissingAllocation:
    missing = missing_allocation(state, request.identifiers)
    if missing is not None:
        return missing
    selected = frozenset(request.identifiers)
    return delete_matching_allocations(state, lambda allocation: allocation.uuid in selected)


def apply_allocation_command(
    state: AllocationState, command: AllocationStateCommand
) -> AllocationResult:
    match command:
        case AllocationListQuery():
            return list_allocations(state, command)
        case AllocationGet():
            return get_allocation(state, command)
        case AllocationBind():
            return bind_allocations(state, command)
        case AllocationDeleteAssignment(assignment):
            return delete_matching_allocations(state, assigned_to(str(assignment)))
        case AllocationDeleteIds():
            return delete_allocation_ids(state, command)


def get_unit(state: UnitState, reference: UnitReference) -> Unit | MissingUnit:
    return next(
        (unit for unit in state if str(unit.uuid) == reference.identifier),
        MissingUnit(reference),
    )


def create_unit(
    state: UnitState, request: UnitRequest, identifier: UUID, created_at: datetime
) -> UnitChange | MissingUnit:
    if isinstance(request.parent, UnitReference):
        parent = get_unit(state, request.parent)
        if isinstance(parent, MissingUnit):
            return parent

    unit = Unit(identifier, request.details, UnitStatus.ACTIVE, request.parent, (), created_at)
    return UnitChange((*state, unit), unit)


def transition_unit(
    state: UnitState, reference: UnitReference, target: UnitStatus
) -> UnitChange | MissingUnit | InvalidUnitTransition:
    unit = get_unit(state, reference)
    if isinstance(unit, MissingUnit):
        return unit
    if unit.status is target:
        return InvalidUnitTransition(reference, unit.status)
    updated = replace(unit, status=target)
    return UnitChange(tuple(updated if item.uuid == unit.uuid else item for item in state), updated)


def ledger_capabilities(state: UnitState) -> LedgerCapabilities:
    return LedgerCapabilities(frozenset(
        capability
        for unit in state
        if unit.status is UnitStatus.ACTIVE
        for capability in unit.details.capabilities
    ))


def unit_scalar_fields(unit: Unit) -> dict[str, str | int | None]:
    return {
        "uuid": str(unit.uuid),
        "category": unit.details.category,
        "manufacturer": unit.details.manufacturer,
        "host": unit.details.host,
        "status": unit.status.value,
        "parent_uuid": unit.parent.identifier if isinstance(unit.parent, UnitReference) else None,
        "capacity": unit.details.capacity,
        "reserved_capacity": unit.reserved_capacity,
        "created_at": timestamp(unit.created_at),
    }


def unit_order(unit: Unit) -> tuple[str, str, datetime, UUID]:
    return unit.details.host, unit.details.category, unit.created_at, unit.uuid


def list_units(state: UnitState, filters: tuple[FieldFilter, ...]) -> UnitList:
    return UnitList(tuple(sorted(filter_records(state, filters, unit_scalar_fields), key=unit_order)))


def create_module(
    state: ModuleState, units: UnitState, request: ModuleRequest, identifier: UUID, created_at: datetime
) -> ModuleChange | MissingUnit:
    unit = get_unit(units, request.unit)
    if isinstance(unit, MissingUnit):
        return unit
    module = Module(identifier, unit.uuid, request.component_type, request.firmware, created_at)
    return ModuleChange((*state, module), module)


def get_module(state: ModuleState, reference: ModuleReference) -> Module | MissingModule:
    return next(
        (module for module in state if str(module.uuid) == reference.identifier),
        MissingModule(reference),
    )


def flash_module(
    state: ModuleState, reference: ModuleReference, firmware: FirmwareImage
) -> ModuleChange | MissingModule | UnknownImage:
    module = get_module(state, reference)
    if isinstance(module, MissingModule):
        return module
    if not any(item.firmware == firmware for item in state):
        return UnknownImage(firmware)
    updated = replace(module, firmware=firmware)
    return ModuleChange(tuple(updated if item.uuid == module.uuid else item for item in state), updated)


def list_modules(state: ModuleState, filters: tuple[FieldFilter, ...]) -> ModuleList:
    selected = filter_records(state, filters, module_json)
    return ModuleList(tuple(sorted(selected, key=lambda item: (item.unit_uuid, item.created_at, item.uuid))))


def project_unit_modules(
    result: Unit | UnitChange | UnitList, modules: ModuleState
) -> Unit | UnitChange | UnitList:
    def parent_uuid(module: Module) -> UUID:
        return module.unit_uuid

    by_unit = {
        unit_uuid: frozenset(module.uuid for module in group)
        for unit_uuid, group in groupby(sorted(modules, key=parent_uuid), key=parent_uuid)
    }

    def include_modules(unit: Unit) -> Unit:
        added = by_unit.get(unit.uuid, frozenset()).difference(unit.module_uuids)
        return replace(unit, module_uuids=tuple(sorted((*unit.module_uuids, *added))))

    match result:
        case UnitList(units):
            return UnitList(tuple(map(include_modules, units)))
        case UnitChange(state, unit):
            return UnitChange(state, include_modules(unit))
        case Unit():
            return include_modules(result)


def create_tag(
    state: TagState, modules: ModuleState, request: TagRequest, identifier: UUID, created_at: datetime
) -> TagCreated | MissingModule | DuplicateTag:
    module = get_module(modules, request.module)
    if isinstance(module, MissingModule):
        return module
    key = request.details.key
    if any(tag.module_uuid == module.uuid and tag.details.key == key for tag in state):
        return DuplicateTag(module.uuid, key)
    tag = Tag(identifier, module.uuid, request.details, created_at)
    return TagCreated((*state, tag), tag)


def list_tags(state: TagState, filters: tuple[FieldFilter, ...]) -> TagList:
    selected = filter_records(state, filters, tag_json)
    return TagList(tuple(sorted(selected, key=lambda item: (item.module_uuid, item.details.key, item.uuid))))


def get_tag(state: TagState, reference: TagReference) -> Tag | MissingTag:
    return next(
        (tag for tag in state if str(tag.uuid) == reference.identifier),
        MissingTag(reference),
    )


def delete_tag(state: TagState, reference: TagReference) -> TagDeleted | MissingTag:
    tag = get_tag(state, reference)
    if isinstance(tag, MissingTag):
        return tag
    return TagDeleted(tuple(item for item in state if item.uuid != tag.uuid))


def requirement_json(requirement: Requirement) -> dict:
    fields = {
        "resource_type": requirement.resource_type,
        "resource_count": requirement.resource_count,
    }
    if isinstance(requirement, ConstrainedRequirement):
        return {**fields, "capabilities": list(requirement.capabilities)}
    return fields


def blueprint_json(blueprint: Blueprint) -> dict:
    return {
        "uuid": str(blueprint.uuid),
        "name": blueprint.definition.name,
        "requirement_sets": list(map(requirement_json, blueprint.definition.requirement_sets)),
        "created_at": timestamp(blueprint.created_at),
    }


def allocation_json(allocation: Allocation) -> dict:
    assignment = allocation.assignment
    return {
        "uuid": str(allocation.uuid),
        "blueprint_name": allocation.source.blueprint_name,
        "requirement_set_index": allocation.source.requirement_set_index,
        "binding_status": allocation.binding_status,
        "assignment_id": assignment.identifier if isinstance(assignment, Assigned) else None,
        "created_at": timestamp(allocation.created_at),
    }


def allocation_with_tenant_json(allocation: Allocation) -> dict:
    tenant = allocation.tenant
    value = tenant.value if isinstance(tenant, TenantId) else None
    return {**allocation_json(allocation), "tenant_id": value}


def stored_allocation_json(allocation: Allocation) -> dict:
    if isinstance(allocation.tenant, TenantId):
        return allocation_with_tenant_json(allocation)
    return allocation_json(allocation)


def unit_json(unit: Unit) -> dict:
    return {
        **unit_scalar_fields(unit),
        "module_uuids": list(map(str, unit.module_uuids)),
        "capabilities": sorted(unit.details.capabilities),
    }


def module_json(module: Module) -> dict[str, str | None]:
    firmware = module.firmware
    return {
        "uuid": str(module.uuid),
        "unit_uuid": str(module.unit_uuid),
        "component_type": module.component_type,
        "firmware_image": str(firmware.uuid) if isinstance(firmware, FirmwareImage) else None,
        "created_at": timestamp(module.created_at),
    }


def tag_json(tag: Tag) -> dict[str, str]:
    return {
        "uuid": str(tag.uuid),
        "module_uuid": str(tag.module_uuid),
        "key": tag.details.key,
        "value": tag.details.value,
        "created_at": timestamp(tag.created_at),
    }


def parse_yaml_mapping(source: str, label: str) -> Mapping | ConfigurationError:
    try:
        document = yaml.safe_load(source)
    except (yaml.YAMLError, ValueError, RecursionError) as error:
        return ConfigurationError(f"Invalid YAML in {label}: {error}")
    if document is None:
        return {}
    if not isinstance(document, dict):
        return ConfigurationError(f"{label} must contain a mapping")
    return document


def parse_configuration(source: str) -> Configuration | ConfigurationError:
    document = parse_yaml_mapping(source, "configuration")
    if isinstance(document, ConfigurationError):
        return document
    rules_file: RulesFile | NoRulesFile = NoRulesFile()
    if "rules_file" in document:
        value = document["rules_file"]
        if not isinstance(value, str) or not value or "\0" in value:
            return ConfigurationError("rules_file must be a non-empty string path")
        rules_file = RulesFile(Path(value))
    plugins = document.get("enabled_plugins", [])
    if not isinstance(plugins, list) or not all(isinstance(name, str) for name in plugins):
        return ConfigurationError("enabled_plugins must be a list of strings")
    return Configuration(rules_file, tuple(plugins))


def parse_caller(scope: str, role: str | None) -> Caller | Invalid:
    try:
        return Caller(Scope(scope), role)
    except ValueError:
        return Invalid((f"Invalid scope {scope!r}. Expected project or system.",))


def parse_access_rules(source: str) -> tuple[AccessRule, ...] | ConfigurationError:
    document = parse_yaml_mapping(source, "rules file")
    if isinstance(document, ConfigurationError):
        return document
    rules = ()
    for operation in ProtectedOperation:
        if operation.value in document:
            role = document[operation.value]
            if not isinstance(role, str):
                return ConfigurationError(f"Role for {operation.value} must be a string")
            rules = (*rules, AccessRule(operation, role))
    return rules


def authorize(
    caller: Caller, operation: ProtectedOperation, rules: tuple[AccessRule, ...],
) -> Forbidden | None:
    if caller.scope is Scope.SYSTEM:
        return Forbidden(f"System scope is unsupported for {operation.value}")
    required = next((rule.role for rule in rules if rule.operation is operation), None)
    if required is not None and caller.role != required:
        return Forbidden(f"{operation.value} requires role {required!r}")
    return None


def rules_extension_format(path: Path) -> RulesFileFormat:
    match path.suffix:
        case ".yaml" | ".yml":
            return RulesFileFormat.YAML
        case ".json":
            return RulesFileFormat.JSON
        case _:
            return RulesFileFormat.UNKNOWN


def rules_content_format(source: str) -> RulesFileFormat:
    if source.lstrip().startswith("{"):
        return RulesFileFormat.JSON
    return RulesFileFormat.UNKNOWN


def rules_readiness(file_format: RulesFileFormat) -> Readiness:
    result, detail = file_format.value
    return Readiness((ReadinessCheck("rules_file_format", result, detail),))


def parse_stored_schema(source: str) -> StoredSchema | Invalid:
    version = source.strip()
    if not re.fullmatch(r"-?[0-9]+", version):
        return Invalid(("Stored schema version must be an integer",))
    try:
        return StoredSchema(int(version))
    except ValueError:
        return Invalid(("Stored schema version is too large",))


def inspect_schema(schema: StoredSchema) -> SchemaVersion | Invalid:
    if schema.version < 1:
        return Invalid(("Stored schema version must be positive",))
    return SchemaVersion(schema.version)


def upgrade_schema(schema: StoredSchema) -> SchemaChange | Invalid:
    if schema.version < SCHEMA_HEAD:
        return SchemaChange.UPGRADED
    if schema.version == SCHEMA_HEAD:
        return SchemaChange.UP_TO_DATE
    return Invalid((f"Stored schema version is newer than {SCHEMA_HEAD}",))


class ArgumentError(Exception):
    pass


class ArgumentParser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, add_help=False, allow_abbrev=False, **kwargs)

    def error(self, message: str) -> None:
        raise ArgumentError(message)


def parse_administration_args(arguments: list[str]) -> tuple[argparse.Namespace, list[str]]:
    parser = ArgumentParser()
    parser.add_argument("--config", type=Path)
    parser.add_argument("--rules-file", type=Path)
    parser.add_argument("--role")
    parser.add_argument("--scope", default=Scope.PROJECT.value)
    return parser.parse_known_args(arguments)


def parse_revision_args(
    arguments: list[str],
) -> tuple[Revision, list[str]] | MalformedRevision | UnsupportedRevision:
    parser = ArgumentParser()
    parser.add_argument("--revision", action="append")
    try:
        args, remaining = parser.parse_known_args(arguments)
    except ArgumentError as error:
        return MalformedRevision(str(error))
    revision = MIN_REVISION
    for value in args.revision or ():
        parsed = parse_revision(value)
        if not isinstance(parsed, Revision):
            return parsed
        revision = parsed
    return revision, remaining


def parse_args(arguments: list[str]) -> argparse.Namespace | UnknownCommand | VersionDiscovery:
    parser = ArgumentParser()
    parser.add_argument("--data-dir", type=Path)
    resources = parser.add_subparsers(dest="resource", required=True)
    version = resources.add_parser("version")
    version.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)
    blueprint = resources.add_parser("blueprint")
    blueprint.set_defaults(protected_operation=None)
    commands = blueprint.add_subparsers(dest="command", required=True)
    commands.add_parser("create").set_defaults(protected_operation=ProtectedOperation.CREATE)
    commands.add_parser("list")
    commands.add_parser("get").add_argument("uuid")
    blueprint_deletion = commands.add_parser("delete")
    blueprint_deletion.set_defaults(protected_operation=ProtectedOperation.DELETE)
    deletion = blueprint_deletion.add_mutually_exclusive_group(required=True)
    deletion.add_argument("uuid", nargs="?")
    deletion.add_argument("--names")

    allocation = resources.add_parser("allocation")
    allocation_commands = allocation.add_subparsers(dest="command", required=True)
    allocation_commands.add_parser("create")
    listing = allocation_commands.add_parser("list")
    listing.add_argument("--assignment")
    listing.add_argument("--status")
    allocation_commands.add_parser("get").add_argument("uuid")
    binding = allocation_commands.add_parser("bind")
    binding.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)
    allocation_deletion = allocation_commands.add_parser("delete")
    allocation_deletion.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)
    allocation_selector = allocation_deletion.add_mutually_exclusive_group(required=True)
    allocation_selector.add_argument("--assignment")
    allocation_selector.add_argument("--ids")

    unit = resources.add_parser("unit")
    unit_commands = unit.add_subparsers(dest="command", required=True)
    unit_commands.add_parser("create")
    unit_listing = unit_commands.add_parser("list")
    for field in UNIT_NAMED_FILTERS:
        unit_listing.add_argument(f"--{field}", action="append")
    unit_listing.add_argument("--filter", action="append")
    unit_commands.add_parser("get").add_argument("uuid")
    unit_commands.add_parser("activate").add_argument("uuid")
    unit_commands.add_parser("deactivate").add_argument("uuid")

    module = resources.add_parser("module")
    module_commands = module.add_subparsers(dest="command", required=True)
    module_commands.add_parser("create")
    module_listing = module_commands.add_parser("list")
    module_listing.add_argument("--unit", dest="unit_uuid", action="append")
    module_listing.add_argument("--filter", action="append")
    module_commands.add_parser("get").add_argument("uuid")
    flashing = module_commands.add_parser("flash")
    flashing.add_argument("uuid")
    flashing.add_argument("--image", required=True)

    tag = resources.add_parser("tag")
    tag_commands = tag.add_subparsers(dest="command", required=True)
    tag_commands.add_parser("create")
    tag_listing = tag_commands.add_parser("list")
    tag_listing.add_argument("--module", dest="module_uuid", action="append")
    tag_listing.add_argument("--key", action="append")
    tag_commands.add_parser("get").add_argument("uuid")
    tag_commands.add_parser("delete").add_argument("uuid")
    tag_commands.add_parser("update")

    ledger = resources.add_parser("ledger")
    ledger.add_subparsers(dest="command", required=True).add_parser("capabilities")

    check = resources.add_parser("check")
    readiness = check.add_subparsers(dest="command", required=True).add_parser("readiness")
    readiness.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)

    schema = resources.add_parser("schema")
    schema_commands = schema.add_subparsers(dest="command", required=True)
    for action in SchemaAction:
        command = schema_commands.add_parser(action.value)
        command.set_defaults(schema_action=action)
        command.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)

    args, extra = parser.parse_known_args(arguments)
    if args.resource == "tag" and args.command == "update":
        return UnknownCommand(args.resource, args.command)
    if extra:
        parser.error(f"unrecognized arguments: {' '.join(extra)}")
    if args.resource == "version":
        return VersionDiscovery()
    if args.data_dir is None and args.resource != "check":
        parser.error("the following arguments are required: --data-dir")
    return args


def read_records(
    path: Path, parse: Callable[[str], tuple[Record, ...] | Invalid]
) -> tuple[Record, ...] | Invalid:
    try:
        source = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ()
    return parse(source)


def write_text(path: Path, source: str) -> None:
    output = NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    temporary = Path(output.name)
    try:
        with output:
            output.write(source)
            output.flush()
            os.fsync(output.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def write_records(path: Path, records: list[dict]) -> None:
    write_text(path, json.dumps(records))


def read_input() -> object | Invalid:
    return parse_json(sys.stdin.buffer.read().decode("utf-8"))


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def prepare_operation(
    args: argparse.Namespace, revision: Revision,
) -> Operation | Invalid | RevisionTooLow:
    match args.command:
        case "create":
            raw = read_input()
            if isinstance(raw, Invalid):
                return raw
            definition = parse_definition(raw)
            if isinstance(definition, Invalid):
                return definition
            blueprint = Blueprint(uuid4(), definition, utc_now())
            return lambda state: create(state, blueprint)
        case "list":
            return list_blueprints
        case "get":
            reference = parse_blueprint_get(args.uuid, revision)
            match reference:
                case UUID():
                    return lambda state: get(state, reference)
                case BlueprintName():
                    return lambda state: get_blueprint_by_name(state, reference)
                case RevisionTooLow():
                    return reference
        case "delete" if args.names is not None:
            names = tuple(args.names.split(","))
            return lambda state: delete_names(state, names)
        case "delete":
            identifier = UUID(args.uuid) if LOWERCASE_UUID.fullmatch(args.uuid) else MissingIdentifier(args.uuid)
            return lambda state: delete(state, identifier)


def prepare_allocation_command(
    args: argparse.Namespace, revision: Revision,
) -> AllocationCommand | Invalid | InvalidBindingOperation | RevisionTooLow:
    match args.command:
        case "create":
            raw = read_input()
            return raw if isinstance(raw, Invalid) else parse_allocation_request(raw)
        case "list":
            filters = ((args.assignment, assigned_to), (args.status, has_status))
            predicates = tuple(make(value) for value, make in filters if value is not None)
            return AllocationListQuery(predicates)
        case "get":
            return AllocationGet(args.uuid)
        case "bind":
            raw = read_input()
            return raw if isinstance(raw, Invalid) else parse_allocation_bind(raw, revision)
        case "delete" if args.assignment is not None:
            assignment = parse_assignment(args.assignment)
            return assignment if isinstance(assignment, Invalid) else AllocationDeleteAssignment(assignment)
        case "delete":
            return AllocationDeleteIds(tuple(map(parse_allocation_reference, args.ids.split(","))))


def prepare_unit_operation(args: argparse.Namespace) -> UnitOperation | Invalid:
    match args.command:
        case "create":
            raw = read_input()
            request = raw if isinstance(raw, Invalid) else parse_unit_request(raw)
            if isinstance(request, Invalid):
                return request
            identifier, created_at = uuid4(), utc_now()
            return lambda state: create_unit(state, request, identifier, created_at)
        case "list":
            named = tuple(
                FieldFilter(field, value)
                for field in UNIT_NAMED_FILTERS
                for value in (getattr(args, field) or ())
            )
            filters = parse_filters(named, tuple(args.filter or ()))
            if isinstance(filters, Invalid):
                return filters
            return lambda state: list_units(state, filters)
        case "get":
            reference = UnitReference(args.uuid)
            return lambda state: get_unit(state, reference)
        case "activate" | "deactivate":
            reference = UnitReference(args.uuid)
            target = UnitStatus.ACTIVE if args.command == "activate" else UnitStatus.INACTIVE
            return lambda state: transition_unit(state, reference, target)


def prepare_module_command(args: argparse.Namespace) -> ModuleRequest | ModuleOperation | Invalid | InvalidImage:
    match args.command:
        case "create":
            raw = read_input()
            return raw if isinstance(raw, Invalid) else parse_module_request(raw)
        case "list":
            named = tuple(FieldFilter("unit_uuid", value) for value in args.unit_uuid or ())
            filters = parse_filters(named, tuple(args.filter or ()))
            if isinstance(filters, Invalid):
                return filters
            return lambda state: list_modules(state, filters)
        case "get":
            reference = ModuleReference(args.uuid)
            return lambda state: get_module(state, reference)
        case "flash":
            firmware = parse_image(args.image)
            if isinstance(firmware, InvalidImage):
                return firmware
            reference = ModuleReference(args.uuid)
            return lambda state: flash_module(state, reference, firmware)


def prepare_tag_command(args: argparse.Namespace) -> TagRequest | TagOperation | Invalid:
    match args.command:
        case "create":
            raw = read_input()
            return raw if isinstance(raw, Invalid) else parse_tag_request(raw)
        case "list":
            filters = tuple(
                FieldFilter(field, value)
                for field in ("module_uuid", "key")
                for value in (getattr(args, field) or ())
            )
            return lambda state: list_tags(state, filters)
        case "get":
            reference = TagReference(args.uuid)
            return lambda state: get_tag(state, reference)
        case "delete":
            reference = TagReference(args.uuid)
            return lambda state: delete_tag(state, reference)


@contextmanager
def locked_data_dir(data_dir: Path) -> Iterator[None]:
    data_dir.mkdir(parents=True, exist_ok=True)
    with (data_dir / ".forge.lock").open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def run_blueprint_operation(data_dir: Path, operation: Operation) -> BlueprintResult:
    path = data_dir / "blueprints.json"
    with locked_data_dir(data_dir):
        state = read_records(path, parse_state)
        if isinstance(state, Invalid):
            return state
        result = operation(state)
        if isinstance(result, (Added, Deleted)):
            write_records(path, list(map(blueprint_json, result.state)))
        return result


def run_allocation_creation(
    data_dir: Path, path: Path, request: AllocationRequest
) -> AllocationResult:
    blueprints = read_records(data_dir / "blueprints.json", parse_state)
    if isinstance(blueprints, Invalid):
        return blueprints
    sources = plan_allocations(blueprints, request)
    if isinstance(sources, MissingBlueprint):
        return sources
    state = read_records(path, parse_allocation_state)
    if isinstance(state, Invalid):
        return state
    created_at = utc_now()
    created = tuple(create_allocation(source, uuid4(), created_at) for source in sources)
    write_records(path, list(map(stored_allocation_json, (*state, *created))))
    return AllocationsCreated(created)


def run_allocation_command(data_dir: Path, command: AllocationCommand) -> AllocationResult:
    path = data_dir / "allocations.json"
    with locked_data_dir(data_dir):
        if isinstance(command, AllocationRequest):
            return run_allocation_creation(data_dir, path, command)
        state = read_records(path, parse_allocation_state)
        if isinstance(state, Invalid):
            return state
        result = apply_allocation_command(state, command)
        if isinstance(result, (BindingAccepted, AllocationsDeleted)) and result.state != state:
            write_records(path, list(map(stored_allocation_json, result.state)))
        return result


def run_unit_operation(data_dir: Path, operation: UnitOperation) -> UnitResult:
    path = data_dir / "units.json"
    with locked_data_dir(data_dir):
        state = read_records(path, parse_unit_state)
        if isinstance(state, Invalid):
            return state
        result = operation(state)
        if isinstance(result, (Unit, UnitList, UnitChange)):
            # The module store owns new associations, so creation commits with one atomic write.
            modules = read_records(data_dir / "modules.json", parse_module_state)
            if isinstance(modules, Invalid):
                return modules
            result = project_unit_modules(result, modules)
        if isinstance(result, UnitChange):
            write_records(path, list(map(unit_json, result.state)))
        return result


def run_module_command(data_dir: Path, command: ModuleRequest | ModuleOperation) -> ModuleResult:
    path = data_dir / "modules.json"
    with locked_data_dir(data_dir):
        state = read_records(path, parse_module_state)
        if isinstance(state, Invalid):
            return state
        if isinstance(command, ModuleRequest):
            units = read_records(data_dir / "units.json", parse_unit_state)
            if isinstance(units, Invalid):
                return units
            result = create_module(state, units, command, uuid4(), utc_now())
        else:
            result = command(state)
        if isinstance(result, ModuleChange):
            write_records(path, list(map(module_json, result.state)))
        return result


def run_tag_command(data_dir: Path, command: TagRequest | TagOperation) -> TagResult:
    path = data_dir / "tags.json"
    with locked_data_dir(data_dir):
        state = read_records(path, parse_tag_state)
        if isinstance(state, Invalid):
            return state
        if isinstance(command, TagRequest):
            modules = read_records(data_dir / "modules.json", parse_module_state)
            if isinstance(modules, Invalid):
                return modules
            result = create_tag(state, modules, command, uuid4(), utc_now())
        else:
            result = command(state)
        if isinstance(result, (TagCreated, TagDeleted)):
            write_records(path, list(map(tag_json, result.state)))
        return result


def read_yaml_file(path: Path) -> str | ConfigurationError:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError, ValueError) as error:
        return ConfigurationError(f"Could not read {path}: {error}")


def check_plugins(names: tuple[str, ...], arguments: list[str]) -> ConfigurationError | None:
    if not names:
        return None
    parser = ArgumentParser()
    parser.add_argument("--data-dir", type=Path)
    try:
        options, _ = parser.parse_known_args(arguments)
        for name in names:
            if (
                options.data_dir is None or Path(name).name != name or name in ("", "..")
                or not (options.data_dir / "plugins" / name).is_dir()
            ):
                return ConfigurationError(f"Unregistered plugin {name!r}")
    except (ArgumentError, OSError) as error:
        return ConfigurationError(f"Could not check plugin registration: {error}")
    return None


def load_configuration(
    config_path: Path | None, arguments: list[str],
) -> Configuration | ConfigurationError:
    if config_path is None:
        return Configuration(NoRulesFile(), ())
    source = read_yaml_file(config_path)
    if isinstance(source, ConfigurationError):
        return source
    config = parse_configuration(source)
    if isinstance(config, ConfigurationError):
        return config
    error = check_plugins(config.enabled_plugins, arguments)
    return error if error is not None else config


def check_access(
    caller: Caller, operation: ProtectedOperation, rules_file: RulesFile | NoRulesFile,
) -> Forbidden | ConfigurationError | None:
    if caller.scope is Scope.SYSTEM or isinstance(rules_file, NoRulesFile):
        return authorize(caller, operation, ())
    source = read_yaml_file(rules_file.path)
    if isinstance(source, ConfigurationError):
        return source
    rules = parse_access_rules(source)
    if isinstance(rules, ConfigurationError):
        return rules
    return authorize(caller, operation, rules)


def observe_rules_file(rules_file: RulesFile | NoRulesFile) -> RulesFileFormat:
    if isinstance(rules_file, NoRulesFile):
        return RulesFileFormat.NOT_CONFIGURED
    path = rules_file.path
    try:
        if not path.is_file():
            return RulesFileFormat.MISSING
        file_format = rules_extension_format(path)
        if file_format is not RulesFileFormat.UNKNOWN:
            return file_format
        with path.open(encoding="utf-8", errors="replace") as source:
            return next(
                (rules_content_format(line) for line in source if line.strip()),
                RulesFileFormat.UNKNOWN,
            )
    except OSError:
        return RulesFileFormat.UNREADABLE


def read_schema(path: Path) -> StoredSchema | SchemaNotFound | Invalid:
    try:
        return parse_stored_schema(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return SchemaNotFound()


def run_schema_command(data_dir: Path, action: SchemaAction) -> SchemaResult:
    path = data_dir / "schema_version"
    if action is SchemaAction.VERSION:
        schema = read_schema(path)
        return inspect_schema(schema) if isinstance(schema, StoredSchema) else schema
    if action is SchemaAction.UPGRADE and not data_dir.exists():
        return SchemaNotFound()
    with locked_data_dir(data_dir):
        if action is SchemaAction.INIT:
            if path.exists():
                return SchemaAlreadyExists()
            write_text(path, str(SCHEMA_HEAD))
            return SchemaChange.CREATED
        schema = read_schema(path)
        if not isinstance(schema, StoredSchema):
            return schema
        result = upgrade_schema(schema)
        if result is SchemaChange.UPGRADED:
            write_text(path, str(SCHEMA_HEAD))
        return result


def run_command(
    arguments: list[str], revision: Revision, caller: Caller, rules_file: RulesFile | NoRulesFile,
) -> CommandResult | VersionDiscovery:
    args = parse_args(arguments)
    if isinstance(args, (UnknownCommand, VersionDiscovery)):
        return args
    match args.resource:
        case "allocation":
            command = prepare_allocation_command(args, revision)
            if isinstance(command, (Invalid, InvalidBindingOperation, RevisionTooLow)):
                return command
            return run_allocation_command(args.data_dir, command)
        case "unit":
            unit_operation = prepare_unit_operation(args)
            if isinstance(unit_operation, Invalid):
                return unit_operation
            return run_unit_operation(args.data_dir, unit_operation)
        case "module":
            module_command = prepare_module_command(args)
            if isinstance(module_command, (Invalid, InvalidImage)):
                return module_command
            return run_module_command(args.data_dir, module_command)
        case "tag":
            tag_command = prepare_tag_command(args)
            if isinstance(tag_command, Invalid):
                return tag_command
            return run_tag_command(args.data_dir, tag_command)
        case "ledger":
            return run_unit_operation(args.data_dir, ledger_capabilities)
        case "check":
            return rules_readiness(observe_rules_file(rules_file))
        case "schema":
            return run_schema_command(args.data_dir, args.schema_action)
        case "blueprint":
            if args.protected_operation is not None:
                error = check_access(caller, args.protected_operation, rules_file)
                if error is not None:
                    return error
            operation = prepare_operation(args, revision)
            if isinstance(operation, (Invalid, RevisionTooLow)):
                return operation
            return run_blueprint_operation(args.data_dir, operation)


def run(arguments: list[str]) -> RevisionResponse | VersionDiscovery | ConfigurationError:
    try:
        options, remaining = parse_administration_args(arguments)
    except ArgumentError as error:
        negotiation = parse_revision_args(arguments)
        if isinstance(negotiation, (MalformedRevision, UnsupportedRevision)):
            return RevisionResponse(MIN_REVISION, negotiation)
        revision, _ = negotiation
        return RevisionResponse(revision, Invalid((str(error),)))

    config = load_configuration(options.config, remaining)
    if isinstance(config, ConfigurationError):
        return config
    rules_file = config.rules_file if options.rules_file is None else RulesFile(options.rules_file)

    negotiation = parse_revision_args(remaining)
    if isinstance(negotiation, (MalformedRevision, UnsupportedRevision)):
        return RevisionResponse(MIN_REVISION, negotiation)
    revision, remaining = negotiation
    caller = parse_caller(options.scope, options.role)
    if isinstance(caller, Invalid):
        return RevisionResponse(revision, caller)
    try:
        result = run_command(remaining, revision, caller, rules_file)
    except (ArgumentError, OSError, UnicodeError) as error:
        result = Invalid((str(error),))
    if isinstance(result, VersionDiscovery):
        return result
    return RevisionResponse(revision, result)


def render_command(result: CommandResult, revision: Revision) -> tuple[int, dict]:
    project_allocation = (
        allocation_with_tenant_json if Feature.TENANT_ID_IN_BIND.available_at(revision)
        else allocation_json
    )
    match result:
        case MalformedRevision(detail):
            return 1, {"error": "parse_error", "detail": detail}
        case UnsupportedRevision(value):
            return 1, {"error": "unsupported_revision", "detail": f"Unsupported revision {value!r}"}
        case RevisionTooLow(feature):
            description, minimum = feature.value
            return 1, {"error": "revision_too_low", "detail": f"{description} requires revision {minimum}"}
        case Invalid(violations):
            return 1, {"error": "validation_error", "detail": "; ".join(violations)}
        case ConfigurationError(detail):
            return render_configuration_error(detail)
        case Forbidden(detail):
            return 1, {"error": "forbidden", "detail": detail}
        case Readiness() as readiness:
            return int(readiness.status is CheckResult.FAIL), {
                "status": readiness.status.value,
                "checks": [
                    {"name": check.name, "detail": check.detail, "result": check.result.value}
                    for check in readiness.checks
                ],
            }
        case SchemaAlreadyExists():
            return 1, {"error": "conflict", "detail": "Schema already exists"}
        case SchemaNotFound():
            return 1, {"error": "not_found", "detail": "Schema has not been initialized"}
        case SchemaVersion(version):
            return 0, {"version": str(version)}
        case SchemaChange.CREATED:
            return 0, {"status": result.value}
        case SchemaChange.UPGRADED | SchemaChange.UP_TO_DATE:
            return 0, {"status": result.value, "version": str(SCHEMA_HEAD)}
        case Conflict(name):
            return 1, {"error": "conflict", "detail": f'Blueprint name "{name}" already exists'}
        case MissingIdentifier(identifier):
            return 1, {"error": "not_found", "detail": f'Blueprint "{identifier}" was not found'}
        case MissingNames(names):
            return 1, {"error": "not_found", "detail": list(names)}
        case MissingBlueprint(name):
            return 1, {"error": "not_found", "detail": f'Blueprint "{name}" was not found'}
        case MissingAllocation(identifier):
            return 1, {"error": "not_found", "detail": f'Allocation "{identifier}" was not found'}
        case MissingUnit(UnitReference(identifier)):
            return 1, {"error": "not_found", "detail": f'Unit "{identifier}" was not found'}
        case MissingModule(ModuleReference(identifier)):
            return 1, {"error": "not_found", "detail": f'Module "{identifier}" was not found'}
        case MissingTag(TagReference(identifier)):
            return 1, {"error": "not_found", "detail": f'Tag "{identifier}" was not found'}
        case InvalidImage():
            return 1, {"error": "invalid_image", "detail": "Firmware image must be a lowercase UUID"}
        case UnknownImage(FirmwareImage(identifier)):
            return 1, {"error": "flash_failed", "detail": f'Firmware image "{identifier}" was not found'}
        case DuplicateTag(module_uuid, key):
            return 1, {"error": "conflict", "detail": f'Module "{module_uuid}" already has tag key "{key}"'}
        case UnknownCommand(resource, command):
            return 1, {"error": "unknown_command", "detail": f'Unknown command "{resource} {command}"'}
        case InvalidUnitTransition(UnitReference(identifier), status):
            return 1, {"error": "invalid_transition", "detail": f'Unit "{identifier}" is already {status.value}'}
        case InvalidBindingOperation(identifier):
            return 1, {"error": "invalid_operation", "detail": f'Operation for allocation "{identifier}" must be add or remove'}
        case DuplicateAssignment(assignment):
            return 1, {"error": "duplicate_assignment", "detail": f'Assignment "{assignment}" already has bound allocations'}
        case Added(_, blueprint) | (Blueprint() as blueprint):
            return 0, blueprint_json(blueprint)
        case Deleted(_, count) | AllocationsDeleted(_, count):
            return 0, {"deleted": count}
        case BindingAccepted():
            return 0, {"status": "accepted"}
        case Allocation() as allocation:
            return 0, project_allocation(allocation)
        case AllocationList(allocations):
            return 0, {"allocations": list(map(project_allocation, allocations))}
        case AllocationsCreated(allocations):
            return 0, {"allocations": list(map(allocation_json, allocations))}
        case UnitChange(_, unit) | (Unit() as unit):
            return 0, unit_json(unit)
        case UnitList(units):
            return 0, {"units": list(map(unit_json, units))}
        case ModuleChange(_, module) | (Module() as module):
            return 0, module_json(module)
        case ModuleList(modules):
            return 0, {"modules": list(map(module_json, modules))}
        case TagCreated(_, tag) | (Tag() as tag):
            return 0, tag_json(tag)
        case TagList(tags):
            return 0, {"tags": list(map(tag_json, tags))}
        case TagDeleted():
            return 0, {"deleted": 1}
        case LedgerCapabilities(capabilities):
            return 0, {"capabilities": sorted(capabilities)}
        case tuple() as blueprints:
            return 0, {"blueprints": list(map(blueprint_json, blueprints))}


def render_configuration_error(detail: str) -> tuple[int, dict]:
    return 1, {"error": "configuration_error", "detail": detail}


def render(response: RevisionResponse | VersionDiscovery | ConfigurationError) -> tuple[int, dict]:
    if isinstance(response, ConfigurationError):
        return render_configuration_error(response.detail)
    if isinstance(response, VersionDiscovery):
        return 0, {"max_revision": str(MAX_REVISION), "min_revision": str(MIN_REVISION)}
    code, fields = render_command(response.result, response.revision)
    return code, {"revision": str(response.revision), **fields}


def main() -> int:
    sys.set_int_max_str_digits(0)
    code, payload = render(run(sys.argv[1:]))
    print(json.dumps(payload))
    return code


if __name__ == "__main__":
    sys.exit(main())
