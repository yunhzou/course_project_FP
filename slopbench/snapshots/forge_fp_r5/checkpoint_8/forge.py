from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum
from itertools import groupby
from pathlib import Path
from typing import Callable, TypeVar, cast
from uuid import UUID, uuid4

import yaml


class ErrorKind(str, Enum):
    VALIDATION = "validation_error"
    NOT_FOUND = "not_found"
    CONFLICT = "conflict"
    INVALID_OPERATION = "invalid_operation"
    INVALID_TRANSITION = "invalid_transition"
    DUPLICATE_ASSIGNMENT = "duplicate_assignment"
    INVALID_IMAGE = "invalid_image"
    FLASH_FAILED = "flash_failed"
    UNKNOWN_COMMAND = "unknown_command"
    PARSE = "parse_error"
    UNSUPPORTED_REVISION = "unsupported_revision"
    REVISION_TOO_LOW = "revision_too_low"
    CONFIGURATION = "configuration_error"
    FORBIDDEN = "forbidden"


@dataclass(frozen=True)
class Error:
    kind: ErrorKind
    detail: str


def validation_error(detail: str) -> Error:
    return Error(ErrorKind.VALIDATION, detail)


def configuration_error(detail: str) -> Error:
    return Error(ErrorKind.CONFIGURATION, detail)


class Revision(Enum):
    V1_0 = (1, 0)
    V1_1 = (1, 1)
    V1_2 = (1, 2)

    @property
    def text(self) -> str:
        major, minor = self.value
        return f"{major}.{minor}"


MIN_REVISION = min(Revision, key=lambda revision: revision.value)
MAX_REVISION = max(Revision, key=lambda revision: revision.value)


class Feature(Enum):
    BLUEPRINT_NAME = (Revision.V1_2, "blueprint get-by-name")
    BIND_TENANT = (Revision.V1_1, "tenant_id in allocation bind")

    def available(self, revision: Revision) -> bool:
        minimum, _ = self.value
        return revision.value >= minimum.value

    def unavailable(self) -> Error:
        minimum, description = self.value
        return Error(ErrorKind.REVISION_TOO_LOW, f"{description} requires revision {minimum.text}")


@dataclass(frozen=True)
class Requirement:
    resource_type: str
    resource_count: int


@dataclass(frozen=True)
class ConstrainedRequirement(Requirement):
    capabilities: tuple[str, ...]


@dataclass(frozen=True)
class BlueprintSpec:
    name: str
    requirement_sets: tuple[Requirement, ...]


@dataclass(frozen=True)
class Blueprint:
    uuid: UUID
    spec: BlueprintSpec
    created_at: datetime


@dataclass(frozen=True)
class Create:
    blueprint: Blueprint


@dataclass(frozen=True)
class ListBlueprints:
    pass


@dataclass(frozen=True)
class GetBlueprintByUuid:
    uuid: UUID


@dataclass(frozen=True)
class GetBlueprintByName:
    name: str


@dataclass(frozen=True)
class Delete:
    identifier: str


@dataclass(frozen=True)
class DeleteNames:
    names: tuple[str, ...]


@dataclass(frozen=True)
class Deleted:
    count: int


@dataclass(frozen=True)
class Change:
    state: tuple[Blueprint, ...]
    response: Blueprint | Deleted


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
    blueprint_name: str
    requirement_set_index: int
    binding_status: str
    assignment: Unassigned | Assigned
    created_at: datetime
    tenant: NoTenant | TenantId = NoTenant()


@dataclass(frozen=True)
class CreateAllocations:
    blueprint_name: str


@dataclass(frozen=True)
class ListAllocations:
    filters: tuple[Callable[[Allocation], bool], ...]


@dataclass(frozen=True)
class GetAllocation:
    identifier: str


class BindingOperation(Enum):
    ADD = "add"
    REMOVE = "remove"


@dataclass(frozen=True)
class BindAllocations:
    assignment: Assigned
    operations: tuple[tuple[str, BindingOperation], ...]
    tenant: NoTenant | TenantId


@dataclass(frozen=True)
class DeleteAllocationsByAssignment:
    assignment: Assigned


@dataclass(frozen=True)
class DeleteAllocationsByIds:
    identifiers: tuple[str, ...]


@dataclass(frozen=True)
class Accepted:
    pass


@dataclass(frozen=True)
class Allocations:
    records: tuple[Allocation, ...]


@dataclass(frozen=True)
class CreatedAllocations(Allocations):
    pass


@dataclass(frozen=True)
class AllocationChange:
    state: tuple[Allocation, ...]
    response: Accepted | Deleted


@dataclass(frozen=True)
class UnitSpec:
    category: str
    manufacturer: str
    host: str
    capacity: int
    capabilities: frozenset[str]


@dataclass(frozen=True)
class TopLevel:
    pass


@dataclass(frozen=True)
class ParentReference:
    identifier: str


UnitParent = TopLevel | ParentReference


class UnitStatus(Enum):
    ACTIVE = "active"
    INACTIVE = "inactive"


@dataclass(frozen=True)
class Unit:
    uuid: UUID
    spec: UnitSpec
    status: UnitStatus
    parent: UnitParent
    module_uuids: tuple[UUID, ...]
    created_at: datetime

    @property
    def reserved_capacity(self) -> int:
        return self.spec.capacity if self.status is UnitStatus.INACTIVE else 0


@dataclass(frozen=True)
class CreateUnit:
    spec: UnitSpec
    parent: UnitParent


@dataclass(frozen=True)
class ScalarFilter:
    field: str
    value: str


@dataclass(frozen=True)
class ListUnits:
    filters: tuple[ScalarFilter, ...]


@dataclass(frozen=True)
class GetUnit:
    identifier: str


@dataclass(frozen=True)
class TransitionUnit:
    identifier: str
    target: UnitStatus


@dataclass(frozen=True)
class ListCapabilities:
    pass


@dataclass(frozen=True)
class Units:
    records: tuple[Unit, ...]


@dataclass(frozen=True)
class CreatedUnit:
    unit: Unit


@dataclass(frozen=True)
class UnitChange:
    state: Units
    unit: Unit


@dataclass(frozen=True)
class LedgerCapabilities:
    names: frozenset[str]


@dataclass(frozen=True)
class NoFirmware:
    pass


@dataclass(frozen=True)
class FirmwareImage:
    uuid: UUID


@dataclass(frozen=True)
class Module:
    uuid: UUID
    unit_uuid: UUID
    component_type: str
    firmware: NoFirmware | FirmwareImage
    created_at: datetime


@dataclass(frozen=True)
class CreateModule:
    unit_identifier: str
    component_type: str
    firmware: NoFirmware | FirmwareImage


@dataclass(frozen=True)
class ListModules:
    filters: tuple[ScalarFilter, ...]


@dataclass(frozen=True)
class GetModule:
    identifier: str


@dataclass(frozen=True)
class FlashModule:
    identifier: str
    image: FirmwareImage


@dataclass(frozen=True)
class Modules:
    records: tuple[Module, ...]


@dataclass(frozen=True)
class ModuleChange:
    state: Modules
    response: Module


@dataclass(frozen=True)
class Tag:
    uuid: UUID
    module_uuid: UUID
    key: str
    value: str
    created_at: datetime


@dataclass(frozen=True)
class CreateTag:
    module_identifier: str
    key: str
    value: str


@dataclass(frozen=True)
class ListTags:
    filters: tuple[ScalarFilter, ...]


@dataclass(frozen=True)
class GetTag:
    identifier: str


@dataclass(frozen=True)
class DeleteTag:
    identifier: str


@dataclass(frozen=True)
class Tags:
    records: tuple[Tag, ...]


@dataclass(frozen=True)
class TagChange:
    state: Tags
    response: Tag | Deleted


State = tuple[Blueprint, ...]


@dataclass(frozen=True)
class Blueprints:
    records: State


class Scope(Enum):
    PROJECT = "project"
    SYSTEM = "system"


class ProtectedOperation(Enum):
    CREATE = "blueprint:create"
    DELETE = "blueprint:delete"


@dataclass(frozen=True)
class NoRules:
    pass


@dataclass(frozen=True)
class RulesFile:
    path: Path


RulesSource = NoRules | RulesFile


@dataclass(frozen=True)
class Configuration:
    rules: RulesSource
    enabled_plugins: tuple[str, ...]


@dataclass(frozen=True)
class Caller:
    scope: Scope
    role: str | None


@dataclass(frozen=True)
class AccessRule:
    operation: ProtectedOperation
    role: str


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


@dataclass(frozen=True)
class CheckReadiness:
    rules: RulesSource


class SchemaCommand(Enum):
    INIT = "init"
    VERSION = "version"
    UPGRADE = "upgrade"


@dataclass(frozen=True)
class UninitializedSchema:
    pass


@dataclass(frozen=True)
class SchemaVersion:
    number: int


SCHEMA_HEAD = SchemaVersion(1)


@dataclass(frozen=True)
class SchemaCreated:
    pass


class SchemaUpgrade(Enum):
    UP_TO_DATE = "up_to_date"
    UPGRADED = "upgraded"


@dataclass(frozen=True)
class SchemaChange:
    version: SchemaVersion
    response: SchemaCreated | SchemaUpgrade


BlueprintOperation = (
    Create | ListBlueprints | GetBlueprintByUuid | GetBlueprintByName | Delete | DeleteNames
)
AllocationEdit = BindAllocations | DeleteAllocationsByAssignment | DeleteAllocationsByIds
AllocationOperation = CreateAllocations | ListAllocations | GetAllocation | AllocationEdit
UnitOperation = CreateUnit | ListUnits | GetUnit | TransitionUnit | ListCapabilities
ModuleOperation = CreateModule | ListModules | GetModule | FlashModule
TagOperation = CreateTag | ListTags | GetTag | DeleteTag
StoreOperation = (
    BlueprintOperation | AllocationOperation | UnitOperation | ModuleOperation | TagOperation | SchemaCommand
)
Operation = StoreOperation | CheckReadiness
Response = (
    Blueprint | Blueprints | Deleted | Allocation | Allocations | Accepted
    | Unit | Units | CreatedUnit | LedgerCapabilities | Module | Modules | Tag | Tags | Error
    | Readiness | SchemaCreated | SchemaVersion | SchemaUpgrade
)
Record = TypeVar("Record")
IdentifiedRecord = TypeVar("IdentifiedRecord", bound=Unit | Module | Tag)
UUID_TEXT = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
REVISION_TEXT = re.compile(r"([0-9]+)\.([0-9]+)")


def decode_yaml(raw: bytes, path: Path) -> object | Error:
    try:
        return yaml.safe_load(raw)
    except (yaml.YAMLError, ValueError, OverflowError, RecursionError) as error:
        return configuration_error(f"Cannot parse YAML in {path}: {error}")


def parse_configuration(raw: object) -> Configuration | Error:
    if raw is None:
        return Configuration(NoRules(), ())
    if not isinstance(raw, Mapping):
        return configuration_error("Configuration must be a YAML mapping")
    rules: RulesSource = NoRules()
    if "rules_file" in raw:
        value = raw["rules_file"]
        if not isinstance(value, str) or not value or "\x00" in value:
            return configuration_error("rules_file must be a non-empty string path")
        rules = RulesFile(Path(value))
    plugins = raw.get("enabled_plugins", [])
    if not isinstance(plugins, list) or any(not isinstance(name, str) for name in plugins):
        return configuration_error("enabled_plugins must be a list of strings")
    return Configuration(rules, tuple(plugins))


def find_unregistered_plugin(
    enabled: tuple[str, ...], registered: frozenset[str]
) -> Error | None:
    name = next((name for name in enabled if name not in registered), None)
    return configuration_error(f"Unregistered plugin {name!r}") if name is not None else None


def parse_caller(scope: str | None, role: str | None) -> Caller | Error:
    try:
        return Caller(Scope.PROJECT if scope is None else Scope(scope), role)
    except ValueError:
        return validation_error(f"Unrecognized authorization scope {scope!r}")


def policy_for(scope: Scope, rules: RulesSource) -> RulesSource | Error:
    if scope is Scope.SYSTEM:
        return Error(ErrorKind.FORBIDDEN, "System scope is unsupported for protected operations")
    return rules


def parse_access_rules(raw: object) -> tuple[AccessRule, ...] | Error:
    if raw is None:
        return ()
    if not isinstance(raw, Mapping):
        return configuration_error("Access rules must be a YAML mapping")
    rules: tuple[AccessRule, ...] = ()
    for operation in ProtectedOperation:
        if operation.value not in raw:
            continue
        role = raw[operation.value]
        if not isinstance(role, str):
            return configuration_error(f"Access rule for {operation.value!r} must be a role string")
        rules += (AccessRule(operation, role),)
    return rules


def authorize_role(
    operation: ProtectedOperation, role: str | None, rules: tuple[AccessRule, ...]
) -> Error | None:
    rule = next((rule for rule in rules if rule.operation is operation), None)
    if rule is not None and role != rule.role:
        return Error(ErrorKind.FORBIDDEN, f"The caller requires role {rule.role!r} for {operation.value}")
    return None


class RulesFormat(Enum):
    YAML = "YAML"
    JSON = "JSON"
    UNKNOWN = "unknown"


def rules_format_from_extension(path: Path) -> RulesFormat:
    match path.suffix.lower():
        case ".yaml" | ".yml":
            return RulesFormat.YAML
        case ".json":
            return RulesFormat.JSON
        case _:
            return RulesFormat.UNKNOWN


def rules_format_from_contents(raw: bytes) -> RulesFormat:
    text = raw.decode("utf-8-sig", errors="replace")
    return RulesFormat.JSON if text.lstrip().startswith("{") else RulesFormat.UNKNOWN


def rules_readiness(result: CheckResult, detail: str) -> Readiness:
    return Readiness((ReadinessCheck("rules_file_format", result, detail),))


def rules_format_readiness(file_format: RulesFormat) -> Readiness:
    match file_format:
        case RulesFormat.YAML:
            return rules_readiness(CheckResult.PASS, "Rules file is classified as YAML")
        case RulesFormat.JSON:
            return rules_readiness(CheckResult.FAIL, "JSON rules files are unsupported")
        case RulesFormat.UNKNOWN:
            return rules_readiness(CheckResult.FAIL, "Rules file format is unrecognized")


def parse_schema_version(raw: bytes) -> SchemaVersion | Error:
    version = raw.strip()
    if re.fullmatch(rb"-?[0-9]+", version) is None:
        return validation_error("Stored schema version must be an integer")
    return SchemaVersion(int(version))


def apply_schema(
    command: SchemaCommand, stored: UninitializedSchema | SchemaVersion | Error
) -> SchemaVersion | SchemaUpgrade | SchemaChange | Error:
    if command is SchemaCommand.INIT:
        if isinstance(stored, UninitializedSchema):
            return SchemaChange(SCHEMA_HEAD, SchemaCreated())
        return Error(ErrorKind.CONFLICT, "Schema is already initialized")
    if isinstance(stored, UninitializedSchema):
        return Error(ErrorKind.NOT_FOUND, "Schema has not been initialized")
    if isinstance(stored, Error):
        return stored
    if command is SchemaCommand.VERSION:
        return stored if stored.number > 0 else validation_error("Stored schema version is below 1")
    if stored.number < SCHEMA_HEAD.number:
        return SchemaChange(SCHEMA_HEAD, SchemaUpgrade.UPGRADED)
    if stored == SCHEMA_HEAD:
        return SchemaUpgrade.UP_TO_DATE
    return validation_error("Stored schema version is newer than the supported schema")


def parse_revision(value: str) -> Revision | Error:
    if value == "latest":
        return MAX_REVISION
    match = REVISION_TEXT.fullmatch(value)
    if match is None:
        return Error(ErrorKind.PARSE, f"Expected <major>.<minor> or latest for --revision, got {value!r}")
    normalized = ".".join(component.lstrip("0") or "0" for component in match.groups())
    return next(
        (revision for revision in Revision if revision.text == normalized),
        Error(ErrorKind.UNSUPPORTED_REVISION, f"Unsupported revision {normalized!r}"),
    )


def parse_blueprint_lookup(
    identifier: str, revision: Revision
) -> GetBlueprintByUuid | GetBlueprintByName | Error:
    if UUID_TEXT.fullmatch(identifier):
        return GetBlueprintByUuid(UUID(identifier))
    feature = Feature.BLUEPRINT_NAME
    return GetBlueprintByName(identifier) if feature.available(revision) else feature.unavailable()


def parse_requirement(raw: object, index: int) -> Requirement | tuple[str, ...]:
    path = f"requirement_sets[{index}]"
    if not isinstance(raw, dict):
        return (f"{path} must be an object",)

    resource_type = raw.get("resource_type")
    resource_count = raw.get("resource_count")
    capabilities = raw.get("capabilities")
    unsupported = raw.keys() - {"resource_type", "resource_count", "capabilities"}
    errors = tuple(f"{path} contains unsupported key {key!r}" for key in sorted(unsupported))
    if not isinstance(resource_type, str):
        errors += (f"{path}.resource_type must be present and a string",)
    if type(resource_count) is not int or resource_count < 1:
        errors += (f"{path}.resource_count must be present and a positive integer",)
    if "capabilities" in raw and (
        not isinstance(capabilities, list)
        or not all(isinstance(item, str) for item in capabilities)
    ):
        errors += (f"{path}.capabilities must be an array of strings",)
    if errors:
        return errors
    if isinstance(capabilities, list):
        return ConstrainedRequirement(
            cast(str, resource_type), cast(int, resource_count), tuple(capabilities)
        )
    return Requirement(cast(str, resource_type), cast(int, resource_count))


def parse_spec(raw: object) -> BlueprintSpec | Error:
    if not isinstance(raw, dict):
        return validation_error("Blueprint input must be a JSON object")

    name = raw.get("name")
    requirement_sets = raw.get("requirement_sets")
    name_errors = () if isinstance(name, str) and name else (
        "name must be present and a non-empty string",
    )
    if not isinstance(requirement_sets, list) or not requirement_sets:
        errors = name_errors + ("requirement_sets must be present and a non-empty array",)
        return validation_error(". ".join(errors))

    parsed = tuple(parse_requirement(item, index) for index, item in enumerate(requirement_sets))
    errors = name_errors + tuple(
        message for item in parsed if isinstance(item, tuple) for message in item
    )
    if errors:
        return validation_error(". ".join(errors))
    return BlueprintSpec(
        cast(str, name), tuple(item for item in parsed if isinstance(item, Requirement))
    )


def decode_json(raw: bytes) -> object | Error:
    def reject_constant(token: str) -> None:
        raise ValueError(f"{token} is not a JSON constant")

    try:
        return json.loads(raw, parse_constant=reject_constant)
    except (ValueError, RecursionError):
        return validation_error("Input is not valid JSON")


def timestamp_text(timestamp: datetime) -> str:
    return timestamp.isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_identity(
    identifier: object, timestamp: object, label: str
) -> tuple[UUID, datetime] | Error:
    if not isinstance(identifier, str) or not isinstance(timestamp, str):
        return validation_error(f"Stored {label} requires a UUID and creation timestamp")
    invalid_identity = validation_error(f"Stored {label} has an invalid UUID or creation timestamp")
    try:
        uuid = UUID(identifier)
        created_at = datetime.fromisoformat(timestamp)
    except ValueError:
        return invalid_identity
    if uuid.version != 4 or str(uuid) != identifier or not timestamp.endswith("Z") or (
        timestamp_text(created_at) != timestamp
    ):
        return invalid_identity
    return uuid, created_at


def parse_record(raw: object) -> Blueprint | Error:
    if not isinstance(raw, dict):
        return validation_error("Stored blueprint must be an object")
    spec = parse_spec(raw)
    if isinstance(spec, Error):
        return spec
    identity = parse_identity(raw.get("uuid"), raw.get("created_at"), "blueprint")
    if isinstance(identity, Error):
        return identity
    uuid, created_at = identity
    return Blueprint(uuid, spec, created_at)


def parse_allocation_request(raw: object) -> CreateAllocations | Error:
    if not isinstance(raw, dict):
        return validation_error("Allocation input must be a JSON object")
    name = raw.get("blueprint_name")
    if not isinstance(name, str) or not name:
        return validation_error("blueprint_name must be present and a non-empty string")
    return CreateAllocations(name)


def parse_tenant_id(value: object) -> TenantId | Error:
    return TenantId(value) if isinstance(value, str) else validation_error("tenant_id must be a string")


def parse_binding_tenant(raw: Mapping[str, object], revision: Revision) -> NoTenant | TenantId | Error:
    if "tenant_id" not in raw:
        return NoTenant()
    feature = Feature.BIND_TENANT
    return parse_tenant_id(raw["tenant_id"]) if feature.available(revision) else feature.unavailable()


def parse_binding_request(raw: object, revision: Revision) -> BindAllocations | Error:
    if not isinstance(raw, dict):
        return validation_error("Binding input must be a JSON object")
    tenant = parse_binding_tenant(raw, revision)
    if isinstance(tenant, Error):
        return tenant
    assignment_id = raw.get("assignment_id")
    if not isinstance(assignment_id, str) or not assignment_id:
        return validation_error("assignment_id must be present and a non-empty string")
    allocations = raw.get("allocations")
    if not isinstance(allocations, dict) or not allocations:
        return validation_error("allocations must be present and a non-empty object")
    invalid_operation = Error(
        ErrorKind.INVALID_OPERATION, "Allocation operations must be 'add' or 'remove'"
    )
    if any(not isinstance(operation, str) for operation in allocations.values()):
        return invalid_operation
    try:
        operations = tuple(
            (identifier, BindingOperation(operation))
            for identifier, operation in allocations.items()
        )
    except ValueError:
        return invalid_operation
    return BindAllocations(Assigned(assignment_id), operations, tenant)


def parse_allocation(raw: object) -> Allocation | Error:
    if not isinstance(raw, dict):
        return validation_error("Stored allocation must be an object")
    name = raw.get("blueprint_name")
    index = raw.get("requirement_set_index")
    status = raw.get("binding_status")
    assignment_id = raw.get("assignment_id")
    if not (
        isinstance(name, str)
        and name
        and type(index) is int
        and index >= 0
        and isinstance(status, str)
        and "assignment_id" in raw
        and (assignment_id is None or isinstance(assignment_id, str))
    ):
        return validation_error("Stored allocation has invalid requirement or binding fields")
    timestamp = raw.get("created_at")
    if isinstance(timestamp, str) and timestamp.endswith("+00:00"):
        timestamp = timestamp[:-6] + "Z"
    identity = parse_identity(raw.get("uuid"), timestamp, "allocation")
    if isinstance(identity, Error):
        return identity
    uuid, created_at = identity
    assignment = Unassigned() if assignment_id is None else Assigned(assignment_id)
    tenant_id = raw.get("tenant_id")
    tenant = NoTenant() if tenant_id is None else parse_tenant_id(tenant_id)
    if isinstance(tenant, Error):
        return tenant
    return Allocation(uuid, name, index, status, assignment, created_at, tenant)


def parse_records(
    raw: bytes, parse: Callable[[object], Record | Error], label: str
) -> tuple[Record, ...] | Error:
    decoded = decode_json(raw)
    if not isinstance(decoded, list):
        return validation_error(f"Stored {label} must be a valid JSON array")
    records = tuple(map(parse, decoded))
    error = next((record for record in records if isinstance(record, Error)), None)
    return error if error is not None else cast(tuple[Record, ...], records)


def parse_state(raw: bytes) -> State | Error:
    return parse_records(raw, parse_record, "blueprints")


def parse_allocations(raw: bytes) -> tuple[Allocation, ...] | Error:
    return parse_records(raw, parse_allocation, "allocations")


def parse_capabilities(raw: object) -> frozenset[str] | Error:
    if isinstance(raw, list) and all(isinstance(value, str) for value in raw):
        return frozenset(raw)
    return validation_error("capabilities must be an array of strings")


def parse_unit_spec(raw: dict[str, object]) -> UnitSpec | Error:
    category = raw.get("category")
    manufacturer = raw.get("manufacturer")
    host = raw.get("host")
    capacity = raw.get("capacity")
    capabilities = parse_capabilities(raw.get("capabilities", []))
    errors = tuple(
        f"{field} must be present and a non-empty string"
        for field, value in (("category", category), ("manufacturer", manufacturer), ("host", host))
        if not isinstance(value, str) or not value
    )
    if type(capacity) is not int or capacity < 0:
        errors += ("capacity must be present and a non-negative integer",)
    if isinstance(capabilities, Error):
        errors += (capabilities.detail,)
    if errors:
        return validation_error(". ".join(errors))
    return UnitSpec(
        cast(str, category), cast(str, manufacturer), cast(str, host), cast(int, capacity),
        cast(frozenset[str], capabilities),
    )


def parse_unit_parent(value: object) -> ParentReference | Error:
    if isinstance(value, str) and value:
        return ParentReference(value)
    return validation_error("parent_uuid must be a non-empty string")


def parse_unit_request(raw: object) -> CreateUnit | Error:
    if not isinstance(raw, dict):
        return validation_error("Unit input must be a JSON object")
    spec = parse_unit_spec(raw)
    parent = parse_unit_parent(raw["parent_uuid"]) if "parent_uuid" in raw else TopLevel()
    errors = tuple(result.detail for result in (spec, parent) if isinstance(result, Error))
    errors += tuple(
        f"{field} is system-assigned"
        for field in ("uuid", "status", "module_uuids", "created_at")
        if field in raw
    )
    if errors:
        return validation_error(". ".join(errors))
    return CreateUnit(cast(UnitSpec, spec), cast(UnitParent, parent))


def parse_module_uuids(raw: object) -> tuple[UUID, ...] | Error:
    invalid = validation_error("Stored unit module_uuids must be an array of UUIDs")
    if not isinstance(raw, list) or not all(isinstance(value, str) for value in raw):
        return invalid
    try:
        return tuple(sorted(UUID(value) for value in raw))
    except ValueError:
        return invalid


def parse_unit(raw: object) -> Unit | Error:
    if not isinstance(raw, dict):
        return validation_error("Stored unit must be an object")
    spec = parse_unit_spec(raw)
    if isinstance(spec, Error):
        return spec
    identity = parse_identity(raw.get("uuid"), raw.get("created_at"), "unit")
    if isinstance(identity, Error):
        return identity
    uuid, created_at = identity
    parent_uuid = raw.get("parent_uuid")
    parent = TopLevel() if parent_uuid is None else parse_unit_parent(parent_uuid)
    if isinstance(parent, Error):
        return parent
    modules = parse_module_uuids(raw.get("module_uuids"))
    if isinstance(modules, Error):
        return modules
    try:
        status = UnitStatus(raw.get("status"))
    except ValueError:
        return validation_error("Stored unit status must be active or inactive")
    return Unit(uuid, spec, status, parent, modules, created_at)


def parse_units(raw: bytes) -> tuple[Unit, ...] | Error:
    return parse_records(raw, parse_unit, "units")


def parse_scalar_filters(expressions: tuple[str, ...]) -> tuple[ScalarFilter, ...] | Error:
    parts = tuple(expression.partition("=") for expression in expressions)
    malformed = tuple(field for field, separator, _ in parts if not separator)
    if malformed:
        return validation_error(
            f"--filter expressions must use key=value: {', '.join(map(repr, malformed))}"
        )
    return tuple(ScalarFilter(field, value) for field, _, value in parts)


def get_record(
    state: tuple[IdentifiedRecord, ...], identifier: str, label: str
) -> IdentifiedRecord | Error:
    return next(
        (record for record in state if str(record.uuid) == identifier),
        Error(ErrorKind.NOT_FOUND, f"{label} not found for identifier {identifier!r}"),
    )


def get_unit(state: tuple[Unit, ...], identifier: str) -> Unit | Error:
    return get_record(state, identifier, "Unit")


def create_unit(
    state: tuple[Unit, ...], operation: CreateUnit, uuid: UUID, created_at: datetime
) -> Unit | Error:
    if isinstance(operation.parent, ParentReference):
        parent = get_unit(state, operation.parent.identifier)
        if isinstance(parent, Error):
            return parent
    return Unit(uuid, operation.spec, UnitStatus.ACTIVE, operation.parent, (), created_at)


def transition_unit(state: tuple[Unit, ...], operation: TransitionUnit) -> UnitChange | Error:
    unit = get_unit(state, operation.identifier)
    if isinstance(unit, Error):
        return unit
    if unit.status is operation.target:
        return Error(
            ErrorKind.INVALID_TRANSITION, f"Unit {unit.uuid} is already {unit.status.value}"
        )
    updated = replace(unit, status=operation.target)
    records = tuple(updated if record.uuid == unit.uuid else record for record in state)
    return UnitChange(Units(records), updated)


def list_capabilities(state: tuple[Unit, ...]) -> LedgerCapabilities:
    return LedgerCapabilities(frozenset(
        capability
        for unit in state if unit.status is UnitStatus.ACTIVE
        for capability in unit.spec.capabilities
    ))


def unit_scalar_fields(unit: Unit) -> dict[str, str | int | None]:
    return {
        "uuid": str(unit.uuid),
        "category": unit.spec.category,
        "manufacturer": unit.spec.manufacturer,
        "host": unit.spec.host,
        "status": unit.status.value,
        "parent_uuid": unit.parent.identifier if isinstance(unit.parent, ParentReference) else None,
        "capacity": unit.spec.capacity,
        "created_at": timestamp_text(unit.created_at),
    }


def matches_scalar_fields(
    fields: Mapping[str, str | int | None], filters: tuple[ScalarFilter, ...]
) -> bool:
    text = {field: "null" if value is None else str(value) for field, value in fields.items()}
    return all(text.get(predicate.field) == predicate.value for predicate in filters)


def list_units(state: tuple[Unit, ...], operation: ListUnits) -> Units:
    matching = (
        unit for unit in state if matches_scalar_fields(unit_scalar_fields(unit), operation.filters)
    )
    return Units(tuple(sorted(matching, key=lambda unit: (
        unit.spec.host, unit.spec.category, unit.created_at, unit.uuid
    ))))


def parse_uuid_text(raw: object, error: Error) -> UUID | Error:
    if isinstance(raw, str) and UUID_TEXT.fullmatch(raw):
        return UUID(raw)
    return error


def parse_firmware_image(raw: object) -> FirmwareImage | Error:
    uuid = parse_uuid_text(
        raw, Error(ErrorKind.INVALID_IMAGE, "Firmware image must be a lowercase UUID")
    )
    return uuid if isinstance(uuid, Error) else FirmwareImage(uuid)


def parse_optional_firmware(raw: object) -> NoFirmware | FirmwareImage | Error:
    return NoFirmware() if raw is None else parse_firmware_image(raw)


def parse_required_strings(
    raw: dict[str, object], fields: tuple[str, ...]
) -> tuple[str, ...] | Error:
    values = tuple(raw.get(field) for field in fields)
    invalid = tuple(
        field for field, value in zip(fields, values) if not isinstance(value, str) or not value
    )
    if invalid:
        return validation_error("Required fields must be non-empty strings: " + ", ".join(invalid))
    return cast(tuple[str, ...], values)


def parse_module_request(raw: object) -> CreateModule | Error:
    if not isinstance(raw, dict):
        return validation_error("Module input must be a JSON object")
    fields = parse_required_strings(raw, ("unit_uuid", "component_type"))
    if isinstance(fields, Error):
        return fields
    firmware = parse_optional_firmware(raw.get("firmware_image"))
    if isinstance(firmware, Error):
        return firmware
    unit_identifier, component_type = fields
    return CreateModule(unit_identifier, component_type, firmware)


def parse_tag_request(raw: object) -> CreateTag | Error:
    if not isinstance(raw, dict):
        return validation_error("Tag input must be a JSON object")
    fields = parse_required_strings(raw, ("module_uuid", "key", "value"))
    if isinstance(fields, Error):
        return fields
    return CreateTag(*fields)


def parse_module(raw: object) -> Module | Error:
    request = parse_module_request(raw)
    if isinstance(request, Error):
        return request
    fields = cast(dict[str, object], raw)
    identity = parse_identity(fields.get("uuid"), fields.get("created_at"), "module")
    if isinstance(identity, Error):
        return identity
    unit_uuid = parse_uuid_text(
        request.unit_identifier, validation_error("Stored module has an invalid unit_uuid")
    )
    if isinstance(unit_uuid, Error):
        return unit_uuid
    uuid, created_at = identity
    return Module(uuid, unit_uuid, request.component_type, request.firmware, created_at)


def parse_tag(raw: object) -> Tag | Error:
    request = parse_tag_request(raw)
    if isinstance(request, Error):
        return request
    fields = cast(dict[str, object], raw)
    identity = parse_identity(fields.get("uuid"), fields.get("created_at"), "tag")
    if isinstance(identity, Error):
        return identity
    module_uuid = parse_uuid_text(
        request.module_identifier, validation_error("Stored tag has an invalid module_uuid")
    )
    if isinstance(module_uuid, Error):
        return module_uuid
    uuid, created_at = identity
    return Tag(uuid, module_uuid, request.key, request.value, created_at)


def parse_modules(raw: bytes) -> tuple[Module, ...] | Error:
    return parse_records(raw, parse_module, "modules")


def parse_tags(raw: bytes) -> tuple[Tag, ...] | Error:
    return parse_records(raw, parse_tag, "tags")


def create_module(
    units: tuple[Unit, ...], modules: tuple[Module, ...], operation: CreateModule,
    uuid: UUID, created_at: datetime,
) -> ModuleChange | Error:
    unit = get_unit(units, operation.unit_identifier)
    if isinstance(unit, Error):
        return unit
    module = Module(uuid, unit.uuid, operation.component_type, operation.firmware, created_at)
    return ModuleChange(Modules((*modules, module)), module)


def list_modules(state: tuple[Module, ...], operation: ListModules) -> Modules:
    matching = (
        module for module in state if matches_scalar_fields(module_json(module), operation.filters)
    )
    return Modules(tuple(sorted(matching, key=lambda module: (
        module.unit_uuid, module.created_at, module.uuid
    ))))


def flash_module(state: tuple[Module, ...], operation: FlashModule) -> ModuleChange | Error:
    module = get_record(state, operation.identifier, "Module")
    if isinstance(module, Error):
        return module
    if not any(record.firmware == operation.image for record in state):
        return Error(ErrorKind.FLASH_FAILED, f"Unknown firmware image {operation.image.uuid}")
    updated = replace(module, firmware=operation.image)
    records = tuple(updated if record.uuid == module.uuid else record for record in state)
    return ModuleChange(Modules(records), updated)


def create_tag(
    modules: tuple[Module, ...], tags: tuple[Tag, ...], operation: CreateTag,
    uuid: UUID, created_at: datetime,
) -> TagChange | Error:
    module = get_record(modules, operation.module_identifier, "Module")
    if isinstance(module, Error):
        return module
    if any(tag.module_uuid == module.uuid and tag.key == operation.key for tag in tags):
        return Error(ErrorKind.CONFLICT, f"Tag key {operation.key!r} already exists on module {module.uuid}")
    tag = Tag(uuid, module.uuid, operation.key, operation.value, created_at)
    return TagChange(Tags((*tags, tag)), tag)


def list_tags(state: tuple[Tag, ...], operation: ListTags) -> Tags:
    matching = (tag for tag in state if matches_scalar_fields(tag_json(tag), operation.filters))
    return Tags(tuple(sorted(matching, key=lambda tag: (tag.module_uuid, tag.key, tag.uuid))))


def delete_tag(state: tuple[Tag, ...], operation: DeleteTag) -> TagChange | Error:
    tag = get_record(state, operation.identifier, "Tag")
    if isinstance(tag, Error):
        return tag
    remaining = Tags(tuple(record for record in state if record.uuid != tag.uuid))
    return TagChange(remaining, Deleted(1))


def include_module_uuids(units: tuple[Unit, ...], modules: tuple[Module, ...]) -> tuple[Unit, ...]:
    # Derive new links from module records so creation only has to commit one file.
    def parent_uuid(module: Module) -> UUID:
        return module.unit_uuid

    assigned = {
        uuid: frozenset(module.uuid for module in records)
        for uuid, records in groupby(sorted(modules, key=parent_uuid), key=parent_uuid)
    }
    return tuple(
        replace(unit, module_uuids=tuple(sorted((
            *unit.module_uuids, *assigned.get(unit.uuid, frozenset()).difference(unit.module_uuids)
        ))))
        for unit in units
    )


def allocation_count(requirement: Requirement) -> int:
    if isinstance(requirement, ConstrainedRequirement) and "category=TYPE_A" in requirement.capabilities:
        return 2
    return 1


def allocation_indices(state: State, name: str) -> tuple[int, ...] | Error:
    blueprint = next((record for record in state if record.spec.name == name), None)
    if blueprint is None:
        return Error(ErrorKind.NOT_FOUND, f"Blueprint not found for name {name!r}")
    return tuple(
        index
        for index, requirement in enumerate(blueprint.spec.requirement_sets)
        for _ in range(allocation_count(requirement))
    )


def make_allocations(
    name: str, created_at: datetime, slots: tuple[tuple[int, UUID], ...]
) -> CreatedAllocations:
    return CreatedAllocations(tuple(
        Allocation(uuid, name, index, "unbound", Unassigned(), created_at)
        for index, uuid in slots
    ))


def list_allocations(state: tuple[Allocation, ...], operation: ListAllocations) -> Allocations:
    matching = (record for record in state if all(test(record) for test in operation.filters))
    ordered = sorted(matching, key=lambda record: (record.created_at, str(record.uuid)))
    return Allocations(tuple(ordered))


def get_allocation(state: tuple[Allocation, ...], identifier: str) -> Allocation | Error:
    return next(
        (record for record in state if str(record.uuid) == identifier),
        Error(ErrorKind.NOT_FOUND, f"Allocation not found for identifier {identifier!r}"),
    )


def unresolved_allocations(
    state: tuple[Allocation, ...], identifiers: tuple[str, ...]
) -> Error | None:
    existing = frozenset(str(record.uuid) for record in state)
    missing = tuple(identifier for identifier in identifiers if identifier not in existing)
    if missing:
        return Error(ErrorKind.NOT_FOUND, f"Allocation identifiers not found: {list(missing)!r}")
    return None


def bind_allocations(
    state: tuple[Allocation, ...], request: BindAllocations
) -> AllocationChange | Error:
    operations = dict(request.operations)
    missing = unresolved_allocations(state, tuple(operations))
    if missing is not None:
        return missing
    if BindingOperation.ADD in operations.values() and any(
        record.binding_status == "bound" and record.assignment == request.assignment
        for record in state
    ):
        return Error(
            ErrorKind.DUPLICATE_ASSIGNMENT,
            f"Assignment already has bound allocations: {request.assignment.identifier!r}",
        )
    return AllocationChange(tuple(
        apply_binding(record, operation, request)
        if (operation := operations.get(str(record.uuid))) is not None else record
        for record in state
    ), Accepted())


def apply_binding(
    record: Allocation, operation: BindingOperation, request: BindAllocations
) -> Allocation:
    match operation:
        case BindingOperation.ADD:
            updated = replace(record, binding_status="bound", assignment=request.assignment)
        case BindingOperation.REMOVE if record.binding_status != "unbound":
            updated = replace(record, binding_status="unbound", assignment=Unassigned())
        case _:
            updated = record
    return replace(updated, tenant=request.tenant) if isinstance(request.tenant, TenantId) else updated


def remove_allocations(
    state: tuple[Allocation, ...], matches: Callable[[Allocation], bool]
) -> AllocationChange:
    remaining = tuple(record for record in state if not matches(record))
    return AllocationChange(remaining, Deleted(len(state) - len(remaining)))


def edit_allocations(
    state: tuple[Allocation, ...], operation: AllocationEdit
) -> AllocationChange | Error:
    match operation:
        case BindAllocations():
            return bind_allocations(state, operation)
        case DeleteAllocationsByAssignment(assignment):
            return remove_allocations(state, lambda record: record.assignment == assignment)
        case DeleteAllocationsByIds(identifiers):
            missing = unresolved_allocations(state, identifiers)
            if missing is not None:
                return missing
            targets = frozenset(identifiers)
            return remove_allocations(state, lambda record: str(record.uuid) in targets)


def lookup(state: State, identifier: str, matches: Callable[[Blueprint], bool]) -> Blueprint | Error:
    return next(
        filter(matches, state),
        Error(ErrorKind.NOT_FOUND, f"Blueprint not found for identifier {identifier!r}"),
    )


def remove(state: State, identifiers: frozenset[UUID]) -> Change:
    remaining = tuple(blueprint for blueprint in state if blueprint.uuid not in identifiers)
    return Change(remaining, Deleted(len(state) - len(remaining)))


def delete_names(state: State, names: tuple[str, ...]) -> Change | Error:
    by_name = {blueprint.spec.name: blueprint.uuid for blueprint in state}
    unresolved = tuple(name for name in names if name not in by_name)
    if unresolved:
        return Error(ErrorKind.NOT_FOUND, f"Blueprint names not found: {list(unresolved)!r}")
    return remove(state, frozenset(by_name[name] for name in names))


def sort_key(blueprint: Blueprint) -> tuple[datetime, str, str]:
    return blueprint.created_at, blueprint.spec.name, str(blueprint.uuid)


def apply_operation(state: State, operation: BlueprintOperation) -> Response | Change:
    match operation:
        case Create(blueprint):
            name = blueprint.spec.name
            if any(existing.spec.name == name for existing in state):
                return Error(ErrorKind.CONFLICT, f"Blueprint name already exists: {name!r}")
            return Change((*state, blueprint), blueprint)
        case ListBlueprints():
            return Blueprints(tuple(sorted(state, key=sort_key)))
        case GetBlueprintByUuid(uuid):
            return lookup(state, str(uuid), lambda blueprint: blueprint.uuid == uuid)
        case GetBlueprintByName(name):
            return lookup(state, name, lambda blueprint: blueprint.spec.name == name)
        case Delete(identifier):
            found = lookup(state, identifier, lambda blueprint: str(blueprint.uuid) == identifier)
            if isinstance(found, Error):
                return found
            return remove(state, frozenset((found.uuid,)))
        case DeleteNames(names):
            return delete_names(state, names)


def requirement_json(requirement: Requirement) -> dict[str, object]:
    return {
        "resource_type": requirement.resource_type,
        "resource_count": requirement.resource_count,
        **(
            {"capabilities": list(requirement.capabilities)}
            if isinstance(requirement, ConstrainedRequirement)
            else {}
        ),
    }


def blueprint_json(blueprint: Blueprint) -> dict[str, object]:
    return {
        "uuid": str(blueprint.uuid),
        "name": blueprint.spec.name,
        "requirement_sets": list(map(requirement_json, blueprint.spec.requirement_sets)),
        "created_at": timestamp_text(blueprint.created_at),
    }


def allocation_json(allocation: Allocation) -> dict[str, object]:
    assignment = allocation.assignment
    return {
        "uuid": str(allocation.uuid),
        "blueprint_name": allocation.blueprint_name,
        "requirement_set_index": allocation.requirement_set_index,
        "binding_status": allocation.binding_status,
        "assignment_id": assignment.identifier if isinstance(assignment, Assigned) else None,
        "created_at": timestamp_text(allocation.created_at),
    }


def allocation_with_tenant_json(allocation: Allocation) -> dict[str, object]:
    tenant = allocation.tenant
    return {
        **allocation_json(allocation),
        "tenant_id": tenant.value if isinstance(tenant, TenantId) else None,
    }


def unit_fields(unit: Unit) -> dict[str, object]:
    return {**unit_scalar_fields(unit), "module_uuids": list(map(str, unit.module_uuids))}


def unit_json(unit: Unit) -> dict[str, object]:
    return {
        **unit_fields(unit),
        "capabilities": sorted(unit.spec.capabilities),
        "reserved_capacity": unit.reserved_capacity,
    }


def module_json(module: Module) -> dict[str, str | None]:
    return {
        "uuid": str(module.uuid),
        "unit_uuid": str(module.unit_uuid),
        "component_type": module.component_type,
        "firmware_image": str(module.firmware.uuid) if isinstance(module.firmware, FirmwareImage) else None,
        "created_at": timestamp_text(module.created_at),
    }


def tag_json(tag: Tag) -> dict[str, str]:
    return {
        "uuid": str(tag.uuid),
        "module_uuid": str(tag.module_uuid),
        "key": tag.key,
        "value": tag.value,
        "created_at": timestamp_text(tag.created_at),
    }


def response_body(response: Response, revision: Revision) -> dict[str, object]:
    allocation_view = (
        allocation_with_tenant_json if Feature.BIND_TENANT.available(revision) else allocation_json
    )
    match response:
        case Error(kind, detail):
            return {"error": kind.value, "detail": detail}
        case Deleted(count):
            return {"deleted": count}
        case Accepted():
            return {"status": "accepted"}
        case Blueprint():
            return blueprint_json(response)
        case Blueprints(records):
            return {"blueprints": list(map(blueprint_json, records))}
        case Allocation():
            return allocation_view(response)
        case CreatedAllocations(records):
            return {"allocations": list(map(allocation_json, records))}
        case Allocations(records):
            return {"allocations": list(map(allocation_view, records))}
        case CreatedUnit(unit):
            return unit_fields(unit)
        case Unit():
            return unit_json(response)
        case Units(records):
            return {"units": list(map(unit_json, records))}
        case Module():
            return module_json(response)
        case Modules(records):
            return {"modules": list(map(module_json, records))}
        case Tag():
            return tag_json(response)
        case Tags(records):
            return {"tags": list(map(tag_json, records))}
        case LedgerCapabilities(names):
            return {"capabilities": sorted(names)}
        case Readiness(checks):
            return {
                "status": response.status.value,
                "checks": [
                    {"detail": check.detail, "name": check.name, "result": check.result.value}
                    for check in checks
                ],
            }
        case SchemaCreated():
            return {"status": "created"}
        case SchemaVersion(number):
            return {"version": str(number)}
        case SchemaUpgrade():
            return {"status": response.value, "version": str(SCHEMA_HEAD.number)}


def response_json(response: Response, revision: Revision) -> dict[str, object]:
    return {"revision": revision.text, **response_body(response, revision)}


def state_json(state: State | Allocations | Units | Modules | Tags) -> list[Mapping[str, object]]:
    match state:
        case Allocations(records):
            return [
                allocation_with_tenant_json(record) if isinstance(record.tenant, TenantId)
                else allocation_json(record)
                for record in records
            ]
        case Units(records):
            return list(map(unit_json, records))
        case Modules(records):
            return list(map(module_json, records))
        case Tags(records):
            return list(map(tag_json, records))
        case tuple():
            return list(map(blueprint_json, state))


class ArgumentError(Exception):
    pass


class JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ArgumentError(message)


class GlobalOption(Enum):
    REVISION = "--revision"
    DATA_DIR = "--data-dir"
    CONFIG = "--config"
    RULES_FILE = "--rules-file"
    ROLE = "--role"
    SCOPE = "--scope"


@dataclass(frozen=True)
class GlobalArguments:
    options: tuple[tuple[GlobalOption, str | None], ...]
    command: tuple[str, ...]

    def value(self, option: GlobalOption) -> str | None:
        return next((value for flag, value in reversed(self.options) if flag is option), None)

    def missing(self) -> Error | None:
        flag = next((flag for flag, value in self.options if value is None), None)
        return validation_error(f"{flag.value} requires a value") if flag is not None else None


def split_global_arguments(arguments: tuple[str, ...]) -> GlobalArguments:
    recognized = {flag.value: flag for flag in GlobalOption}
    options: tuple[tuple[GlobalOption, str | None], ...] = ()
    command_arguments: tuple[str, ...] = ()
    index = 0
    while index < len(arguments):
        token = arguments[index]
        index += 1
        if token == "--":
            return GlobalArguments(options, (*command_arguments, token, *arguments[index:]))
        name, separator, inline_value = token.partition("=")
        option = recognized.get(name)
        if option is None:
            command_arguments += (token,)
            continue
        value = inline_value if separator else None
        if not separator and index < len(arguments) and not arguments[index].startswith("--"):
            value = arguments[index]
            index += 1
        options += ((option, value),)
    return GlobalArguments(options, command_arguments)


def negotiate_revision(arguments: GlobalArguments) -> Revision | Error:
    revision = MIN_REVISION
    for option, value in arguments.options:
        if option is not GlobalOption.REVISION:
            continue
        if value is None:
            return Error(ErrorKind.PARSE, "--revision requires a value")
        parsed = parse_revision(value)
        if isinstance(parsed, Error):
            return parsed
        revision = parsed
    return revision


def parse_arguments(arguments: tuple[str, ...]) -> argparse.Namespace:
    parser = JsonArgumentParser(add_help=False, allow_abbrev=False, exit_on_error=False)
    groups = parser.add_subparsers(dest="resource", required=True)
    groups.add_parser("version", add_help=False, allow_abbrev=False)
    check = groups.add_parser("check", add_help=False, allow_abbrev=False)
    commands = check.add_subparsers(dest="command", required=True)
    commands.add_parser("readiness", add_help=False, allow_abbrev=False)
    schema = groups.add_parser("schema", add_help=False, allow_abbrev=False)
    commands = schema.add_subparsers(dest="command", required=True)
    for command in SchemaCommand:
        commands.add_parser(command.value, add_help=False, allow_abbrev=False)
    blueprint = groups.add_parser("blueprint", add_help=False, allow_abbrev=False)
    commands = blueprint.add_subparsers(dest="command", required=True)
    commands.add_parser("create", add_help=False, allow_abbrev=False)
    commands.add_parser("list", add_help=False, allow_abbrev=False)
    get = commands.add_parser("get", add_help=False, allow_abbrev=False)
    get.add_argument("identifier")
    delete = commands.add_parser("delete", add_help=False, allow_abbrev=False)
    targets = delete.add_mutually_exclusive_group(required=True)
    targets.add_argument("identifier", nargs="?")
    targets.add_argument("--names")

    allocation = groups.add_parser("allocation", add_help=False, allow_abbrev=False)
    commands = allocation.add_subparsers(dest="command", required=True)
    commands.add_parser("create", add_help=False, allow_abbrev=False)
    listing = commands.add_parser("list", add_help=False, allow_abbrev=False)
    listing.add_argument("--assignment")
    listing.add_argument("--status")
    get = commands.add_parser("get", add_help=False, allow_abbrev=False)
    get.add_argument("identifier")
    commands.add_parser("bind", add_help=False, allow_abbrev=False)
    delete = commands.add_parser("delete", add_help=False, allow_abbrev=False)
    targets = delete.add_mutually_exclusive_group(required=True)
    targets.add_argument("--assignment")
    targets.add_argument("--ids")

    unit = groups.add_parser("unit", add_help=False, allow_abbrev=False)
    commands = unit.add_subparsers(dest="command", required=True)
    commands.add_parser("create", add_help=False, allow_abbrev=False)
    listing = commands.add_parser("list", add_help=False, allow_abbrev=False)
    for field in ("category", "manufacturer", "host", "filter"):
        listing.add_argument(f"--{field}", action="append")
    get = commands.add_parser("get", add_help=False, allow_abbrev=False)
    get.add_argument("identifier")
    activate = commands.add_parser("activate", add_help=False, allow_abbrev=False)
    deactivate = commands.add_parser("deactivate", add_help=False, allow_abbrev=False)
    for command in (activate, deactivate):
        command.add_argument("identifier")

    ledger = groups.add_parser("ledger", add_help=False, allow_abbrev=False)
    commands = ledger.add_subparsers(dest="command", required=True)
    commands.add_parser("capabilities", add_help=False, allow_abbrev=False)

    module = groups.add_parser("module", add_help=False, allow_abbrev=False, exit_on_error=False)
    commands = module.add_subparsers(dest="command", required=True)
    commands.add_parser("create", add_help=False, allow_abbrev=False)
    listing = commands.add_parser("list", add_help=False, allow_abbrev=False)
    listing.add_argument("--unit", action="append")
    listing.add_argument("--filter", action="append")
    get = commands.add_parser("get", add_help=False, allow_abbrev=False)
    get.add_argument("identifier")
    flash = commands.add_parser("flash", add_help=False, allow_abbrev=False, exit_on_error=False)
    flash.add_argument("identifier")
    flash.add_argument("--image", required=True)

    tag = groups.add_parser("tag", add_help=False, allow_abbrev=False)
    commands = tag.add_subparsers(dest="command", required=True)
    commands.add_parser("create", add_help=False, allow_abbrev=False)
    listing = commands.add_parser("list", add_help=False, allow_abbrev=False)
    listing.add_argument("--module", action="append")
    listing.add_argument("--key", action="append")
    get = commands.add_parser("get", add_help=False, allow_abbrev=False)
    get.add_argument("identifier")
    delete = commands.add_parser("delete", add_help=False, allow_abbrev=False)
    delete.add_argument("identifier")
    commands.add_parser("update", add_help=False, allow_abbrev=False)

    parsed, remaining = parser.parse_known_args(arguments)
    if parsed.resource == "tag" and parsed.command == "update":
        return parsed
    if remaining:
        parser.error("unrecognized arguments: " + " ".join(remaining))
    return parsed


def read_operation(
    arguments: argparse.Namespace, revision: Revision, rules: RulesSource
) -> Operation | Error:
    if arguments.resource == "check":
        return CheckReadiness(rules)
    if arguments.resource == "schema":
        return SchemaCommand(arguments.command)
    if arguments.resource == "allocation":
        return read_allocation_operation(arguments, revision)
    if arguments.resource == "unit":
        return read_unit_operation(arguments)
    if arguments.resource == "ledger":
        return ListCapabilities()
    if arguments.resource == "module":
        return read_module_operation(arguments)
    if arguments.resource == "tag":
        return read_tag_operation(arguments)
    match arguments.command:
        case "create":
            decoded = decode_json(sys.stdin.buffer.read())
            if isinstance(decoded, Error):
                return decoded
            spec = parse_spec(decoded)
            if isinstance(spec, Error):
                return spec
            created_at = datetime.now(timezone.utc).replace(microsecond=0)
            return Create(Blueprint(uuid4(), spec, created_at))
        case "list":
            return ListBlueprints()
        case "get":
            return parse_blueprint_lookup(arguments.identifier, revision)
        case "delete":
            if arguments.names is not None:
                return DeleteNames(tuple(arguments.names.split(",")))
            return Delete(arguments.identifier)


def allocation_filters(assignment: str | None, status: str | None) -> ListAllocations:
    filters: tuple[Callable[[Allocation], bool], ...] = ()
    if assignment is not None:
        target = Assigned(assignment)
        filters += (lambda record: record.assignment == target,)
    if status is not None:
        filters += (lambda record: record.binding_status == status,)
    return ListAllocations(filters)


def read_allocation_operation(arguments: argparse.Namespace, revision: Revision) -> AllocationOperation | Error:
    match arguments.command:
        case "create":
            decoded = decode_json(sys.stdin.buffer.read())
            return decoded if isinstance(decoded, Error) else parse_allocation_request(decoded)
        case "list":
            return allocation_filters(arguments.assignment, arguments.status)
        case "get":
            return GetAllocation(arguments.identifier)
        case "bind":
            decoded = decode_json(sys.stdin.buffer.read())
            return decoded if isinstance(decoded, Error) else parse_binding_request(decoded, revision)
        case "delete":
            if arguments.assignment is not None:
                return DeleteAllocationsByAssignment(Assigned(arguments.assignment))
            return DeleteAllocationsByIds(tuple(arguments.ids.split(",")))


def read_unit_operation(arguments: argparse.Namespace) -> UnitOperation | Error:
    match arguments.command:
        case "create":
            decoded = decode_json(sys.stdin.buffer.read())
            return decoded if isinstance(decoded, Error) else parse_unit_request(decoded)
        case "list":
            named = tuple(
                ScalarFilter(field, value)
                for field in ("category", "manufacturer", "host")
                for value in (getattr(arguments, field) or ())
            )
            filters = parse_scalar_filters(tuple(arguments.filter or ()))
            return filters if isinstance(filters, Error) else ListUnits(named + filters)
        case "get":
            return GetUnit(arguments.identifier)
        case "activate":
            return TransitionUnit(arguments.identifier, UnitStatus.ACTIVE)
        case "deactivate":
            return TransitionUnit(arguments.identifier, UnitStatus.INACTIVE)


def read_module_operation(arguments: argparse.Namespace) -> ModuleOperation | Error:
    match arguments.command:
        case "create":
            decoded = decode_json(sys.stdin.buffer.read())
            return decoded if isinstance(decoded, Error) else parse_module_request(decoded)
        case "list":
            filters = parse_scalar_filters(tuple(arguments.filter or ()))
            if isinstance(filters, Error):
                return filters
            named = tuple(ScalarFilter("unit_uuid", value) for value in arguments.unit or ())
            return ListModules(named + filters)
        case "get":
            return GetModule(arguments.identifier)
        case "flash":
            image = parse_firmware_image(arguments.image)
            return image if isinstance(image, Error) else FlashModule(arguments.identifier, image)


def read_tag_operation(arguments: argparse.Namespace) -> TagOperation | Error:
    match arguments.command:
        case "create":
            decoded = decode_json(sys.stdin.buffer.read())
            return decoded if isinstance(decoded, Error) else parse_tag_request(decoded)
        case "list":
            named = tuple(ScalarFilter("module_uuid", value) for value in arguments.module or ())
            keys = tuple(ScalarFilter("key", value) for value in arguments.key or ())
            return ListTags(named + keys)
        case "get":
            return GetTag(arguments.identifier)
        case "delete":
            return DeleteTag(arguments.identifier)
        case "update":
            return Error(ErrorKind.UNKNOWN_COMMAND, "Unknown tag command 'update'")


def read_yaml_file(path: Path) -> object | Error:
    try:
        raw = path.read_bytes()
    except (OSError, ValueError) as error:
        return configuration_error(f"Cannot read {path}: {error}")
    return decode_yaml(raw, path)


def load_configuration(path: Path | None, data_dir: Path | None) -> Configuration | Error:
    if path is None:
        return Configuration(NoRules(), ())
    raw = read_yaml_file(path)
    if isinstance(raw, Error):
        return raw
    configuration = parse_configuration(raw)
    if isinstance(configuration, Error) or not configuration.enabled_plugins:
        return configuration
    enabled = configuration.enabled_plugins
    try:
        registered = registered_plugins(data_dir, frozenset(enabled))
    except (OSError, ValueError) as error:
        return configuration_error(f"Cannot inspect registered plugins: {error}")
    return find_unregistered_plugin(enabled, registered) or configuration


def registered_plugins(data_dir: Path | None, enabled: frozenset[str]) -> frozenset[str]:
    if data_dir is None:
        return frozenset()
    try:
        return frozenset(
            child.name for child in (data_dir / "plugins").iterdir()
            if child.name in enabled and child.is_dir()
        )
    except (FileNotFoundError, NotADirectoryError):
        return frozenset()


def check_access(operation: ProtectedOperation, caller: Caller, rules: RulesSource) -> Error | None:
    policy = policy_for(caller.scope, rules)
    if isinstance(policy, Error):
        return policy
    if isinstance(policy, NoRules):
        return None
    raw = read_yaml_file(policy.path)
    if isinstance(raw, Error):
        return raw
    entries = parse_access_rules(raw)
    return entries if isinstance(entries, Error) else authorize_role(operation, caller.role, entries)


def run_readiness(operation: CheckReadiness) -> Readiness:
    if isinstance(operation.rules, NoRules):
        return rules_readiness(CheckResult.PASS, "No rules file is configured")
    path = operation.rules.path
    try:
        if not path.is_file():
            return rules_readiness(CheckResult.FAIL, f"Rules file {path} does not exist as a file")
        file_format = rules_format_from_extension(path)
        if file_format is RulesFormat.UNKNOWN:
            file_format = rules_format_from_contents(path.read_bytes())
    except (OSError, ValueError) as error:
        return rules_readiness(CheckResult.FAIL, f"Cannot inspect rules file {path}: {error}")
    return rules_format_readiness(file_format)


def read_state(
    path: Path, parse: Callable[[bytes], tuple[Record, ...] | Error]
) -> tuple[Record, ...] | Error:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return ()
    return parse(raw)


def write_state(path: Path, state: State | Allocations | Units | Modules | Tags) -> None:
    write_text(path, json.dumps(state_json(state)))


def write_text(path: Path, payload: str) -> None:
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as stream:
        temporary_path = Path(stream.name)
        try:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary_path, path)
        finally:
            temporary_path.unlink(missing_ok=True)


def run_blueprint(data_dir: Path, operation: BlueprintOperation) -> Response:
    state_path = data_dir / "blueprints.json"
    state = read_state(state_path, parse_state)
    if isinstance(state, Error):
        return state
    result = apply_operation(state, operation)
    if isinstance(result, Change):
        write_state(state_path, result.state)
        return result.response
    return result


def fresh_identifiers(count: int, existing: frozenset[UUID]) -> tuple[UUID, ...]:
    while True:
        identifiers = tuple(uuid4() for _ in range(count))
        unique = frozenset(identifiers)
        if len(unique) == count and unique.isdisjoint(existing):
            return identifiers


def create_allocations(
    data_dir: Path, state: tuple[Allocation, ...], operation: CreateAllocations
) -> CreatedAllocations | Error:
    blueprints = read_state(data_dir / "blueprints.json", parse_state)
    if isinstance(blueprints, Error):
        return blueprints
    indices = allocation_indices(blueprints, operation.blueprint_name)
    if isinstance(indices, Error):
        return indices
    created_at = datetime.now(timezone.utc).replace(microsecond=0)
    identifiers = fresh_identifiers(len(indices), frozenset(record.uuid for record in state))
    return make_allocations(operation.blueprint_name, created_at, tuple(zip(indices, identifiers)))


def run_allocation(data_dir: Path, operation: AllocationOperation) -> Response:
    path = data_dir / "allocations.json"
    state = read_state(path, parse_allocations)
    if isinstance(state, Error):
        return state
    match operation:
        case CreateAllocations():
            result = create_allocations(data_dir, state, operation)
            if isinstance(result, Error):
                return result
            write_state(path, Allocations(state + result.records))
            return result
        case ListAllocations():
            return list_allocations(state, operation)
        case GetAllocation(identifier):
            return get_allocation(state, identifier)
        case _:
            result = edit_allocations(state, operation)
            if isinstance(result, Error):
                return result
            if result.state != state:
                write_state(path, Allocations(result.state))
            return result.response


def run_unit(data_dir: Path, operation: UnitOperation) -> Response:
    path = data_dir / "units.json"
    state = read_state(path, parse_units)
    if isinstance(state, Error):
        return state
    if isinstance(operation, ListUnits | GetUnit | TransitionUnit):
        modules = read_state(data_dir / "modules.json", parse_modules)
        if isinstance(modules, Error):
            return modules
        return run_unit_with_modules(path, state, modules, operation)
    match operation:
        case CreateUnit():
            created_at = datetime.now(timezone.utc).replace(microsecond=0)
            (uuid,) = fresh_identifiers(1, frozenset(unit.uuid for unit in state))
            result = create_unit(state, operation, uuid, created_at)
            if isinstance(result, Error):
                return result
            write_state(path, Units((*state, result)))
            return CreatedUnit(result)
        case ListCapabilities():
            return list_capabilities(state)


def run_unit_with_modules(
    path: Path, state: tuple[Unit, ...], modules: tuple[Module, ...],
    operation: ListUnits | GetUnit | TransitionUnit,
) -> Response:
    match operation:
        case ListUnits():
            return Units(include_module_uuids(list_units(state, operation).records, modules))
        case GetUnit(identifier):
            unit = get_unit(state, identifier)
            if isinstance(unit, Error):
                return unit
            (result,) = include_module_uuids((unit,), modules)
            return result
        case TransitionUnit():
            change = transition_unit(state, operation)
            if isinstance(change, Error):
                return change
            write_state(path, change.state)
            (result,) = include_module_uuids((change.unit,), modules)
            return result


def run_module(data_dir: Path, operation: ModuleOperation) -> Response:
    path = data_dir / "modules.json"
    state = read_state(path, parse_modules)
    if isinstance(state, Error):
        return state
    match operation:
        case CreateModule():
            units = read_state(data_dir / "units.json", parse_units)
            if isinstance(units, Error):
                return units
            existing = frozenset(module.uuid for module in state) | frozenset(
                uuid for unit in units for uuid in unit.module_uuids
            )
            (uuid,) = fresh_identifiers(1, existing)
            created_at = datetime.now(timezone.utc).replace(microsecond=0)
            change = create_module(units, state, operation, uuid, created_at)
        case ListModules():
            return list_modules(state, operation)
        case GetModule(identifier):
            return get_record(state, identifier, "Module")
        case FlashModule():
            change = flash_module(state, operation)
    if isinstance(change, Error):
        return change
    write_state(path, change.state)
    return change.response


def run_tag(data_dir: Path, operation: TagOperation) -> Response:
    path = data_dir / "tags.json"
    state = read_state(path, parse_tags)
    if isinstance(state, Error):
        return state
    match operation:
        case CreateTag():
            modules = read_state(data_dir / "modules.json", parse_modules)
            if isinstance(modules, Error):
                return modules
            (uuid,) = fresh_identifiers(1, frozenset(tag.uuid for tag in state))
            created_at = datetime.now(timezone.utc).replace(microsecond=0)
            change = create_tag(modules, state, operation, uuid, created_at)
        case ListTags():
            return list_tags(state, operation)
        case GetTag(identifier):
            return get_record(state, identifier, "Tag")
        case DeleteTag():
            change = delete_tag(state, operation)
    if isinstance(change, Error):
        return change
    write_state(path, change.state)
    return change.response


def run_schema(data_dir: Path, command: SchemaCommand) -> Response:
    path = data_dir / "schema_version"
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        stored = UninitializedSchema()
    else:
        stored = parse_schema_version(raw)
    result = apply_schema(command, stored)
    if isinstance(result, SchemaChange):
        write_text(path, f"{result.version.number}\n")
        return result.response
    return result


def run(data_dir: Path, operation: StoreOperation) -> Response:
    data_dir.mkdir(parents=True, exist_ok=True)
    with (data_dir / ".forge.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if isinstance(operation, AllocationOperation):
            return run_allocation(data_dir, operation)
        if isinstance(operation, UnitOperation):
            return run_unit(data_dir, operation)
        if isinstance(operation, ModuleOperation):
            return run_module(data_dir, operation)
        if isinstance(operation, TagOperation):
            return run_tag(data_dir, operation)
        if isinstance(operation, SchemaCommand):
            return run_schema(data_dir, operation)
        return run_blueprint(data_dir, operation)


def dispatch(
    parsed: argparse.Namespace, revision: Revision, data_dir: Path | None,
    caller: Caller, rules: RulesSource,
) -> Response:
    command = (parsed.resource, parsed.command)
    if data_dir is None and command not in {("check", "readiness"), ("tag", "update")}:
        return validation_error("the following arguments are required: --data-dir")
    protected = {
        ("blueprint", "create"): ProtectedOperation.CREATE,
        ("blueprint", "delete"): ProtectedOperation.DELETE,
    }.get(command)
    if protected is not None:
        access_error = check_access(protected, caller, rules)
        if access_error is not None:
            return access_error
    operation = read_operation(parsed, revision, rules)
    if isinstance(operation, Error):
        return operation
    if isinstance(operation, CheckReadiness):
        return run_readiness(operation)
    return run(cast(Path, data_dir), operation)


def main(arguments: list[str]) -> int:
    if hasattr(sys, "set_int_max_str_digits"):
        sys.set_int_max_str_digits(0)
    global_arguments = split_global_arguments(tuple(arguments))
    config_path = global_arguments.value(GlobalOption.CONFIG)
    data_path = global_arguments.value(GlobalOption.DATA_DIR)
    data_dir = Path(data_path) if data_path is not None else None
    configuration = load_configuration(Path(config_path) if config_path is not None else None, data_dir)
    if isinstance(configuration, Error):
        print(json.dumps(response_body(configuration, MIN_REVISION)))
        return 1
    negotiated = negotiate_revision(global_arguments)
    if isinstance(negotiated, Error):
        print(json.dumps(response_json(negotiated, MIN_REVISION)))
        return 1
    revision = negotiated
    missing = global_arguments.missing()
    caller = missing or parse_caller(
        global_arguments.value(GlobalOption.SCOPE), global_arguments.value(GlobalOption.ROLE)
    )
    if isinstance(caller, Error):
        print(json.dumps(response_json(caller, revision)))
        return 1
    rules_path = global_arguments.value(GlobalOption.RULES_FILE)
    rules = RulesFile(Path(rules_path)) if rules_path is not None else configuration.rules
    try:
        parsed = parse_arguments(global_arguments.command)
        if parsed.resource == "version":
            print(json.dumps({"max_revision": MAX_REVISION.text, "min_revision": MIN_REVISION.text}))
            return 0
        response = dispatch(parsed, revision, data_dir, caller, rules)
    except argparse.ArgumentError as error:
        kind = ErrorKind.INVALID_IMAGE if error.argument_name == "--image" else ErrorKind.VALIDATION
        response = Error(kind, str(error))
    except (ArgumentError, OSError, ValueError) as error:
        response = validation_error(str(error))
    print(json.dumps(response_json(response, revision)))
    return int(isinstance(response, Error) or (
        isinstance(response, Readiness) and response.status is CheckResult.FAIL
    ))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
