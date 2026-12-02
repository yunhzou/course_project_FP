"""Manage persistent hardware blueprints, allocations, units, modules, and tags."""

from __future__ import annotations

import fcntl
import json
import os
import re
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from functools import partial
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import cast
from uuid import UUID, uuid4

import yaml


class ErrorKind(StrEnum):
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
    error: ErrorKind
    detail: str


class Revision(StrEnum):
    V1_0 = "1.0"
    V1_1 = "1.1"
    V1_2 = "1.2"


MIN_REVISION = Revision.V1_0
MAX_REVISION = Revision.V1_2
LOWERCASE_UUID_PATTERN = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


class GlobalOption(StrEnum):
    REVISION = "--revision"
    CONFIG = "--config"
    RULES_FILE = "--rules-file"
    ROLE = "--role"
    SCOPE = "--scope"


@dataclass(frozen=True)
class OptionValue:
    option: GlobalOption
    value: str


@dataclass(frozen=True)
class MissingOptionValue:
    option: GlobalOption


type GlobalOptions = tuple[OptionValue | MissingOptionValue, ...]


@dataclass(frozen=True)
class PluginName:
    value: str


@dataclass(frozen=True)
class Configuration:
    rules_file: Path | None = None
    enabled_plugins: tuple[PluginName, ...] = ()


class Scope(StrEnum):
    PROJECT = "project"
    SYSTEM = "system"


@dataclass(frozen=True)
class Caller:
    scope: Scope
    role: str | None


class ProtectedOperation(StrEnum):
    CREATE = "blueprint:create"
    DELETE = "blueprint:delete"


@dataclass(frozen=True)
class AccessRule:
    operation: ProtectedOperation
    role: str


class ReadinessStatus(StrEnum):
    PASS = "pass"
    FAIL = "fail"


class RulesFileFormat(StrEnum):
    NOT_CONFIGURED = "No rules file configured"
    MISSING = "Rules file does not exist"
    YAML = "Rules file has a YAML extension"
    JSON = "Rules file is classified as JSON"
    UNKNOWN = "Rules file format is unrecognized"
    UNREADABLE = "Rules file could not be read"


@dataclass(frozen=True)
class ReadinessCheck:
    name: str
    result: ReadinessStatus
    detail: str


@dataclass(frozen=True)
class ReadinessReport:
    checks: tuple[ReadinessCheck, ...]

    @property
    def status(self) -> ReadinessStatus:
        return (
            ReadinessStatus.PASS
            if all(check.result is ReadinessStatus.PASS for check in self.checks)
            else ReadinessStatus.FAIL
        )


@dataclass(frozen=True)
class CheckReadiness:
    pass


class SchemaCommand(StrEnum):
    INIT = "init"
    VERSION = "version"
    UPGRADE = "upgrade"


@dataclass(frozen=True)
class UninitializedSchema:
    pass


@dataclass(frozen=True)
class LegacySchema:
    pass


@dataclass(frozen=True)
class SchemaVersion:
    number: int


SCHEMA_HEAD = SchemaVersion(1)


@dataclass(frozen=True)
class SchemaCreated:
    pass


class SchemaUpgradeStatus(StrEnum):
    UPGRADED = "upgraded"
    UP_TO_DATE = "up_to_date"


@dataclass(frozen=True)
class SchemaUpgrade:
    status: SchemaUpgradeStatus
    version: SchemaVersion


@dataclass(frozen=True)
class SchemaChange:
    version: SchemaVersion
    response: SchemaCreated | SchemaUpgrade


@dataclass(frozen=True)
class DiscoverVersion:
    pass


@dataclass(frozen=True)
class Requirement:
    resource_type: str
    resource_count: int


@dataclass(frozen=True)
class ConstrainedRequirement(Requirement):
    capabilities: tuple[str, ...]


@dataclass(frozen=True)
class Draft:
    name: str
    requirement_sets: tuple[Requirement, *tuple[Requirement, ...]]


@dataclass(frozen=True)
class Blueprint:
    uuid: UUID
    created_at: datetime
    draft: Draft


@dataclass(frozen=True)
class AllocationRequest:
    blueprint_name: str


@dataclass(frozen=True)
class Unassigned:
    status: str


@dataclass(frozen=True)
class Assigned:
    status: str
    assignment_id: str


@dataclass(frozen=True)
class Unbound(Unassigned):
    status: str = field(init=False, default="unbound")


@dataclass(frozen=True)
class Bound(Assigned):
    status: str = field(init=False, default="bound")


@dataclass(frozen=True)
class Allocation:
    uuid: UUID
    blueprint_name: str
    requirement_set_index: int
    binding: Unassigned | Assigned
    created_at: datetime
    tenant_id: str | None = None


@dataclass(frozen=True)
class ReadAllocationRequest:
    pass


@dataclass(frozen=True)
class ReadBindingRequest:
    pass


class BindingOperation(StrEnum):
    ADD = "add"
    REMOVE = "remove"


type BindingOperations = tuple[tuple[str, BindingOperation], *tuple[tuple[str, BindingOperation], ...]]


@dataclass(frozen=True)
class BindAllocations:
    assignment_id: str
    operations: BindingOperations


@dataclass(frozen=True)
class BindAllocationsWithTenant(BindAllocations):
    tenant_id: str


@dataclass(frozen=True)
class DeleteAllocationIds:
    identifiers: tuple[str, ...]


@dataclass(frozen=True)
class AssignmentFilter:
    assignment_id: str

    def matches(self, allocation: Allocation) -> bool:
        binding = allocation.binding
        return isinstance(binding, Assigned) and binding.assignment_id == self.assignment_id


@dataclass(frozen=True)
class DeleteAllocationAssignment:
    assignment: AssignmentFilter


@dataclass(frozen=True)
class StatusFilter:
    status: str

    def matches(self, allocation: Allocation) -> bool:
        return allocation.binding.status == self.status


type AllocationFilter = AssignmentFilter | StatusFilter


@dataclass(frozen=True)
class ListAllocations:
    filters: tuple[AllocationFilter, ...]


@dataclass(frozen=True)
class GetAllocation:
    identifier: str


@dataclass(frozen=True)
class ReadStdin:
    pass


@dataclass(frozen=True)
class Create:
    blueprint: Blueprint


@dataclass(frozen=True)
class ListBlueprints:
    pass


@dataclass(frozen=True)
class GetBlueprintByUUID:
    identifier: UUID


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
class UnitDetails:
    category: str
    manufacturer: str
    host: str
    capacity: int
    capabilities: frozenset[str] = frozenset()


@dataclass(frozen=True)
class UnitDraft:
    details: UnitDetails


@dataclass(frozen=True)
class ChildUnitDraft(UnitDraft):
    parent_identifier: str


@dataclass(frozen=True)
class TopLevelUnit:
    pass


@dataclass(frozen=True)
class UnitParent:
    uuid: UUID


class UnitStatus(StrEnum):
    ACTIVE = "active"
    INACTIVE = "inactive"


@dataclass(frozen=True)
class Unit:
    uuid: UUID
    details: UnitDetails
    status: UnitStatus
    parent: TopLevelUnit | UnitParent
    module_uuids: tuple[UUID, ...]
    created_at: datetime

    @property
    def reserved_capacity(self) -> int:
        return self.details.capacity if self.status is UnitStatus.INACTIVE else 0


@dataclass(frozen=True)
class ReadUnitDraft:
    pass


@dataclass(frozen=True)
class UnitFilter:
    name: str
    value: str


@dataclass(frozen=True)
class ListUnits:
    filters: tuple[UnitFilter, ...]


@dataclass(frozen=True)
class GetUnit:
    identifier: str


@dataclass(frozen=True)
class TransitionUnit:
    identifier: UUID
    target: UnitStatus


@dataclass(frozen=True)
class ListLedgerCapabilities:
    pass


@dataclass(frozen=True)
class LedgerCapabilities:
    values: frozenset[str]


@dataclass(frozen=True)
class CreatedUnit:
    unit: Unit


@dataclass(frozen=True)
class Unflashed:
    pass


@dataclass(frozen=True)
class FirmwareImage:
    uuid: UUID


@dataclass(frozen=True)
class ModuleDraft:
    unit_identifier: str
    component_type: str
    firmware: Unflashed | FirmwareImage


@dataclass(frozen=True)
class Module:
    uuid: UUID
    unit_uuid: UUID
    component_type: str
    firmware: Unflashed | FirmwareImage
    created_at: datetime


@dataclass(frozen=True)
class TagDraft:
    module_identifier: str
    key: str
    value: str


@dataclass(frozen=True)
class Tag:
    uuid: UUID
    module_uuid: UUID
    key: str
    value: str
    created_at: datetime


@dataclass(frozen=True)
class ReadModuleDraft:
    pass


@dataclass(frozen=True)
class GetModule:
    identifier: str


@dataclass(frozen=True)
class FlashModule:
    identifier: str
    image: FirmwareImage


@dataclass(frozen=True)
class FieldFilter:
    name: str
    value: str

    def matches(self, fields: dict[str, str | None]) -> bool:
        return self.name in fields and self.value == (
            "null" if fields[self.name] is None else fields[self.name]
        )


@dataclass(frozen=True)
class ListModules:
    filters: tuple[FieldFilter, ...]


@dataclass(frozen=True)
class ReadTagDraft:
    pass


@dataclass(frozen=True)
class GetTag:
    identifier: str


@dataclass(frozen=True)
class DeleteTag:
    identifier: str


@dataclass(frozen=True)
class ListTags:
    filters: tuple[FieldFilter, ...]


type Units = tuple[Unit, ...]
type Modules = tuple[Module, ...]
type Tags = tuple[Tag, ...]
type ModuleCommand = ReadModuleDraft | GetModule | FlashModule | ListModules
type TagCommand = ReadTagDraft | GetTag | DeleteTag | ListTags
type UnitQuery = ListUnits | GetUnit | ListLedgerCapabilities
type UnitCommand = ReadUnitDraft | UnitQuery | TransitionUnit
type Query = ListBlueprints | GetBlueprintByUUID | GetBlueprintByName
type Mutation = Create | Delete | DeleteNames
type State = tuple[Blueprint, ...]
type Allocations = tuple[Allocation, ...]
type AllocationQuery = ListAllocations | GetAllocation
type AllocationDeletion = DeleteAllocationIds | DeleteAllocationAssignment
type AllocationCommand = ReadAllocationRequest | ReadBindingRequest | AllocationQuery | AllocationDeletion


@dataclass(frozen=True)
class Deleted:
    count: int


@dataclass(frozen=True)
class Accepted:
    pass


@dataclass(frozen=True)
class AllocationChange:
    state: Allocations
    response: Accepted | Deleted


@dataclass(frozen=True)
class Change:
    state: State
    response: Blueprint | Deleted


@dataclass(frozen=True)
class UnitChange:
    state: Units
    response: Unit


@dataclass(frozen=True)
class RecordChange[Record, Result]:
    state: tuple[Record, ...]
    response: Result


@dataclass(frozen=True)
class Invocation:
    data_dir: Path
    command: (
        ReadStdin | Query | Delete | DeleteNames | AllocationCommand | UnitCommand
        | ModuleCommand | TagCommand | CheckReadiness | SchemaCommand
    )


@dataclass(frozen=True)
class BlueprintList:
    items: State


@dataclass(frozen=True)
class AllocationList:
    items: Allocations


@dataclass(frozen=True)
class CreatedAllocations:
    items: Allocations


@dataclass(frozen=True)
class UnitList:
    items: Units


@dataclass(frozen=True)
class ModuleList:
    items: Modules


@dataclass(frozen=True)
class TagList:
    items: Tags


type Response = (
    Blueprint | BlueprintList | Deleted | Allocation | AllocationList | CreatedAllocations
    | Accepted | CreatedUnit | Unit | UnitList | LedgerCapabilities | Error
    | Module | ModuleList | Tag | TagList | ReadinessReport
    | SchemaCreated | SchemaVersion | SchemaUpgrade
)


def require_revision(revision: Revision, minimum: Revision, feature: str) -> Error | None:
    if revision < minimum:
        return Error(ErrorKind.REVISION_TOO_LOW, f"{feature} requires revision {minimum} or higher")
    return None


def decode_yaml(raw: bytes, label: str) -> object | Error:
    try:
        return yaml.safe_load(raw)
    except (yaml.YAMLError, ValueError, RecursionError) as exc:
        return Error(ErrorKind.CONFIGURATION, f"Invalid {label}: {exc}")


def parse_configuration(raw: object) -> Configuration | Error:
    if raw is None:
        return Configuration()
    if not isinstance(raw, dict):
        return Error(ErrorKind.CONFIGURATION, "Configuration must be a YAML mapping")
    rules_file = raw.get("rules_file")
    if "rules_file" in raw and (not isinstance(rules_file, str) or not rules_file):
        return Error(ErrorKind.CONFIGURATION, "rules_file must be a non-empty string path")
    plugins = parse_enabled_plugins(raw.get("enabled_plugins", []))
    if isinstance(plugins, Error):
        return plugins
    return Configuration(Path(rules_file) if isinstance(rules_file, str) else None, plugins)


def parse_enabled_plugins(raw: object) -> tuple[PluginName, ...] | Error:
    if not isinstance(raw, list) or any(not isinstance(name, str) for name in raw):
        return Error(ErrorKind.CONFIGURATION, "enabled_plugins must be a list of strings")
    invalid = next((name for name in raw if not is_plugin_name(name)), None)
    if invalid is not None:
        return unregistered_plugin(invalid)
    return tuple(map(PluginName, raw))


def is_plugin_name(name: str) -> bool:
    return bool(name) and name != ".." and "\x00" not in name and Path(name).name == name


def unregistered_plugin(name: str) -> Error:
    return Error(ErrorKind.CONFIGURATION, f"Unregistered plugin {name!r}")


def parse_access_rules(raw: object) -> tuple[AccessRule, ...] | Error:
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        return Error(ErrorKind.CONFIGURATION, "Access rules must be a YAML mapping")
    rules: tuple[AccessRule, ...] = ()
    for operation in ProtectedOperation:
        if operation in raw:
            role = raw[operation]
            if not isinstance(role, str):
                return Error(ErrorKind.CONFIGURATION, f"Access rule for {operation} must be a role string")
            rules += (AccessRule(operation, role),)
    return rules


def authorize_scope(caller: Caller, operation: ProtectedOperation) -> Error | None:
    if caller.scope is Scope.SYSTEM:
        return Error(ErrorKind.FORBIDDEN, f"System scope is unsupported for {operation}")
    return None


def authorize_role(
    caller: Caller, operation: ProtectedOperation, rules: tuple[AccessRule, ...],
) -> Error | None:
    required_role = next((rule.role for rule in rules if rule.operation is operation), None)
    if required_role is not None and caller.role != required_role:
        return Error(ErrorKind.FORBIDDEN, f"{operation} requires role {required_role!r}")
    return None


def classify_rules_extension(suffix: str) -> RulesFileFormat:
    match suffix:
        case ".yaml" | ".yml":
            return RulesFileFormat.YAML
        case ".json":
            return RulesFileFormat.JSON
        case _:
            return RulesFileFormat.UNKNOWN


def classify_rules_content(content: str) -> RulesFileFormat:
    return RulesFileFormat.JSON if content.lstrip().startswith("{") else RulesFileFormat.UNKNOWN


def rules_file_readiness(file_format: RulesFileFormat) -> ReadinessReport:
    result = (
        ReadinessStatus.PASS
        if file_format in (RulesFileFormat.NOT_CONFIGURED, RulesFileFormat.YAML)
        else ReadinessStatus.FAIL
    )
    return ReadinessReport((ReadinessCheck("rules_file_format", result, file_format.value),))


def parse_schema_version(raw: str) -> LegacySchema | SchemaVersion | Error:
    value = raw.strip()
    if re.fullmatch(r"-?[0-9]+", value) is None:
        return Error(ErrorKind.VALIDATION, "Invalid stored schema version")
    number = int(value)
    return LegacySchema() if number < SCHEMA_HEAD.number else SchemaVersion(number)


type StoredSchema = UninitializedSchema | LegacySchema | SchemaVersion | Error


def initialize_schema(stored: StoredSchema) -> SchemaChange | Error:
    if isinstance(stored, UninitializedSchema):
        return SchemaChange(SCHEMA_HEAD, SchemaCreated())
    return Error(ErrorKind.CONFLICT, "Schema already exists")


def current_schema_version(stored: StoredSchema) -> SchemaVersion | Error:
    if isinstance(stored, UninitializedSchema):
        return Error(ErrorKind.NOT_FOUND, "Schema has not been initialized")
    if isinstance(stored, LegacySchema):
        return Error(ErrorKind.VALIDATION, "Stored schema version must be positive")
    return stored


def upgrade_schema(stored: StoredSchema) -> SchemaChange | SchemaUpgrade | Error:
    if isinstance(stored, LegacySchema):
        return SchemaChange(SCHEMA_HEAD, SchemaUpgrade(SchemaUpgradeStatus.UPGRADED, SCHEMA_HEAD))
    version = current_schema_version(stored)
    if isinstance(version, Error):
        return version
    if version == SCHEMA_HEAD:
        return SchemaUpgrade(SchemaUpgradeStatus.UP_TO_DATE, version)
    return Error(ErrorKind.CONFLICT, f"Stored schema version {version.number} is newer than {SCHEMA_HEAD.number}")


def reject_json_constant(token: str) -> object:
    raise ValueError(f"{token} is not a JSON value")


def decode_json(raw: bytes) -> object | Error:
    try:
        return json.loads(raw, parse_constant=reject_json_constant)
    except (ValueError, RecursionError) as exc:
        return Error(ErrorKind.VALIDATION, f"Invalid JSON: {exc}")


def parse_requirement(raw: object, index: int) -> Requirement | tuple[str, ...]:
    path = f"requirement_sets[{index}]"
    if not isinstance(raw, dict):
        return (f"{path} must be an object",)

    resource_type = raw.get("resource_type")
    count = raw.get("resource_count")
    problems = tuple(
        f"{path} contains unsupported key {key!r}"
        for key in raw
        if key not in ("resource_type", "resource_count", "capabilities")
    )
    if not isinstance(resource_type, str):
        problems += (f"{path}.resource_type is required and must be a string",)
    if type(count) is not int or count < 1:
        problems += (f"{path}.resource_count is required and must be a positive integer",)

    if "capabilities" in raw:
        capabilities = raw["capabilities"]
        if not isinstance(capabilities, list) or any(
            not isinstance(item, str) for item in capabilities
        ):
            return problems + (f"{path}.capabilities must be an array of strings",)
        return problems or ConstrainedRequirement(
            cast(str, resource_type), cast(int, count), tuple(capabilities)
        )
    return problems or Requirement(cast(str, resource_type), cast(int, count))


def parse_draft(raw: object) -> Draft | Error:
    if not isinstance(raw, dict):
        return Error(ErrorKind.VALIDATION, "Blueprint input must be a JSON object")

    name = raw.get("name")
    name_problems = (
        () if isinstance(name, str) and name
        else ("name is required and must be a non-empty string",)
    )
    raw_sets = raw.get("requirement_sets")
    if not isinstance(raw_sets, list) or not raw_sets:
        problems = name_problems + ("requirement_sets is required and must be a non-empty array",)
        return Error(ErrorKind.VALIDATION, ". ".join(problems))

    parsed = tuple(parse_requirement(item, index) for index, item in enumerate(raw_sets))
    problems = name_problems + tuple(
        problem for item in parsed if isinstance(item, tuple) for problem in item
    )
    if problems:
        return Error(ErrorKind.VALIDATION, ". ".join(problems))

    return Draft(cast(str, name), cast("tuple[Requirement, *tuple[Requirement, ...]]", parsed))


def parse_stored_blueprint(raw: object) -> Blueprint | Error:
    draft = parse_draft(raw)
    if isinstance(draft, Error):
        return draft
    metadata = cast(dict[str, object], raw)
    identifier = metadata.get("uuid")
    timestamp = metadata.get("created_at")
    error = Error(ErrorKind.VALIDATION, "Stored blueprint has invalid metadata")
    if not isinstance(identifier, str) or not isinstance(timestamp, str):
        return error
    try:
        parsed_uuid = UUID(identifier)
        parsed_time = datetime.fromisoformat(timestamp)
        if parsed_time.tzinfo is None:
            return error
        return Blueprint(parsed_uuid, parsed_time.astimezone(UTC), draft)
    except (ValueError, OverflowError):
        return error


def parse_allocation_request(raw: object) -> AllocationRequest | Error:
    if not isinstance(raw, dict):
        return Error(ErrorKind.VALIDATION, "Allocation input must be a JSON object")
    blueprint_name = raw.get("blueprint_name")
    if not isinstance(blueprint_name, str) or not blueprint_name:
        return Error(ErrorKind.VALIDATION, "blueprint_name is required and must be a non-empty string")
    return AllocationRequest(blueprint_name)


def parse_binding_request(raw: object, revision: Revision) -> BindAllocations | Error:
    if not isinstance(raw, dict):
        return Error(ErrorKind.VALIDATION, "Binding input must be a JSON object")
    if "tenant_id" in raw:
        gated = require_revision(revision, Revision.V1_1, "tenant_id in allocation bind")
        if gated is not None:
            return gated
        tenant_id = raw["tenant_id"]
        if not isinstance(tenant_id, str):
            return Error(ErrorKind.VALIDATION, "tenant_id must be a string")
        return parse_binding_operations(raw, partial(BindAllocationsWithTenant, tenant_id=tenant_id))
    return parse_binding_operations(raw, BindAllocations)


def parse_binding_operations(
    raw: dict[str, object], build: Callable[[str, BindingOperations], BindAllocations],
) -> BindAllocations | Error:
    assignment_id = raw.get("assignment_id")
    if not isinstance(assignment_id, str) or not assignment_id:
        return Error(ErrorKind.VALIDATION, "assignment_id is required and must be a non-empty string")
    allocations = raw.get("allocations")
    if not isinstance(allocations, dict) or not allocations:
        return Error(ErrorKind.VALIDATION, "allocations is required and must be a non-empty object")

    invalid = next(
        (identifier for identifier, operation in allocations.items() if operation not in ("add", "remove")),
        None,
    )
    if invalid is not None:
        return Error(ErrorKind.INVALID_OPERATION, f"Invalid binding operation for allocation {invalid!r}")
    operations = tuple((identifier, BindingOperation(operation)) for identifier, operation in allocations.items())
    first, *rest = operations
    return build(assignment_id, (first, *rest))


def parse_stored_binding(status: str, assignment: str | None) -> Unassigned | Assigned:
    match status, assignment:
        case "bound", str(identifier):
            return Bound(identifier)
        case "unbound", None:
            return Unbound()
        case _, None:
            return Unassigned(status)
        case _, str(identifier):
            return Assigned(status, identifier)


def parse_stored_allocation(raw: object) -> Allocation | Error:
    error = Error(ErrorKind.VALIDATION, "Stored allocation has invalid fields")
    if not isinstance(raw, dict):
        return error
    identifier = raw.get("uuid")
    name = raw.get("blueprint_name")
    index = raw.get("requirement_set_index")
    status = raw.get("binding_status")
    assignment = raw.get("assignment_id")
    timestamp = raw.get("created_at")
    tenant_id = raw.get("tenant_id")
    if (
        not isinstance(identifier, str)
        or not isinstance(name, str) or not name
        or type(index) is not int or index < 0
        or not isinstance(status, str)
        or "assignment_id" not in raw
        or (assignment is not None and not isinstance(assignment, str))
        or not isinstance(timestamp, str)
        or (tenant_id is not None and not isinstance(tenant_id, str))
    ):
        return error
    try:
        parsed_uuid = UUID(identifier)
        parsed_time = datetime.fromisoformat(timestamp)
        if parsed_time.tzinfo is None:
            return error
        binding = parse_stored_binding(status, assignment)
        return Allocation(parsed_uuid, name, index, binding, parsed_time.astimezone(UTC), tenant_id)
    except (ValueError, OverflowError):
        return error


def parse_unit_details(fields: dict[str, object]) -> UnitDetails | Error:
    category, manufacturer, host = (fields.get(name) for name in ("category", "manufacturer", "host"))
    capacity = fields.get("capacity")
    capabilities = fields.get("capabilities", [])
    problems = tuple(
        f"{name} is required and must be a non-empty string"
        for name, value in (("category", category), ("manufacturer", manufacturer), ("host", host))
        if not isinstance(value, str) or not value
    )
    if type(capacity) is not int or capacity < 0:
        problems += ("capacity is required and must be a non-negative integer",)
    if not isinstance(capabilities, list) or not all(isinstance(item, str) for item in capabilities):
        problems += ("capabilities must be an array of strings",)
    if problems:
        return Error(ErrorKind.VALIDATION, ". ".join(problems))
    return UnitDetails(
        cast(str, category), cast(str, manufacturer), cast(str, host), cast(int, capacity),
        frozenset(cast(list[str], capabilities)),
    )


def parse_unit_draft(raw: object) -> UnitDraft | Error:
    if not isinstance(raw, dict):
        return Error(ErrorKind.VALIDATION, "Unit input must be a JSON object")

    details = parse_unit_details(raw)
    problems = (details.detail,) if isinstance(details, Error) else ()
    parent = raw.get("parent_uuid")
    if "parent_uuid" in raw and (not isinstance(parent, str) or not parent):
        problems += ("parent_uuid must be a non-empty string",)
    problems += tuple(
        f"{name} is system-assigned"
        for name in ("uuid", "status", "module_uuids", "created_at")
        if name in raw
    )
    if problems:
        return Error(ErrorKind.VALIDATION, ". ".join(problems))

    details = cast(UnitDetails, details)
    return ChildUnitDraft(details, parent) if isinstance(parent, str) else UnitDraft(details)


def parse_stored_unit(raw: object) -> Unit | Error:
    error = Error(ErrorKind.VALIDATION, "Stored unit has invalid metadata")
    if not isinstance(raw, dict):
        return error
    details = parse_unit_details(raw)
    if isinstance(details, Error):
        return details

    identifier = raw.get("uuid")
    status = raw.get("status")
    parent = raw.get("parent_uuid")
    modules = raw.get("module_uuids")
    timestamp = raw.get("created_at")
    if (
        not isinstance(identifier, str)
        or not isinstance(status, str)
        or "parent_uuid" not in raw
        or (parent is not None and not isinstance(parent, str))
        or not isinstance(modules, list) or not all(isinstance(module, str) for module in modules)
        or not isinstance(timestamp, str)
    ):
        return error
    try:
        created_at = datetime.fromisoformat(timestamp)
        if created_at.tzinfo is None:
            return error
        return Unit(
            UUID(identifier),
            details,
            UnitStatus(status),
            TopLevelUnit() if parent is None else UnitParent(UUID(parent)),
            tuple(sorted(map(UUID, modules))),
            created_at.astimezone(UTC),
        )
    except (ValueError, OverflowError):
        return error


def parse_firmware_image(raw: object) -> FirmwareImage | Error:
    if isinstance(raw, str) and re.fullmatch(LOWERCASE_UUID_PATTERN, raw):
        return FirmwareImage(UUID(raw))
    return Error(ErrorKind.INVALID_IMAGE, "Firmware image must be a lowercase UUID")


def parse_module_draft(raw: object) -> ModuleDraft | Error:
    match raw:
        case {"unit_uuid": str(unit), "component_type": str(component)} if unit and component:
            image = raw.get("firmware_image")
            firmware = Unflashed() if image is None else parse_firmware_image(image)
            if isinstance(firmware, Error):
                return firmware
            return ModuleDraft(unit, component, firmware)
        case _:
            return Error(
                ErrorKind.VALIDATION, "unit_uuid and component_type must be non-empty strings"
            )


def parse_tag_draft(raw: object) -> TagDraft | Error:
    match raw:
        case {"module_uuid": str(module), "key": str(key), "value": str(value)} if module and key and value:
            return TagDraft(module, key, value)
        case _:
            return Error(
                ErrorKind.VALIDATION, "module_uuid, key, and value must be non-empty strings"
            )


def parse_stored_identity(raw: object, label: str) -> tuple[UUID, datetime] | Error:
    error = Error(ErrorKind.VALIDATION, f"Stored {label} has invalid metadata")
    match raw:
        case {"uuid": str(identifier), "created_at": str(timestamp)}:
            try:
                created_at = datetime.fromisoformat(timestamp)
                if created_at.tzinfo is not None:
                    return UUID(identifier), created_at.astimezone(UTC).replace(microsecond=0)
            except (ValueError, OverflowError):
                return error
    return error


def parse_stored_module(raw: object) -> Module | Error:
    draft = parse_module_draft(raw)
    if isinstance(draft, Error):
        return draft
    identity = parse_stored_identity(raw, "module")
    if isinstance(identity, Error):
        return identity
    identifier, timestamp = identity
    try:
        return Module(identifier, UUID(draft.unit_identifier), draft.component_type, draft.firmware, timestamp)
    except ValueError:
        return Error(ErrorKind.VALIDATION, "Stored module has an invalid unit UUID")


def parse_stored_tag(raw: object) -> Tag | Error:
    draft = parse_tag_draft(raw)
    if isinstance(draft, Error):
        return draft
    identity = parse_stored_identity(raw, "tag")
    if isinstance(identity, Error):
        return identity
    identifier, timestamp = identity
    try:
        return Tag(identifier, UUID(draft.module_identifier), draft.key, draft.value, timestamp)
    except ValueError:
        return Error(ErrorKind.VALIDATION, "Stored tag has an invalid module UUID")


def decode_state[T](
    raw: bytes, parse_record: Callable[[object], T | Error], label: str,
) -> tuple[T, ...] | Error:
    decoded = decode_json(raw)
    if isinstance(decoded, Error):
        return decoded
    if not isinstance(decoded, list):
        return Error(ErrorKind.VALIDATION, f"Stored {label} must be an array")

    parsed = tuple(map(parse_record, decoded))
    error = next((item for item in parsed if isinstance(item, Error)), None)
    return error if error is not None else cast(tuple[T, ...], parsed)


def find_blueprint_by_name(state: State, name: str) -> Blueprint | Error:
    return next(
        (blueprint for blueprint in state if blueprint.draft.name == name),
        Error(ErrorKind.NOT_FOUND, f"No blueprint has name {name!r}"),
    )


def allocation_count(requirement: Requirement) -> int:
    if isinstance(requirement, ConstrainedRequirement) and "category=TYPE_A" in requirement.capabilities:
        return 2
    return 1


def allocation_indices(blueprint: Blueprint) -> tuple[int, ...]:
    return tuple(
        index
        for index, requirement in enumerate(blueprint.draft.requirement_sets)
        for _ in range(allocation_count(requirement))
    )


def create_allocations(
    request: AllocationRequest, identities: tuple[tuple[int, UUID], ...], timestamp: datetime,
) -> Allocations:
    return tuple(
        Allocation(identifier, request.blueprint_name, index, Unbound(), timestamp)
        for index, identifier in identities
    )


def query_allocations(allocations: Allocations, command: AllocationQuery) -> Allocation | AllocationList | Error:
    match command:
        case ListAllocations(filters):
            matching = (item for item in allocations if all(rule.matches(item) for rule in filters))
            return AllocationList(tuple(sorted(matching, key=lambda item: (item.created_at, str(item.uuid)))))
        case GetAllocation(identifier):
            return next(
                (item for item in allocations if str(item.uuid) == identifier),
                Error(ErrorKind.NOT_FOUND, f"No allocation has UUID {identifier!r}"),
            )


def missing_unit(identifier: str) -> Error:
    return Error(ErrorKind.NOT_FOUND, f"No unit has UUID {identifier!r}")


def find_unit(units: Units, identifier: str) -> Unit | Error:
    return next(
        (unit for unit in units if str(unit.uuid) == identifier),
        missing_unit(identifier),
    )


def find_record[T: (Module, Tag)](
    records: tuple[T, ...], identifier: str, label: str,
) -> T | Error:
    return next(
        (record for record in records if str(record.uuid) == identifier),
        Error(ErrorKind.NOT_FOUND, f"No {label} has UUID {identifier!r}"),
    )


def attach_modules(unit: Unit, modules: Modules) -> Unit:
    # Module records persist new links atomically with creation. Keep links from older unit records.
    linked = frozenset(module.uuid for module in modules if module.unit_uuid == unit.uuid)
    new_links = linked.difference(unit.module_uuids)
    return replace(unit, module_uuids=tuple(sorted((*unit.module_uuids, *new_links))))


def create_module(
    modules: Modules, units: Units, draft: ModuleDraft, identifier: UUID, timestamp: datetime,
) -> RecordChange[Module, Module] | Error:
    unit = find_unit(units, draft.unit_identifier)
    if isinstance(unit, Error):
        return unit
    created = Module(identifier, unit.uuid, draft.component_type, draft.firmware, timestamp)
    return RecordChange((*modules, created), created)


def flash_module(modules: Modules, command: FlashModule) -> RecordChange[Module, Module] | Error:
    module = find_record(modules, command.identifier, "module")
    if isinstance(module, Error):
        return module
    if not any(item.firmware == command.image for item in modules):
        return Error(ErrorKind.FLASH_FAILED, f"Unknown firmware image {command.image.uuid}")
    updated = replace(module, firmware=command.image)
    return RecordChange(tuple(updated if item.uuid == module.uuid else item for item in modules), updated)


def create_tag(
    tags: Tags, modules: Modules, draft: TagDraft, identifier: UUID, timestamp: datetime,
) -> RecordChange[Tag, Tag] | Error:
    module = find_record(modules, draft.module_identifier, "module")
    if isinstance(module, Error):
        return module
    if any((tag.module_uuid, tag.key) == (module.uuid, draft.key) for tag in tags):
        return Error(ErrorKind.CONFLICT, f"Module {module.uuid} already has tag key {draft.key!r}")
    created = Tag(identifier, module.uuid, draft.key, draft.value, timestamp)
    return RecordChange((*tags, created), created)


def delete_tag(tags: Tags, command: DeleteTag) -> RecordChange[Tag, Deleted] | Error:
    tag = find_record(tags, command.identifier, "tag")
    if isinstance(tag, Error):
        return tag
    return RecordChange(tuple(item for item in tags if item.uuid != tag.uuid), Deleted(1))


def list_records[T](
    records: tuple[T, ...],
    filters: tuple[FieldFilter, ...],
    fields: Callable[[T], dict[str, str | None]],
    sort_key: Callable[[T], tuple[UUID, datetime | str, UUID]],
) -> tuple[T, ...]:
    def matches(record: T) -> bool:
        values = fields(record)
        return all(rule.matches(values) for rule in filters)

    return tuple(sorted(filter(matches, records), key=sort_key))


def list_modules(modules: Modules, command: ListModules) -> Modules:
    return list_records(
        modules, command.filters, encode_module,
        lambda module: (module.unit_uuid, module.created_at, module.uuid),
    )


def list_tags(tags: Tags, command: ListTags) -> Tags:
    return list_records(
        tags, command.filters, encode_tag, lambda tag: (tag.module_uuid, tag.key, tag.uuid),
    )


def create_unit(units: Units, draft: UnitDraft, identifier: UUID, timestamp: datetime) -> Unit | Error:
    if isinstance(draft, ChildUnitDraft):
        found = find_unit(units, draft.parent_identifier)
        if isinstance(found, Error):
            return found
        parent = UnitParent(found.uuid)
    else:
        parent = TopLevelUnit()
    return Unit(identifier, draft.details, UnitStatus.ACTIVE, parent, (), timestamp)


def transition_unit(units: Units, command: TransitionUnit) -> UnitChange | Error:
    unit = find_unit(units, str(command.identifier))
    if isinstance(unit, Error):
        return unit
    if unit.status is command.target:
        return Error(ErrorKind.INVALID_TRANSITION, f"Unit {unit.uuid} is already {unit.status}")
    updated = replace(unit, status=command.target)
    return UnitChange(tuple(updated if item.uuid == unit.uuid else item for item in units), updated)


def ledger_capabilities(units: Units) -> LedgerCapabilities:
    return LedgerCapabilities(frozenset(
        capability
        for unit in units if unit.status is UnitStatus.ACTIVE
        for capability in unit.details.capabilities
    ))


def unit_matches(unit: Unit, filters: tuple[UnitFilter, ...]) -> bool:
    fields = encode_unit(unit)

    def matches(rule: UnitFilter) -> bool:
        match fields.get(rule.name, ()):
            case str() | int() as value:
                return str(value) == rule.value
            case None:
                return rule.value == "null"
            case _:
                return False

    return all(map(matches, filters))


def query_units(units: Units, command: UnitQuery) -> Unit | Units | LedgerCapabilities | Error:
    match command:
        case GetUnit(identifier):
            return find_unit(units, identifier)
        case ListLedgerCapabilities():
            return ledger_capabilities(units)
        case ListUnits(filters):
            matching = (unit for unit in units if unit_matches(unit, filters))
            return tuple(sorted(matching, key=lambda unit: (
                unit.details.host, unit.details.category, unit.created_at, unit.uuid,
            )))


def resolve_allocations(allocations: Allocations, identifiers: tuple[str, ...]) -> Error | None:
    existing = frozenset(str(item.uuid) for item in allocations)
    missing = tuple(identifier for identifier in identifiers if identifier not in existing)
    if missing:
        return Error(ErrorKind.NOT_FOUND, f"No allocations match these UUIDs: {json.dumps(missing)}")
    return None


def bind_allocations(allocations: Allocations, request: BindAllocations) -> AllocationChange | Error:
    missing = resolve_allocations(allocations, tuple(identifier for identifier, _ in request.operations))
    if missing is not None:
        return missing

    assignment = AssignmentFilter(request.assignment_id)
    if any(operation is BindingOperation.ADD for _, operation in request.operations) and any(
        isinstance(item.binding, Bound) and assignment.matches(item) for item in allocations
    ):
        return Error(ErrorKind.DUPLICATE_ASSIGNMENT, f"Assignment {request.assignment_id!r} already has bound allocations")

    bindings = {BindingOperation.ADD: Bound(request.assignment_id), BindingOperation.REMOVE: Unbound()}
    updates = {identifier: bindings[operation] for identifier, operation in request.operations}
    updated = tuple(
        update_allocation_binding(item, updates[str(item.uuid)], request)
        if str(item.uuid) in updates else item
        for item in allocations
    )
    return AllocationChange(updated, Accepted())


def update_allocation_binding(
    allocation: Allocation, binding: Bound | Unbound, request: BindAllocations,
) -> Allocation:
    tenant_id = request.tenant_id if isinstance(request, BindAllocationsWithTenant) else allocation.tenant_id
    return replace(allocation, binding=binding, tenant_id=tenant_id)


def remove_allocations(allocations: Allocations, matches: Callable[[Allocation], bool]) -> AllocationChange:
    remaining = tuple(item for item in allocations if not matches(item))
    return AllocationChange(remaining, Deleted(len(allocations) - len(remaining)))


def delete_allocations(allocations: Allocations, request: AllocationDeletion) -> AllocationChange | Error:
    match request:
        case DeleteAllocationAssignment(assignment):
            return remove_allocations(allocations, assignment.matches)
        case DeleteAllocationIds(identifiers):
            missing = resolve_allocations(allocations, identifiers)
            if missing is not None:
                return missing
            selected = frozenset(identifiers)
            return remove_allocations(allocations, lambda item: str(item.uuid) in selected)


def missing_identifier(identifier: str) -> Error:
    return Error(ErrorKind.NOT_FOUND, f"No blueprint has UUID {identifier!r}")


def find_blueprint(state: State, identifier: str) -> Blueprint | Error:
    return next(
        (blueprint for blueprint in state if str(blueprint.uuid) == identifier),
        missing_identifier(identifier),
    )


def query(state: State, command: Query) -> Blueprint | BlueprintList | Error:
    match command:
        case ListBlueprints():
            sorted_blueprints = sorted(state, key=lambda item: (
                item.created_at, item.draft.name, str(item.uuid),
            ))
            return BlueprintList(tuple(sorted_blueprints))
        case GetBlueprintByUUID(identifier):
            return find_blueprint(state, str(identifier))
        case GetBlueprintByName(name):
            return find_blueprint_by_name(state, name)


def remove_blueprints(state: State, identifiers: frozenset[UUID]) -> Change:
    remaining = tuple(item for item in state if item.uuid not in identifiers)
    return Change(remaining, Deleted(len(state) - len(remaining)))


def delete_names(state: State, names: tuple[str, ...]) -> Change | Error:
    by_name = {item.draft.name: item.uuid for item in state}
    unresolved = tuple(name for name in names if name not in by_name)
    if unresolved:
        return Error(ErrorKind.NOT_FOUND, f"No blueprint matches these names: {json.dumps(unresolved)}")
    return remove_blueprints(state, frozenset(by_name[name] for name in names))


def mutate(state: State, command: Mutation) -> Change | Error:
    match command:
        case Create(blueprint):
            name = blueprint.draft.name
            if any(item.draft.name == name for item in state):
                return Error(ErrorKind.CONFLICT, f"Blueprint name {name!r} already exists")
            return Change((*state, blueprint), blueprint)
        case Delete(identifier):
            found = find_blueprint(state, identifier)
            if isinstance(found, Error):
                return found
            return remove_blueprints(state, frozenset((found.uuid,)))
        case DeleteNames(names):
            return delete_names(state, names)


def encode_requirement(requirement: Requirement) -> dict[str, object]:
    fields = {
        "resource_type": requirement.resource_type,
        "resource_count": requirement.resource_count,
    }
    if isinstance(requirement, ConstrainedRequirement):
        return fields | {"capabilities": requirement.capabilities}
    return fields


def encode_blueprint(blueprint: Blueprint) -> dict[str, object]:
    return {
        "uuid": str(blueprint.uuid),
        "name": blueprint.draft.name,
        "requirement_sets": tuple(map(encode_requirement, blueprint.draft.requirement_sets)),
        "created_at": blueprint.created_at.isoformat(timespec="seconds").replace("+00:00", "Z"),
    }


def encode_allocation(allocation: Allocation) -> dict[str, object]:
    binding = allocation.binding
    return {
        "uuid": str(allocation.uuid),
        "blueprint_name": allocation.blueprint_name,
        "requirement_set_index": allocation.requirement_set_index,
        "binding_status": binding.status,
        "assignment_id": binding.assignment_id if isinstance(binding, Assigned) else None,
        "created_at": allocation.created_at.isoformat(timespec="seconds").replace("+00:00", "Z"),
    }


def encode_allocation_with_tenant(allocation: Allocation) -> dict[str, object]:
    return encode_allocation(allocation) | {"tenant_id": allocation.tenant_id}


def encode_stored_allocation(allocation: Allocation) -> dict[str, object]:
    if allocation.tenant_id is None:
        return encode_allocation(allocation)
    return encode_allocation_with_tenant(allocation)


def encode_unit_fields(unit: Unit) -> dict[str, object]:
    return {
        "uuid": str(unit.uuid),
        "category": unit.details.category,
        "manufacturer": unit.details.manufacturer,
        "host": unit.details.host,
        "status": unit.status,
        "parent_uuid": str(unit.parent.uuid) if isinstance(unit.parent, UnitParent) else None,
        "module_uuids": tuple(map(str, unit.module_uuids)),
        "capacity": unit.details.capacity,
        "created_at": unit.created_at.isoformat(timespec="seconds").replace("+00:00", "Z"),
    }


def encode_unit(unit: Unit) -> dict[str, object]:
    return encode_unit_fields(unit) | {
        "capabilities": tuple(sorted(unit.details.capabilities)),
        "reserved_capacity": unit.reserved_capacity,
    }


def encode_module(module: Module) -> dict[str, object]:
    return {
        "uuid": str(module.uuid),
        "unit_uuid": str(module.unit_uuid),
        "component_type": module.component_type,
        "firmware_image": str(module.firmware.uuid) if isinstance(module.firmware, FirmwareImage) else None,
        "created_at": module.created_at.isoformat(timespec="seconds").replace("+00:00", "Z"),
    }


def encode_tag(tag: Tag) -> dict[str, object]:
    return {
        "uuid": str(tag.uuid),
        "module_uuid": str(tag.module_uuid),
        "key": tag.key,
        "value": tag.value,
        "created_at": tag.created_at.isoformat(timespec="seconds").replace("+00:00", "Z"),
    }


def encode_response(result: Response, revision: Revision) -> dict[str, object]:
    return encode_response_fields(result, revision) | {"revision": revision}


def encode_response_fields(result: Response, revision: Revision) -> dict[str, object]:
    allocation_encoder = encode_allocation_with_tenant if revision >= Revision.V1_1 else encode_allocation
    match result:
        case Blueprint():
            return encode_blueprint(result)
        case BlueprintList(items):
            return {"blueprints": tuple(map(encode_blueprint, items))}
        case Allocation():
            return allocation_encoder(result)
        case AllocationList(items):
            return {"allocations": tuple(map(allocation_encoder, items))}
        case CreatedAllocations(items):
            return {"allocations": tuple(map(encode_allocation, items))}
        case CreatedUnit(unit):
            return encode_unit_fields(unit)
        case Unit():
            return encode_unit(result)
        case UnitList(items):
            return {"units": tuple(map(encode_unit, items))}
        case Module():
            return encode_module(result)
        case ModuleList(items):
            return {"modules": tuple(map(encode_module, items))}
        case Tag():
            return encode_tag(result)
        case TagList(items):
            return {"tags": tuple(map(encode_tag, items))}
        case LedgerCapabilities(values):
            return {"capabilities": tuple(sorted(values))}
        case Deleted(count):
            return {"deleted": count}
        case Accepted():
            return {"status": "accepted"}
        case ReadinessReport(checks):
            return {
                "status": result.status,
                "checks": tuple(
                    {"name": check.name, "result": check.result, "detail": check.detail}
                    for check in checks
                ),
            }
        case SchemaCreated():
            return {"status": "created"}
        case SchemaVersion(number):
            return {"version": str(number)}
        case SchemaUpgrade(status, version):
            return {"status": status, "version": str(version.number)}
        case Error(kind, detail):
            return {"error": kind, "detail": detail}


def parse_allocation_filters(arguments: tuple[str, ...]) -> ListAllocations | Error:
    filters: tuple[AllocationFilter, ...] = ()
    remaining = arguments
    while remaining:
        option, separator, value = remaining[0].partition("=")
        if option not in ("--assignment", "--status"):
            return Error(ErrorKind.VALIDATION, f"Unknown allocation list option {option!r}")
        if separator:
            remaining = remaining[1:]
        else:
            if len(remaining) < 2:
                return Error(ErrorKind.VALIDATION, f"{option} requires a value")
            value = remaining[1]
            remaining = remaining[2:]
        rule = AssignmentFilter(value) if option == "--assignment" else StatusFilter(value)
        filters += (rule,)
    return ListAllocations(filters)


def parse_allocation_deletion(arguments: tuple[str, ...]) -> AllocationDeletion | Error:
    error = Error(ErrorKind.VALIDATION, "Allocation delete requires exactly one of --assignment or --ids")
    match arguments:
        case (argument,) if "=" in argument:
            option, _, value = argument.partition("=")
        case (option, value) if not value.startswith("--"):
            pass
        case _:
            return error

    match option:
        case "--assignment":
            return DeleteAllocationAssignment(AssignmentFilter(value))
        case "--ids":
            return DeleteAllocationIds(tuple(value.split(",")))
        case _:
            return error


def parse_allocation_command(command: tuple[str, ...]) -> AllocationCommand | Error:
    match command:
        case ("create",):
            return ReadAllocationRequest()
        case ("list", *filters):
            return parse_allocation_filters(tuple(filters))
        case ("get", identifier) | ("get", "--", identifier):
            return GetAllocation(identifier)
        case ("bind",):
            return ReadBindingRequest()
        case ("delete", *options):
            return parse_allocation_deletion(tuple(options))
        case _:
            return Error(ErrorKind.VALIDATION, "Expected allocation create, list, get <uuid>, bind, or delete")


def take_data_directory(arguments: tuple[str, ...]) -> tuple[str, tuple[str, ...]] | None:
    match arguments:
        case ("--data-dir", directory, *command):
            return directory, tuple(command)
        case (option, *command) if option.startswith("--data-dir="):
            return option.removeprefix("--data-dir="), tuple(command)
        case _:
            return None


def locate_data_directory(arguments: tuple[str, ...]) -> tuple[str | None, tuple[str, ...]]:
    leading = take_data_directory(arguments)
    if leading is not None:
        return leading
    match arguments:
        case ("allocation", "bind" | "delete", *_):
            start = 2
        case ("check" | "schema", *_):
            start = 1
        case _:
            return None, arguments
    for index in range(start, len(arguments)):
        located = take_data_directory(arguments[index:])
        if located is not None:
            directory, command = located
            return directory, arguments[:index] + command
    return None, arguments


def parse_unit_filters(arguments: tuple[str, ...]) -> ListUnits | Error:
    filters: tuple[UnitFilter, ...] = ()
    remaining = arguments
    while remaining:
        option, separator, value = remaining[0].partition("=")
        if option not in ("--category", "--manufacturer", "--host", "--filter"):
            return Error(ErrorKind.VALIDATION, f"Unknown unit list option {option!r}")
        if separator:
            remaining = remaining[1:]
        else:
            if len(remaining) < 2:
                return Error(ErrorKind.VALIDATION, f"{option} requires a value")
            value = remaining[1]
            remaining = remaining[2:]

        if option == "--filter":
            name, separator, comparison = value.partition("=")
            if not separator:
                return Error(ErrorKind.VALIDATION, f"Invalid unit filter {value!r}, expected key=value")
            filters += (UnitFilter(name, comparison),)
        else:
            filters += (UnitFilter(option.removeprefix("--"), value),)
    return ListUnits(filters)


def parse_unit_transition(identifier: str, target: UnitStatus) -> TransitionUnit | Error:
    try:
        return TransitionUnit(UUID(identifier), target)
    except ValueError:
        return missing_unit(identifier)


def parse_unit_command(command: tuple[str, ...]) -> UnitCommand | Error:
    match command:
        case ("create",):
            return ReadUnitDraft()
        case ("list", *filters):
            return parse_unit_filters(tuple(filters))
        case ("get", identifier) | ("get", "--", identifier):
            return GetUnit(identifier)
        case ("activate", identifier) | ("activate", "--", identifier):
            return parse_unit_transition(identifier, UnitStatus.ACTIVE)
        case ("deactivate", identifier) | ("deactivate", "--", identifier):
            return parse_unit_transition(identifier, UnitStatus.INACTIVE)
        case _:
            return Error(ErrorKind.VALIDATION, "Expected unit create, list, get, activate, or deactivate")


def parse_generic_filter(value: str) -> FieldFilter | Error:
    name, separator, comparison = value.partition("=")
    if not separator:
        return Error(ErrorKind.VALIDATION, f"Invalid filter {value!r}, expected key=value")
    return FieldFilter(name, comparison)


def parse_record_filters(
    arguments: tuple[str, ...], parsers: dict[str, Callable[[str], FieldFilter | Error]],
) -> tuple[FieldFilter, ...] | Error:
    filters: tuple[FieldFilter, ...] = ()
    remaining = arguments
    while remaining:
        option, separator, value = remaining[0].partition("=")
        parser = parsers.get(option)
        if parser is None:
            return Error(ErrorKind.VALIDATION, f"Unknown list option {option!r}")
        if separator:
            remaining = remaining[1:]
        else:
            if len(remaining) < 2:
                return Error(ErrorKind.VALIDATION, f"{option} requires a value")
            value = remaining[1]
            remaining = remaining[2:]
        rule = parser(value)
        if isinstance(rule, Error):
            return rule
        filters += (rule,)
    return filters


def parse_flash(identifier: str, raw_image: str) -> FlashModule | Error:
    image = parse_firmware_image(raw_image)
    return image if isinstance(image, Error) else FlashModule(identifier, image)


def parse_module_command(command: tuple[str, ...]) -> ModuleCommand | Error:
    match command:
        case ("create",):
            return ReadModuleDraft()
        case ("get", identifier) | ("get", "--", identifier):
            return GetModule(identifier)
        case ("list", *options):
            filters = parse_record_filters(tuple(options), {
                "--unit": partial(FieldFilter, "unit_uuid"),
                "--filter": parse_generic_filter,
            })
            return filters if isinstance(filters, Error) else ListModules(filters)
        case ("flash", identifier, "--image", image):
            return parse_flash(identifier, image)
        case ("flash", identifier, option) if option.startswith("--image="):
            return parse_flash(identifier, option.removeprefix("--image="))
        case _:
            return Error(ErrorKind.VALIDATION, "Expected module create, list, get, or flash <uuid> --image <uuid>")


def parse_tag_command(command: tuple[str, ...]) -> TagCommand | Error:
    match command:
        case ("create",):
            return ReadTagDraft()
        case ("get", identifier) | ("get", "--", identifier):
            return GetTag(identifier)
        case ("delete", identifier) | ("delete", "--", identifier):
            return DeleteTag(identifier)
        case ("list", *options):
            filters = parse_record_filters(tuple(options), {
                "--module": partial(FieldFilter, "module_uuid"),
                "--key": partial(FieldFilter, "key"),
            })
            return filters if isinstance(filters, Error) else ListTags(filters)
        case ("update", *_):
            return Error(ErrorKind.UNKNOWN_COMMAND, "Unknown tag command 'update'")
        case _:
            return Error(ErrorKind.VALIDATION, "Expected tag create, list, get, or delete")


def parse_revision(value: str) -> Revision | Error:
    if value == "latest":
        return MAX_REVISION
    if re.fullmatch(r"[0-9]+\.[0-9]+", value) is None:
        return Error(ErrorKind.PARSE, f"Invalid revision {value!r}, expected <major>.<minor> or latest")
    major, minor = (component.lstrip("0") or "0" for component in value.split("."))
    try:
        return Revision(f"{major}.{minor}")
    except ValueError:
        return Error(ErrorKind.UNSUPPORTED_REVISION, f"Revision {value!r} is unsupported")


def split_global_options(arguments: tuple[str, ...]) -> tuple[GlobalOptions, tuple[str, ...]]:
    options: GlobalOptions = ()
    command_arguments: tuple[str, ...] = ()
    remaining = arguments
    global_names = {option.value: option for option in GlobalOption}
    while remaining:
        argument = remaining[0]
        if argument == "--":
            return options, command_arguments + remaining
        name, separator, value = argument.partition("=")
        option = global_names.get(name)
        remaining = remaining[1:]
        if option is None:
            command_arguments += (argument,)
        elif separator:
            options += (OptionValue(option, value),)
        elif remaining and not remaining[0].startswith("--"):
            options += (OptionValue(option, remaining[0]),)
            remaining = remaining[1:]
        else:
            options += (MissingOptionValue(option),)
    return options, command_arguments


def negotiate_revision(options: GlobalOptions) -> Revision | Error:
    revision = MIN_REVISION
    for option in options:
        if option.option is GlobalOption.REVISION:
            if isinstance(option, MissingOptionValue):
                return Error(ErrorKind.PARSE, "--revision requires a value")
            parsed = parse_revision(option.value)
            if isinstance(parsed, Error):
                return parsed
            revision = parsed
    return revision


def option_value(options: GlobalOptions, name: GlobalOption, error_kind: ErrorKind) -> str | None | Error:
    value = None
    for option in options:
        if option.option is name:
            if isinstance(option, MissingOptionValue):
                return Error(error_kind, f"{name} requires a value")
            value = option.value
    return value


def parse_scope(options: GlobalOptions) -> Scope | Error:
    scope = Scope.PROJECT
    for option in options:
        if option.option is GlobalOption.SCOPE:
            if isinstance(option, MissingOptionValue):
                return Error(ErrorKind.VALIDATION, "--scope requires a value")
            try:
                scope = Scope(option.value)
            except ValueError:
                return Error(ErrorKind.VALIDATION, f"Unrecognized scope {option.value!r}")
    return scope


def parse_caller(options: GlobalOptions) -> Caller | Error:
    scope = parse_scope(options)
    if isinstance(scope, Error):
        return scope
    role = option_value(options, GlobalOption.ROLE, ErrorKind.VALIDATION)
    if isinstance(role, Error):
        return role
    return Caller(scope, role)


def select_rules_file(configured: Path | None, options: GlobalOptions) -> Path | None | Error:
    selected = option_value(options, GlobalOption.RULES_FILE, ErrorKind.VALIDATION)
    if isinstance(selected, Error):
        return selected
    if selected == "":
        return Error(ErrorKind.VALIDATION, "--rules-file requires a non-empty path")
    return configured if selected is None else Path(selected)


def parse_blueprint_lookup(identifier: str, revision: Revision) -> GetBlueprintByUUID | GetBlueprintByName | Error:
    if re.fullmatch(LOWERCASE_UUID_PATTERN, identifier):
        return GetBlueprintByUUID(UUID(identifier))
    gated = require_revision(revision, Revision.V1_2, "blueprint get-by-name")
    return gated if gated is not None else GetBlueprintByName(identifier)


def parse_readiness_command(command: tuple[str, ...]) -> CheckReadiness | Error:
    if command == ("readiness",):
        return CheckReadiness()
    return Error(ErrorKind.VALIDATION, "Expected check readiness")


def parse_schema_command(command: tuple[str, ...]) -> SchemaCommand | Error:
    if len(command) == 1:
        try:
            return SchemaCommand(command[0])
        except ValueError:
            pass
    return Error(ErrorKind.VALIDATION, "Expected schema init, version, or upgrade")


def parse_invocation(
    directory: str | None, arguments: tuple[str, ...], revision: Revision,
) -> Invocation | DiscoverVersion | Error:
    match arguments:
        case ("version",):
            return DiscoverVersion()
        case (("unit" | "ledger" | "module" | "tag" | "check" | "schema") as resource, *command):
            pass
        case (("blueprint" | "allocation") as resource, *command) if directory is not None:
            pass
        case ("allocation", "bind" | "delete", *_):
            return Error(ErrorKind.VALIDATION, "--data-dir requires a path")
        case _:
            return Error(ErrorKind.VALIDATION, "Expected --data-dir <path> blueprint <command>")

    if directory == "":
        return Error(ErrorKind.VALIDATION, "--data-dir requires a path")

    data_dir = Path(directory or ".")
    resource_parser = {
        "allocation": parse_allocation_command,
        "unit": parse_unit_command,
        "module": parse_module_command,
        "tag": parse_tag_command,
        "check": parse_readiness_command,
        "schema": parse_schema_command,
    }.get(resource)
    if resource_parser is not None:
        parsed = resource_parser(tuple(command))
        return parsed if isinstance(parsed, Error) else Invocation(data_dir, parsed)
    if resource == "ledger":
        if command == ["capabilities"]:
            return Invocation(data_dir, ListLedgerCapabilities())
        return Error(ErrorKind.VALIDATION, "Expected ledger capabilities")
    match command:
        case ("create",):
            return Invocation(data_dir, ReadStdin())
        case ("list",):
            return Invocation(data_dir, ListBlueprints())
        case ("get", identifier) | ("get", "--", identifier):
            lookup = parse_blueprint_lookup(identifier, revision)
            return lookup if isinstance(lookup, Error) else Invocation(data_dir, lookup)
        case ("delete", "--names", names):
            return Invocation(data_dir, DeleteNames(tuple(names.split(","))))
        case ("delete", option) if option.startswith("--names="):
            names = option.removeprefix("--names=")
            return Invocation(data_dir, DeleteNames(tuple(names.split(","))))
        case ("delete", identifier) if identifier != "--names":
            return Invocation(data_dir, Delete(identifier))
        case ("delete", "--", identifier):
            return Invocation(data_dir, Delete(identifier))
        case _:
            return Error(ErrorKind.VALIDATION, "Expected create, list, get <uuid>, delete <uuid>, or delete --names <csv>")


def read_state[T](
    path: Path, parse_record: Callable[[object], T | Error], label: str,
) -> tuple[T, ...] | Error:
    try:
        return decode_state(path.read_bytes(), parse_record, label)
    except FileNotFoundError:
        return ()


def write_state[T](
    path: Path, state: tuple[T, ...], encode_record: Callable[[T], object],
) -> None:
    write_text_atomically(path, json.dumps(tuple(map(encode_record, state))))


def write_text_atomically(path: Path, data: str) -> None:
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        temporary_path = Path(file.name)
        try:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
            file.close()
            temporary_path.replace(path)
        finally:
            temporary_path.unlink(missing_ok=True)


@dataclass(frozen=True)
class RecordStore[T]:
    path: Path
    parse_record: Callable[[object], T | Error]
    encode_record: Callable[[T], object]
    label: str

    def read(self) -> tuple[T, ...] | Error:
        return read_state(self.path, self.parse_record, self.label)


def module_store(directory: Path) -> RecordStore[Module]:
    return RecordStore(directory / "modules.json", parse_stored_module, encode_module, "modules")


def tag_store(directory: Path) -> RecordStore[Tag]:
    return RecordStore(directory / "tags.json", parse_stored_tag, encode_tag, "tags")


def read_units(directory: Path) -> Units | Error:
    return read_state(directory / "units.json", parse_stored_unit, "units")


@contextmanager
def lock_data_dir(directory: Path) -> Iterator[None]:
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".forge.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def read_yaml[T](path: Path, label: str, parse: Callable[[object], T | Error]) -> T | Error:
    try:
        decoded = decode_yaml(path.read_bytes(), label)
    except (OSError, ValueError) as exc:
        return Error(ErrorKind.CONFIGURATION, f"Could not read {label} at {str(path)!r}: {exc}")
    return decoded if isinstance(decoded, Error) else parse(decoded)


def load_configuration(options: GlobalOptions) -> Configuration | Error:
    path = option_value(options, GlobalOption.CONFIG, ErrorKind.CONFIGURATION)
    if isinstance(path, Error):
        return path
    if path is None:
        return Configuration()
    if not path:
        return Error(ErrorKind.CONFIGURATION, "--config requires a non-empty path")
    return read_yaml(Path(path), "configuration", parse_configuration)


def check_registered_plugins(directory: Path, enabled: tuple[PluginName, ...]) -> Error | None:
    for name in enabled:
        try:
            registered = (directory / "plugins" / name.value).is_dir()
        except OSError:
            registered = False
        if not registered:
            return unregistered_plugin(name.value)
    return None


def check_access(
    operation: ProtectedOperation, caller: Caller, rules_file: Path | None,
) -> Error | None:
    scope_error = authorize_scope(caller, operation)
    if scope_error is not None or rules_file is None:
        return scope_error
    rules = read_yaml(rules_file, "access rules", parse_access_rules)
    return rules if isinstance(rules, Error) else authorize_role(caller, operation, rules)


def run_protected[T](
    operation: ProtectedOperation, caller: Caller, rules_file: Path | None, perform: Callable[[], T | Error],
) -> T | Error:
    denied = check_access(operation, caller, rules_file)
    return perform() if denied is None else denied


def inspect_rules_file(path: Path | None) -> RulesFileFormat:
    if path is None:
        return RulesFileFormat.NOT_CONFIGURED
    try:
        if not path.is_file():
            return RulesFileFormat.MISSING
        file_format = classify_rules_extension(path.suffix)
        if file_format is not RulesFileFormat.UNKNOWN:
            return file_format
        return classify_rules_content(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return RulesFileFormat.UNREADABLE


def read_schema(path: Path) -> StoredSchema:
    try:
        return parse_schema_version(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return UninitializedSchema()
    except UnicodeError:
        return Error(ErrorKind.VALIDATION, "Invalid stored schema version")


def run_schema_command(directory: Path, command: SchemaCommand) -> Response:
    path = directory / "schema_version"
    operation = {
        SchemaCommand.INIT: initialize_schema,
        SchemaCommand.VERSION: current_schema_version,
        SchemaCommand.UPGRADE: upgrade_schema,
    }[command]
    result = operation(read_schema(path))
    if not isinstance(result, SchemaChange):
        return result
    with lock_data_dir(directory):
        result = operation(read_schema(path))
        if not isinstance(result, SchemaChange):
            return result
        write_text_atomically(path, f"{result.version.number}\n")
        return result.response


def run_mutation(path: Path, command: Mutation) -> Blueprint | Deleted | Error:
    with lock_data_dir(path.parent):
        state = read_state(path, parse_stored_blueprint, "blueprints")
        if isinstance(state, Error):
            return state
        result = mutate(state, command)
        if isinstance(result, Error):
            return result
        write_state(path, result.state, encode_blueprint)
        return result.response


def read_stdin[T](parse: Callable[[object], T | Error]) -> T | Error:
    decoded = decode_json(sys.stdin.buffer.read())
    return decoded if isinstance(decoded, Error) else parse(decoded)


def run_blueprint_create(path: Path) -> Blueprint | Deleted | Error:
    draft = read_stdin(parse_draft)
    if isinstance(draft, Error):
        return draft
    timestamp = datetime.now(UTC).replace(microsecond=0)
    return run_mutation(path, Create(Blueprint(uuid4(), timestamp, draft)))


def run_record_mutation[T, Result](
    store: RecordStore[T], change: Callable[[tuple[T, ...]], RecordChange[T, Result] | Error],
) -> Result | Error:
    with lock_data_dir(store.path.parent):
        state = store.read()
        if isinstance(state, Error):
            return state
        result = change(state)
        if isinstance(result, Error):
            return result
        if result.state != state:
            write_state(store.path, result.state, store.encode_record)
        return result.response


def run_record_create[T, Parent, DraftType](
    store: RecordStore[T],
    parse: Callable[[object], DraftType | Error],
    read_parents: Callable[[], tuple[Parent, ...] | Error],
    create: Callable[
        [tuple[T, ...], tuple[Parent, ...], DraftType, UUID, datetime], RecordChange[T, T] | Error
    ],
) -> T | Error:
    draft = read_stdin(parse)
    if isinstance(draft, Error):
        return draft

    def change(state: tuple[T, ...]) -> RecordChange[T, T] | Error:
        parents = read_parents()
        if isinstance(parents, Error):
            return parents
        return create(state, parents, draft, uuid4(), datetime.now(UTC).replace(microsecond=0))

    return run_record_mutation(store, change)


def run_module_command(directory: Path, command: ModuleCommand) -> Module | ModuleList | Error:
    store = module_store(directory)
    match command:
        case ReadModuleDraft():
            return run_record_create(store, parse_module_draft, partial(read_units, directory), create_module)
        case FlashModule():
            return run_record_mutation(store, partial(flash_module, command=command))
        case GetModule(identifier):
            modules = store.read()
            return modules if isinstance(modules, Error) else find_record(modules, identifier, "module")
        case ListModules():
            modules = store.read()
            return modules if isinstance(modules, Error) else ModuleList(list_modules(modules, command))


def run_tag_command(directory: Path, command: TagCommand) -> Tag | TagList | Deleted | Error:
    store = tag_store(directory)
    match command:
        case ReadTagDraft():
            return run_record_create(store, parse_tag_draft, module_store(directory).read, create_tag)
        case DeleteTag():
            return run_record_mutation(store, partial(delete_tag, command=command))
        case GetTag(identifier):
            tags = store.read()
            return tags if isinstance(tags, Error) else find_record(tags, identifier, "tag")
        case ListTags():
            tags = store.read()
            return tags if isinstance(tags, Error) else TagList(list_tags(tags, command))


def run_allocation_create(blueprint_path: Path, allocation_path: Path) -> CreatedAllocations | Error:
    request = read_stdin(parse_allocation_request)
    if isinstance(request, Error):
        return request

    with lock_data_dir(allocation_path.parent):
        blueprints = read_state(blueprint_path, parse_stored_blueprint, "blueprints")
        if isinstance(blueprints, Error):
            return blueprints
        blueprint = find_blueprint_by_name(blueprints, request.blueprint_name)
        if isinstance(blueprint, Error):
            return blueprint
        allocations = read_state(allocation_path, parse_stored_allocation, "allocations")
        if isinstance(allocations, Error):
            return allocations

        timestamp = datetime.now(UTC).replace(microsecond=0)
        identities = tuple((index, uuid4()) for index in allocation_indices(blueprint))
        created = create_allocations(request, identities, timestamp)
        write_state(allocation_path, allocations + created, encode_stored_allocation)
        return CreatedAllocations(created)


def run_allocation_mutation(
    path: Path, change: Callable[[Allocations], AllocationChange | Error],
) -> Accepted | Deleted | Error:
    with lock_data_dir(path.parent):
        allocations = read_state(path, parse_stored_allocation, "allocations")
        if isinstance(allocations, Error):
            return allocations
        result = change(allocations)
        if isinstance(result, Error):
            return result
        if result.state != allocations:
            write_state(path, result.state, encode_stored_allocation)
        return result.response


def run_unit_create(path: Path) -> CreatedUnit | Error:
    draft = read_stdin(parse_unit_draft)
    if isinstance(draft, Error):
        return draft

    with lock_data_dir(path.parent):
        units = read_state(path, parse_stored_unit, "units")
        if isinstance(units, Error):
            return units
        timestamp = datetime.now(UTC).replace(microsecond=0)
        created = create_unit(units, draft, uuid4(), timestamp)
        if isinstance(created, Error):
            return created
        write_state(path, (*units, created), encode_unit)
        return CreatedUnit(created)


def run_unit_transition(path: Path, command: TransitionUnit) -> Unit | Error:
    with lock_data_dir(path.parent):
        units = read_state(path, parse_stored_unit, "units")
        if isinstance(units, Error):
            return units
        result = transition_unit(units, command)
        if isinstance(result, Error):
            return result
        modules = module_store(path.parent).read()
        if isinstance(modules, Error):
            return modules
        write_state(path, result.state, encode_unit)
        return attach_modules(result.response, modules)


def run_unit_query(directory: Path, command: UnitQuery) -> Unit | UnitList | LedgerCapabilities | Error:
    units = read_units(directory)
    if isinstance(units, Error):
        return units
    result = query_units(units, command)
    if isinstance(result, (Error, LedgerCapabilities)):
        return result
    modules = module_store(directory).read()
    if isinstance(modules, Error):
        return modules
    if isinstance(result, Unit):
        return attach_modules(result, modules)
    return UnitList(tuple(attach_modules(unit, modules) for unit in result))


def run(invocation: Invocation, revision: Revision, caller: Caller, rules_file: Path | None) -> Response:
    command = invocation.command
    if isinstance(command, CheckReadiness):
        return rules_file_readiness(inspect_rules_file(rules_file))
    if isinstance(command, SchemaCommand):
        return run_schema_command(invocation.data_dir, command)

    path = invocation.data_dir / "blueprints.json"
    allocation_path = invocation.data_dir / "allocations.json"
    if isinstance(command, (ReadModuleDraft, GetModule, FlashModule, ListModules)):
        return run_module_command(invocation.data_dir, command)
    if isinstance(command, (ReadTagDraft, GetTag, DeleteTag, ListTags)):
        return run_tag_command(invocation.data_dir, command)
    if isinstance(command, ReadAllocationRequest):
        return run_allocation_create(path, allocation_path)
    if isinstance(command, ReadBindingRequest):
        request = read_stdin(partial(parse_binding_request, revision=revision))
        if isinstance(request, Error):
            return request
        return run_allocation_mutation(allocation_path, partial(bind_allocations, request=request))
    if isinstance(command, (DeleteAllocationIds, DeleteAllocationAssignment)):
        return run_allocation_mutation(allocation_path, partial(delete_allocations, request=command))
    if isinstance(command, (ListAllocations, GetAllocation)):
        allocations = read_state(allocation_path, parse_stored_allocation, "allocations")
        return allocations if isinstance(allocations, Error) else query_allocations(allocations, command)
    if isinstance(command, ReadUnitDraft):
        return run_unit_create(invocation.data_dir / "units.json")
    if isinstance(command, TransitionUnit):
        return run_unit_transition(invocation.data_dir / "units.json", command)
    if isinstance(command, (ListUnits, GetUnit, ListLedgerCapabilities)):
        return run_unit_query(invocation.data_dir, command)
    if isinstance(command, ReadStdin):
        return run_protected(ProtectedOperation.CREATE, caller, rules_file, partial(run_blueprint_create, path))
    if isinstance(command, (Delete, DeleteNames)):
        return run_protected(ProtectedOperation.DELETE, caller, rules_file, partial(run_mutation, path, command))
    state = read_state(path, parse_stored_blueprint, "blueprints")
    if isinstance(state, Error):
        return state
    return query(state, command)


def dispatch(
    directory: str | None, arguments: tuple[str, ...], options: GlobalOptions,
    configuration: Configuration, revision: Revision,
) -> Response | DiscoverVersion:
    caller = parse_caller(options)
    if isinstance(caller, Error):
        return caller
    rules_file = select_rules_file(configuration.rules_file, options)
    if isinstance(rules_file, Error):
        return rules_file
    invocation = parse_invocation(directory, arguments, revision)
    if isinstance(invocation, (Error, DiscoverVersion)):
        return invocation
    try:
        return run(invocation, revision, caller, rules_file)
    except (OSError, ValueError) as exc:
        return Error(ErrorKind.VALIDATION, f"Could not complete operation: {exc}")


def startup_configuration(options: GlobalOptions, directory: str | None) -> Configuration | Error:
    configuration = load_configuration(options)
    if isinstance(configuration, Error):
        return configuration
    error = check_registered_plugins(Path(directory or "."), configuration.enabled_plugins)
    return configuration if error is None else error


def print_result(result: Response, revision: Revision) -> int:
    print(json.dumps(encode_response(result, revision)))
    if isinstance(result, ReadinessReport):
        return int(result.status is ReadinessStatus.FAIL)
    return int(isinstance(result, Error))


def main(arguments: tuple[str, ...]) -> int:
    options, command = split_global_options(arguments)
    directory, command = locate_data_directory(command)
    configuration = startup_configuration(options, directory)
    if isinstance(configuration, Error):
        print(json.dumps({"error": configuration.error, "detail": configuration.detail}))
        return 1
    revision = negotiate_revision(options)
    if isinstance(revision, Error):
        return print_result(revision, MIN_REVISION)
    result = dispatch(directory, command, options, configuration, revision)
    if isinstance(result, DiscoverVersion):
        print(json.dumps({"max_revision": MAX_REVISION, "min_revision": MIN_REVISION}))
        return 0
    return print_result(result, revision)


if __name__ == "__main__":
    # Resource counts have no upper bound in the format.
    sys.set_int_max_str_digits(0)
    sys.exit(main(tuple(sys.argv[1:])))
