import json
import os
import re
import sys
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum
from functools import partial
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Callable, Generic, Iterator, Mapping, TypeVar
from uuid import UUID, uuid4

from fcntl import LOCK_EX, flock
from yaml import YAMLError, safe_load


class ErrorKind(str, Enum):
    VALIDATION = "validation_error"
    NOT_FOUND = "not_found"
    INVALID_TRANSITION = "invalid_transition"
    CONFLICT = "conflict"
    INVALID_OPERATION = "invalid_operation"
    DUPLICATE_ASSIGNMENT = "duplicate_assignment"
    INVALID_IMAGE = "invalid_image"
    FLASH_FAILED = "flash_failed"
    UNKNOWN_COMMAND = "unknown_command"
    PARSE_ERROR = "parse_error"
    UNSUPPORTED_REVISION = "unsupported_revision"
    REVISION_TOO_LOW = "revision_too_low"
    CONFIGURATION = "configuration_error"
    FORBIDDEN = "forbidden"


@dataclass(frozen=True)
class Error:
    kind: ErrorKind
    detail: str


T = TypeVar("T")
R = TypeVar("R")
P = TypeVar("P")
I = TypeVar("I")


@dataclass(frozen=True)
class Ok(Generic[T]):
    value: T


Result = Ok[T] | Error


class Revision(Enum):
    V1_0 = (1, 0)
    V1_1 = (1, 1)
    V1_2 = (1, 2)

    def __str__(self) -> str:
        major, minor = self.value
        return f"{major}.{minor}"

    def supports(self, minimum: "Revision") -> bool:
        return self.value >= minimum.value


MIN_REVISION = Revision.V1_0
MAX_REVISION = Revision.V1_2


class Scope(Enum):
    PROJECT = "project"
    SYSTEM = "system"


class ProtectedOperation(Enum):
    CREATE = "blueprint:create"
    DELETE = "blueprint:delete"


@dataclass(frozen=True)
class AccessRule:
    operation: ProtectedOperation
    role: str


@dataclass(frozen=True)
class Caller:
    scope: Scope = Scope.PROJECT
    role: str | None = None


@dataclass(frozen=True)
class Configuration:
    rules_file: Path | None = None
    enabled_plugins: tuple[str, ...] = ()


class CheckResult(str, Enum):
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


class RulesFormat(Enum):
    UNCONFIGURED = "No rules file configured"
    MISSING = "Rules file does not exist"
    YAML = "Rules file is YAML"
    JSON = "Rules file is JSON, which is unsupported"
    UNKNOWN = "Rules file format is unsupported"
    UNREADABLE = "Rules file could not be read"


@dataclass(frozen=True)
class SchemaVersion:
    value: int


@dataclass(frozen=True)
class SchemaAbsent:
    pass


@dataclass(frozen=True)
class SchemaCreated:
    pass


@dataclass(frozen=True)
class SchemaUpToDate:
    version: SchemaVersion


@dataclass(frozen=True)
class SchemaUpgraded:
    version: SchemaVersion


SCHEMA_HEAD = SchemaVersion(1)


@dataclass(frozen=True)
class Requirement:
    resource_type: str
    resource_count: int


@dataclass(frozen=True)
class ConstrainedRequirement(Requirement):
    capabilities: tuple[str, ...]


@dataclass(frozen=True)
class BlueprintInput:
    name: str
    requirement_sets: tuple[Requirement, ...]


@dataclass(frozen=True)
class Blueprint:
    definition: BlueprintInput
    uuid: UUID
    created_at: datetime


Catalog = tuple[Blueprint, ...]


@dataclass(frozen=True)
class AllocationRequest:
    blueprint_name: str


@dataclass(frozen=True)
class Unassigned:
    pass


@dataclass(frozen=True)
class Assigned:
    identifier: str


@dataclass(frozen=True)
class Unbound:
    status = "unbound"
    assignment = Unassigned()


@dataclass(frozen=True)
class Bound:
    assignment: Assigned
    status = "bound"


@dataclass(frozen=True)
class LegacyBinding:
    # Preserve status and assignment pairs accepted by earlier versions.
    status: str
    assignment: Unassigned | Assigned


Binding = Bound | Unbound | LegacyBinding


@dataclass(frozen=True)
class NoTenant:
    pass


@dataclass(frozen=True)
class TenantId:
    value: str


Tenant = NoTenant | TenantId


@dataclass(frozen=True)
class Allocation:
    uuid: UUID
    blueprint_name: str
    requirement_set_index: int
    binding: Binding
    created_at: datetime
    tenant: Tenant = NoTenant()


@dataclass(frozen=True)
class AllocationList:
    records: tuple[Allocation, ...]


@dataclass(frozen=True)
class CreatedAllocations:
    records: tuple[Allocation, ...]


@dataclass(frozen=True)
class MatchAssignment:
    assignment: Assigned

    def matches(self, allocation: Allocation) -> bool:
        return allocation.binding.assignment == self.assignment


@dataclass(frozen=True)
class MatchStatus:
    status: str

    def matches(self, allocation: Allocation) -> bool:
        return allocation.binding.status == self.status


AllocationFilter = MatchAssignment | MatchStatus


@dataclass(frozen=True)
class UnitAttributes:
    category: str
    manufacturer: str
    host: str
    capacity: int
    capabilities: frozenset[str]


@dataclass(frozen=True)
class TopLevel:
    pass


@dataclass(frozen=True)
class UnitReference:
    identifier: str


@dataclass(frozen=True)
class UnitRequest:
    attributes: UnitAttributes
    parent: TopLevel | UnitReference


class UnitStatus(str, Enum):
    ACTIVE = "active"
    INACTIVE = "inactive"


@dataclass(frozen=True)
class LegacyUnitStatus:
    value: str


@dataclass(frozen=True)
class Unit:
    uuid: UUID
    attributes: UnitAttributes
    status: UnitStatus | LegacyUnitStatus
    parent: TopLevel | UUID
    module_uuids: tuple[UUID, ...]
    created_at: datetime

    @property
    def reserved_capacity(self) -> int:
        return self.attributes.capacity if self.status is UnitStatus.INACTIVE else 0


@dataclass(frozen=True)
class UnitList:
    records: tuple[Unit, ...]


@dataclass(frozen=True)
class CapabilityLedger:
    capabilities: frozenset[str]


ScalarFields = Mapping[str, str | int | None]


@dataclass(frozen=True)
class FieldFilter:
    field: str
    value: str

    def matches(self, fields: ScalarFields) -> bool:
        if self.field not in fields:
            return False
        value = fields[self.field]
        return self.value == ("null" if value is None else str(value))


@dataclass(frozen=True)
class Unflashed:
    pass


@dataclass(frozen=True)
class ModuleReference:
    identifier: str


@dataclass(frozen=True)
class ModuleRequest:
    unit: UnitReference
    component_type: str
    firmware: UUID | Unflashed


@dataclass(frozen=True)
class Module:
    uuid: UUID
    unit_uuid: UUID
    component_type: str
    firmware: UUID | Unflashed
    created_at: datetime


@dataclass(frozen=True)
class ModuleList:
    records: tuple[Module, ...]


@dataclass(frozen=True)
class TagRequest:
    module: ModuleReference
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
class TagList:
    records: tuple[Tag, ...]


@dataclass(frozen=True)
class Create:
    protected_operation = ProtectedOperation.CREATE


@dataclass(frozen=True)
class ListBlueprints:
    pass


@dataclass(frozen=True)
class BlueprintId:
    value: UUID

    def matches(self, blueprint: Blueprint) -> bool:
        return blueprint.uuid == self.value


@dataclass(frozen=True)
class BlueprintName:
    value: str

    def matches(self, blueprint: Blueprint) -> bool:
        return blueprint.definition.name == self.value


@dataclass(frozen=True)
class Get:
    reference: BlueprintId | BlueprintName


@dataclass(frozen=True)
class DeleteOne:
    identifier: str
    protected_operation = ProtectedOperation.DELETE


@dataclass(frozen=True)
class DeleteNames:
    names: tuple[str, ...]
    protected_operation = ProtectedOperation.DELETE


BlueprintCommand = Create | ListBlueprints | Get | DeleteOne | DeleteNames


@dataclass(frozen=True)
class CreateAllocations:
    pass


@dataclass(frozen=True)
class ListAllocations:
    filters: tuple[AllocationFilter, ...]


@dataclass(frozen=True)
class GetAllocation:
    identifier: str


@dataclass(frozen=True)
class BindAllocations:
    pass


@dataclass(frozen=True)
class AllocationReference:
    identifier: str


class BindOperation(str, Enum):
    ADD = "add"
    REMOVE = "remove"


@dataclass(frozen=True)
class BindRequest:
    assignment: Assigned
    operations: tuple[tuple[AllocationReference, BindOperation], ...]
    tenant: Tenant


@dataclass(frozen=True)
class DeleteAllocationAssignment:
    assignment: Assigned


@dataclass(frozen=True)
class DeleteAllocationIds:
    references: tuple[AllocationReference, ...]


AllocationCommand = (
    CreateAllocations | ListAllocations | GetAllocation | BindAllocations
    | DeleteAllocationAssignment | DeleteAllocationIds
)


@dataclass(frozen=True)
class CreateUnit:
    pass


@dataclass(frozen=True)
class ListUnits:
    filters: tuple[FieldFilter, ...]


@dataclass(frozen=True)
class GetUnit:
    reference: UnitReference


@dataclass(frozen=True)
class ActivateUnit:
    reference: UnitReference
    source = UnitStatus.INACTIVE
    target = UnitStatus.ACTIVE


@dataclass(frozen=True)
class DeactivateUnit:
    reference: UnitReference
    source = UnitStatus.ACTIVE
    target = UnitStatus.INACTIVE


@dataclass(frozen=True)
class ListCapabilities:
    pass


@dataclass(frozen=True)
class CreateModule:
    pass


@dataclass(frozen=True)
class ListModules:
    filters: tuple[FieldFilter, ...]


@dataclass(frozen=True)
class GetModule:
    reference: ModuleReference


@dataclass(frozen=True)
class FlashModule:
    reference: ModuleReference
    image: UUID


@dataclass(frozen=True)
class CreateTag:
    pass


@dataclass(frozen=True)
class ListTags:
    filters: tuple[FieldFilter, ...]


@dataclass(frozen=True)
class GetTag:
    identifier: str


@dataclass(frozen=True)
class DeleteTag:
    identifier: str


UnitCommand = CreateUnit | ListUnits | GetUnit | ActivateUnit | DeactivateUnit
ModuleCommand = CreateModule | ListModules | GetModule | FlashModule
TagCommand = CreateTag | ListTags | GetTag | DeleteTag


class SchemaCommand(Enum):
    INIT = "init"
    VERSION = "version"
    UPGRADE = "upgrade"


@dataclass(frozen=True)
class CheckReadiness:
    pass


Command = BlueprintCommand | AllocationCommand | UnitCommand | ListCapabilities | ModuleCommand | TagCommand | SchemaCommand


@dataclass(frozen=True)
class Invocation:
    data_dir: Path
    command: Command


@dataclass(frozen=True)
class DiscoverVersion:
    pass


class GlobalOption(Enum):
    REVISION = "--revision"
    CONFIG = "--config"
    RULES_FILE = "--rules-file"
    ROLE = "--role"
    SCOPE = "--scope"


@dataclass(frozen=True)
class MissingOptionValue:
    pass


@dataclass(frozen=True)
class GlobalArguments:
    options: tuple[tuple[GlobalOption, str | MissingOptionValue], ...]
    command_args: tuple[str, ...]

    def values(self, option: GlobalOption) -> Result[tuple[str, ...]]:
        values = tuple(value for key, value in self.options if key is option)
        if any(isinstance(value, MissingOptionValue) for value in values):
            return Error(ErrorKind.PARSE_ERROR, f"{option.value} requires a value")
        return Ok(tuple(value for value in values if isinstance(value, str)))


@dataclass(frozen=True)
class Deleted:
    count: int


@dataclass(frozen=True)
class Accepted:
    pass


BlueprintPayload = Blueprint | Catalog | Deleted
Payload = (
    BlueprintPayload | Allocation | AllocationList | CreatedAllocations | Accepted | Unit | UnitList | CapabilityLedger
    | Module | ModuleList | Tag | TagList | Readiness | SchemaCreated | SchemaVersion | SchemaUpToDate | SchemaUpgraded
)


@dataclass(frozen=True)
class Change:
    catalog: Catalog
    payload: Blueprint | Deleted


@dataclass(frozen=True)
class AllocationChange(Generic[T]):
    records: tuple[Allocation, ...]
    payload: T


@dataclass(frozen=True)
class UnitChange:
    records: tuple[Unit, ...]
    unit: Unit


@dataclass(frozen=True)
class ResourceChange(Generic[R, T]):
    records: tuple[R, ...]
    payload: T


Operation = Callable[[Catalog], Result[BlueprintPayload | Change]]


def invalid(detail: str) -> Error:
    return Error(ErrorKind.VALIDATION, detail)


def configuration_error(detail: str) -> Error:
    return Error(ErrorKind.CONFIGURATION, detail)


def decode_yaml(source: str) -> Result[object]:
    try:
        return Ok(safe_load(source))
    except (YAMLError, RecursionError, ValueError) as error:
        return configuration_error(f"Invalid YAML: {error}")


def parse_configuration(raw: object, base: Path) -> Result[Configuration]:
    if raw is None:
        return Ok(Configuration())
    if not isinstance(raw, dict):
        return configuration_error("Configuration must be a YAML mapping")
    rules_file = None
    if "rules_file" in raw:
        value = raw["rules_file"]
        if not isinstance(value, str) or not value or "\0" in value:
            return configuration_error("rules_file must be a non-empty string path")
        rules_file = base / value
    plugins = raw.get("enabled_plugins", [])
    if not isinstance(plugins, list) or any(not isinstance(name, str) for name in plugins):
        return configuration_error("enabled_plugins must be a list of strings")
    return Ok(Configuration(rules_file, tuple(plugins)))


def validate_plugins(enabled: tuple[str, ...], registered: frozenset[str]) -> Result[None]:
    for name in enabled:
        if name not in registered:
            return configuration_error(f"Unregistered plugin: {name!r}")
    return Ok(None)


def parse_rules(raw: object) -> Result[tuple[AccessRule, ...]]:
    if raw is None:
        return Ok(())
    if not isinstance(raw, dict):
        return configuration_error("Rules file must be a YAML mapping")
    rules: tuple[AccessRule, ...] = ()
    for operation in ProtectedOperation:
        if operation.value in raw:
            role = raw[operation.value]
            if not isinstance(role, str):
                return configuration_error(f"Required role for {operation.value} must be a string")
            rules += (AccessRule(operation, role),)
    return Ok(rules)


def authorize(caller: Caller, operation: ProtectedOperation, rules: tuple[AccessRule, ...]) -> Result[None]:
    if caller.scope is Scope.SYSTEM:
        return Error(ErrorKind.FORBIDDEN, f"System scope is unsupported for {operation.value}")
    required = next((rule for rule in rules if rule.operation is operation), None)
    if required is not None and caller.role != required.role:
        return Error(ErrorKind.FORBIDDEN, f"{operation.value} requires the {required.role!r} role")
    return Ok(None)


def rules_format_from_extension(path: Path) -> RulesFormat | None:
    match path.suffix:
        case ".yaml" | ".yml":
            return RulesFormat.YAML
        case ".json":
            return RulesFormat.JSON
        case _:
            return None


def rules_format_from_content(source: str) -> RulesFormat:
    return RulesFormat.JSON if source.lstrip().startswith("{") else RulesFormat.UNKNOWN


def readiness(rules_format: RulesFormat) -> Readiness:
    result = CheckResult.PASS if rules_format in (RulesFormat.UNCONFIGURED, RulesFormat.YAML) else CheckResult.FAIL
    return Readiness((ReadinessCheck("rules_file_format", result, rules_format.value),))


def parse_schema_version(source: str) -> Result[SchemaVersion]:
    decoded = decode_json(source)
    if isinstance(decoded, Error):
        return decoded
    raw = decoded.value
    if isinstance(raw, dict):
        version = raw.get("version")
        if isinstance(version, str) and re.fullmatch(r"-?[0-9]+", version):
            return Ok(SchemaVersion(int(version)))
    return invalid("Invalid stored schema version")


def schema_version(state: SchemaAbsent | SchemaVersion) -> Result[SchemaVersion]:
    if isinstance(state, SchemaAbsent):
        return Error(ErrorKind.NOT_FOUND, "Schema has not been initialized")
    if state.value < 1:
        return invalid("Stored schema version must be upgraded")
    return Ok(state)


def upgrade_schema(state: SchemaAbsent | SchemaVersion) -> Result[SchemaUpToDate | SchemaUpgraded]:
    if isinstance(state, SchemaAbsent):
        return Error(ErrorKind.NOT_FOUND, "Schema has not been initialized")
    if state.value < SCHEMA_HEAD.value:
        return Ok(SchemaUpgraded(SCHEMA_HEAD))
    if state == SCHEMA_HEAD:
        return Ok(SchemaUpToDate(state))
    return invalid("Stored schema version is newer than the schema head")


def require_revision(revision: Revision, minimum: Revision, feature: str) -> Result[Revision]:
    if revision.supports(minimum):
        return Ok(revision)
    return Error(ErrorKind.REVISION_TOO_LOW, f"{feature} requires revision {minimum} or higher")


def reject_json_constant(token: str) -> None:
    raise ValueError(f"Invalid JSON constant {token}")


def decode_json(source: str) -> Result[object]:
    try:
        return Ok(json.loads(source, parse_constant=reject_json_constant))
    except (ValueError, RecursionError) as error:
        return invalid(f"Invalid JSON: {error}")


def parse_requirement(raw: object, index: int) -> Result[Requirement]:
    path = f"requirement_sets[{index}]"
    if not isinstance(raw, dict):
        return invalid(f"{path} must be an object")

    resource_type = raw.get("resource_type")
    resource_count = raw.get("resource_count")
    resource_type_ok = isinstance(resource_type, str)
    resource_count_ok = type(resource_count) is int and resource_count >= 1
    has_capabilities = "capabilities" in raw
    capabilities = raw.get("capabilities")
    capabilities_ok = isinstance(capabilities, list) and all(
        isinstance(capability, str) for capability in capabilities
    )
    unsupported = tuple(
        f"{path} contains unsupported key {key!r}"
        for key in raw
        if key not in ("resource_type", "resource_count", "capabilities")
    )
    constraints = (
        (resource_type_ok, f"{path}.resource_type must be present and a string"),
        (resource_count_ok, f"{path}.resource_count must be present and a positive integer"),
        (not has_capabilities or capabilities_ok, f"{path}.capabilities must be an array of strings"),
    )
    failures = tuple(detail for valid, detail in constraints if not valid) + unsupported
    if failures:
        return invalid(". ".join(failures))
    if has_capabilities:
        return Ok(ConstrainedRequirement(resource_type, resource_count, tuple(capabilities)))
    return Ok(Requirement(resource_type, resource_count))


def parse_blueprint_input(raw: object) -> Result[BlueprintInput]:
    if not isinstance(raw, dict):
        return invalid("Input must be a JSON object with name and requirement_sets fields")

    name = raw.get("name")
    name_errors = (
        () if isinstance(name, str) and name else ("name must be present and a non-empty string",)
    )
    requirement_sets = raw.get("requirement_sets")
    if not isinstance(requirement_sets, list) or not requirement_sets:
        requirement_error = "requirement_sets must be present and a non-empty array"
        return invalid(". ".join((*name_errors, requirement_error)))

    parsed_sets = tuple(parse_requirement(value, index) for index, value in enumerate(requirement_sets))
    failures = name_errors + tuple(result.detail for result in parsed_sets if isinstance(result, Error))
    if failures:
        return invalid(". ".join(failures))
    return Ok(BlueprintInput(name, tuple(result.value for result in parsed_sets if isinstance(result, Ok))))


def timestamp(value: datetime) -> str:
    return value.isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_metadata(identifier: object, created_at: object, record: str) -> Result[tuple[UUID, datetime]]:
    parsed = parse_record_metadata(identifier, created_at, record)
    if isinstance(parsed, Ok) and parsed.value[0].version != 4:
        return invalid(f"Stored {record} has an invalid UUID or creation timestamp")
    return parsed


def parse_record_metadata(identifier: object, created_at: object, record: str) -> Result[tuple[UUID, datetime]]:
    if not isinstance(identifier, str) or not isinstance(created_at, str):
        return invalid(f"Stored {record}s require a UUID and a creation timestamp")
    invalid_metadata = invalid(f"Stored {record} has an invalid UUID or creation timestamp")
    try:
        parsed_uuid = UUID(identifier)
        parsed_time = datetime.strptime(created_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return invalid_metadata
    if str(parsed_uuid) != identifier or timestamp(parsed_time) != created_at:
        return invalid_metadata
    return Ok((parsed_uuid, parsed_time))


def parse_stored_blueprint(raw: object) -> Result[Blueprint]:
    if not isinstance(raw, dict):
        return invalid("Stored blueprint must be a JSON object")
    definition = parse_blueprint_input(raw)
    if isinstance(definition, Error):
        return definition
    metadata = parse_metadata(raw.get("uuid"), raw.get("created_at"), "blueprint")
    if isinstance(metadata, Error):
        return metadata
    return Ok(Blueprint(definition.value, *metadata.value))


def parse_allocation_request(raw: object) -> Result[AllocationRequest]:
    if not isinstance(raw, dict):
        return invalid("Input must be a JSON object with a blueprint_name field")
    name = raw.get("blueprint_name")
    if not isinstance(name, str) or not name:
        return invalid("blueprint_name must be present and a non-empty string")
    return Ok(AllocationRequest(name))


def parse_bind_tenant(raw: dict, revision: Revision) -> Result[Tenant]:
    if "tenant_id" not in raw:
        return Ok(NoTenant())
    allowed = require_revision(revision, Revision.V1_1, "tenant_id in allocation bind")
    if isinstance(allowed, Error):
        return allowed
    tenant_id = raw["tenant_id"]
    if not isinstance(tenant_id, str):
        return invalid("tenant_id must be a string")
    return Ok(TenantId(tenant_id))


def parse_bind_request(revision: Revision, raw: object) -> Result[BindRequest]:
    if not isinstance(raw, dict):
        return invalid("Input must be a JSON object with assignment_id and allocations fields")
    tenant = parse_bind_tenant(raw, revision)
    if isinstance(tenant, Error):
        return tenant
    assignment = raw.get("assignment_id")
    if not isinstance(assignment, str) or not assignment:
        return invalid("assignment_id must be present and a non-empty string")
    operations = raw.get("allocations")
    if not isinstance(operations, dict) or not operations:
        return invalid("allocations must be present and a non-empty object")
    by_value = {operation.value: operation for operation in BindOperation}
    try:
        parsed = tuple(
            (AllocationReference(identifier), by_value[operation])
            for identifier, operation in operations.items()
        )
    except (KeyError, TypeError):
        return Error(ErrorKind.INVALID_OPERATION, 'Allocation operations must be "add" or "remove"')
    return Ok(BindRequest(Assigned(assignment), parsed, tenant.value))


def parse_stored_binding(status: str, assignment: Assigned | Unassigned) -> Binding:
    match status, assignment:
        case "bound", Assigned():
            return Bound(assignment)
        case "unbound", Unassigned():
            return Unbound()
        case _:
            return LegacyBinding(status, assignment)


def parse_stored_allocation(raw: object) -> Result[Allocation]:
    if not isinstance(raw, dict):
        return invalid("Stored allocation must be a JSON object")
    request = parse_allocation_request(raw)
    if isinstance(request, Error):
        return request
    index = raw.get("requirement_set_index")
    if type(index) is not int or index < 0:
        return invalid("requirement_set_index must be a non-negative integer")
    status = raw.get("binding_status")
    if not isinstance(status, str):
        return invalid("binding_status must be a string")
    assignment_id = raw.get("assignment_id")
    if "assignment_id" not in raw or (assignment_id is not None and not isinstance(assignment_id, str)):
        return invalid("assignment_id must be present and a string or null")
    tenant_id = raw.get("tenant_id")
    if tenant_id is not None and not isinstance(tenant_id, str):
        return invalid("Stored tenant_id must be a string or null")
    tenant = NoTenant() if tenant_id is None else TenantId(tenant_id)
    assignment = Unassigned() if assignment_id is None else Assigned(assignment_id)
    metadata = parse_metadata(raw.get("uuid"), raw.get("created_at"), "allocation")
    if isinstance(metadata, Error):
        return metadata
    identifier, created_at = metadata.value
    binding = parse_stored_binding(status, assignment)
    return Ok(Allocation(identifier, request.value.blueprint_name, index, binding, created_at, tenant))


def parse_unit_attributes(raw: dict) -> Result[UnitAttributes]:
    category, manufacturer, host = (raw.get(field) for field in ("category", "manufacturer", "host"))
    capacity = raw.get("capacity")
    capabilities = raw.get("capabilities", [])
    constraints = (
        (isinstance(category, str) and bool(category), "category must be a non-empty string"),
        (isinstance(manufacturer, str) and bool(manufacturer), "manufacturer must be a non-empty string"),
        (isinstance(host, str) and bool(host), "host must be a non-empty string"),
        (type(capacity) is int and capacity >= 0, "capacity must be a non-negative integer"),
        (
            isinstance(capabilities, list) and all(isinstance(item, str) for item in capabilities),
            "capabilities must be an array of strings",
        ),
    )
    failures = tuple(detail for valid, detail in constraints if not valid)
    if failures:
        return invalid(". ".join(failures))
    return Ok(UnitAttributes(category, manufacturer, host, capacity, frozenset(capabilities)))


def parse_requested_parent(raw: dict) -> Result[TopLevel | UnitReference]:
    if "parent_uuid" not in raw:
        return Ok(TopLevel())
    parent = raw["parent_uuid"]
    if isinstance(parent, str) and parent:
        return Ok(UnitReference(parent))
    return invalid("parent_uuid must be a non-empty string")


def parse_unit_request(raw: object) -> Result[UnitRequest]:
    if not isinstance(raw, dict):
        return invalid("Input must be a JSON object with category, manufacturer, host, and capacity fields")
    attributes = parse_unit_attributes(raw)
    parent = parse_requested_parent(raw)
    system_fields = tuple(
        f"{field} is system-assigned"
        for field in ("uuid", "status", "module_uuids", "created_at")
        if field in raw
    )
    match attributes, parent, system_fields:
        case Ok(values), Ok(parent_reference), ():
            return Ok(UnitRequest(values, parent_reference))
        case _:
            failures = tuple(result.detail for result in (attributes, parent) if isinstance(result, Error))
            return invalid(". ".join(failures + system_fields))


def parse_stored_unit(raw: object) -> Result[Unit]:
    if not isinstance(raw, dict):
        return invalid("Stored unit must be a JSON object")
    attributes = parse_unit_attributes(raw)
    if isinstance(attributes, Error):
        return attributes
    metadata = parse_metadata(raw.get("uuid"), raw.get("created_at"), "unit")
    if isinstance(metadata, Error):
        return metadata
    status = raw.get("status")
    if not isinstance(status, str) or not status:
        return invalid("Stored unit status must be a non-empty string")
    try:
        unit_status = UnitStatus(status)
    except ValueError:
        unit_status = LegacyUnitStatus(status)
    parent = raw.get("parent_uuid")
    if "parent_uuid" not in raw or (parent is not None and not isinstance(parent, str)):
        return invalid("Stored unit parent_uuid must be a UUID or null")
    modules = raw.get("module_uuids")
    if not isinstance(modules, list) or not all(isinstance(module, str) for module in modules):
        return invalid("Stored unit module_uuids must be an array of UUIDs")
    try:
        parent_reference = TopLevel() if parent is None else UUID(parent)
        module_uuids = tuple(sorted(map(UUID, modules)))
    except ValueError:
        return invalid("Stored unit has an invalid parent or module UUID")
    identifier, created_at = metadata.value
    return Ok(Unit(identifier, attributes.value, unit_status, parent_reference, module_uuids, created_at))


UUID_FORMAT = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def parse_image(raw: object) -> Result[UUID]:
    if isinstance(raw, str) and UUID_FORMAT.fullmatch(raw):
        return Ok(UUID(raw))
    return Error(ErrorKind.INVALID_IMAGE, "The firmware image must be a lowercase UUID")


def required_strings(raw: dict, fields: tuple[str, ...]) -> Result[tuple[str, ...]]:
    values: tuple[str, ...] = ()
    for field in fields:
        value = raw.get(field)
        if not isinstance(value, str) or not value:
            return invalid(f"{field} must be a non-empty string")
        values = (*values, value)
    return Ok(values)


def parse_module_request(raw: object) -> Result[ModuleRequest]:
    if not isinstance(raw, dict):
        return invalid("Module input must be a JSON object")
    required = required_strings(raw, ("unit_uuid", "component_type"))
    if isinstance(required, Error):
        return required
    unit_uuid, component_type = required.value
    image = raw.get("firmware_image")
    if image is None:
        return Ok(ModuleRequest(UnitReference(unit_uuid), component_type, Unflashed()))
    firmware = parse_image(image)
    if isinstance(firmware, Error):
        return firmware
    return Ok(ModuleRequest(UnitReference(unit_uuid), component_type, firmware.value))


def parse_stored_module(raw: object) -> Result[Module]:
    if not isinstance(raw, dict):
        return invalid("Stored module must be a JSON object")
    request = parse_module_request(raw)
    if isinstance(request, Error):
        return request
    metadata = parse_record_metadata(raw.get("uuid"), raw.get("created_at"), "module")
    if isinstance(metadata, Error):
        return metadata
    unit_uuid = request.value.unit.identifier
    if not UUID_FORMAT.fullmatch(unit_uuid):
        return invalid("Stored module unit_uuid must be a lowercase UUID")
    identifier, created_at = metadata.value
    return Ok(Module(identifier, UUID(unit_uuid), request.value.component_type, request.value.firmware, created_at))


def parse_tag_request(raw: object) -> Result[TagRequest]:
    if not isinstance(raw, dict):
        return invalid("Tag input must be a JSON object")
    required = required_strings(raw, ("module_uuid", "key", "value"))
    if isinstance(required, Error):
        return required
    module_uuid, key, value = required.value
    return Ok(TagRequest(ModuleReference(module_uuid), key, value))


def parse_stored_tag(raw: object) -> Result[Tag]:
    if not isinstance(raw, dict):
        return invalid("Stored tag must be a JSON object")
    request = parse_tag_request(raw)
    if isinstance(request, Error):
        return request
    metadata = parse_record_metadata(raw.get("uuid"), raw.get("created_at"), "tag")
    if isinstance(metadata, Error):
        return metadata
    module_uuid = request.value.module.identifier
    if not UUID_FORMAT.fullmatch(module_uuid):
        return invalid("Stored tag module_uuid must be a lowercase UUID")
    identifier, created_at = metadata.value
    return Ok(Tag(identifier, UUID(module_uuid), request.value.key, request.value.value, created_at))


def parse_records(
    source: str, collection: str, parse_record: Callable[[object], Result[T]]
) -> Result[tuple[T, ...]]:
    decoded = decode_json(source)
    if isinstance(decoded, Error):
        return decoded
    if not isinstance(decoded.value, list):
        return invalid(f"Stored {collection} must be a JSON array")
    parsed = tuple(map(parse_record, decoded.value))
    failure = next((result for result in parsed if isinstance(result, Error)), None)
    if failure is not None:
        return failure
    return Ok(tuple(result.value for result in parsed if isinstance(result, Ok)))


def create_blueprint(blueprint: Blueprint, catalog: Catalog) -> Result[Change]:
    name = blueprint.definition.name
    if any(existing.definition.name == name for existing in catalog):
        return Error(ErrorKind.CONFLICT, f"Blueprint name already exists: {name!r}")
    return Ok(Change(catalog + (blueprint,), blueprint))


def list_blueprints(catalog: Catalog) -> Ok[Catalog]:
    return Ok(tuple(sorted(catalog, key=lambda item: (item.created_at, item.definition.name, item.uuid))))


def find_blueprint(
    identifier: str, matches: Callable[[Blueprint], bool], catalog: Catalog
) -> Result[Blueprint]:
    blueprint = next(filter(matches, catalog), None)
    if blueprint is None:
        return Error(ErrorKind.NOT_FOUND, f"Blueprint not found: {identifier!r}")
    return Ok(blueprint)


def remove_blueprints(catalog: Catalog, identifiers: frozenset[UUID]) -> Ok[Change]:
    remaining = tuple(item for item in catalog if item.uuid not in identifiers)
    return Ok(Change(remaining, Deleted(len(catalog) - len(remaining))))


def delete_one(identifier: str, catalog: Catalog) -> Result[Change]:
    blueprint = find_blueprint(identifier, lambda item: str(item.uuid) == identifier, catalog)
    if isinstance(blueprint, Error):
        return blueprint
    return remove_blueprints(catalog, frozenset((blueprint.value.uuid,)))


def delete_names(names: tuple[str, ...], catalog: Catalog) -> Result[Change]:
    index = {item.definition.name: item.uuid for item in catalog}
    unresolved = tuple(name for name in names if name not in index)
    if unresolved:
        return Error(ErrorKind.NOT_FOUND, f"Blueprint names not found: {json.dumps(unresolved, ensure_ascii=False)}")
    return remove_blueprints(catalog, frozenset(index[name] for name in names))


def allocation_count(requirement: Requirement) -> int:
    if isinstance(requirement, ConstrainedRequirement) and "category=TYPE_A" in requirement.capabilities:
        return 2
    return 1


def allocation_indices(request: AllocationRequest, catalog: Catalog) -> Result[tuple[int, ...]]:
    name = request.blueprint_name
    blueprint = next((item for item in catalog if item.definition.name == name), None)
    if blueprint is None:
        return Error(ErrorKind.NOT_FOUND, f"Blueprint not found: {name!r}")
    return Ok(tuple(
        index
        for index, requirement in enumerate(blueprint.definition.requirement_sets)
        for _ in range(allocation_count(requirement))
    ))


def create_allocation(
    request: AllocationRequest, index: int, identifier: UUID, created_at: datetime
) -> Allocation:
    return Allocation(identifier, request.blueprint_name, index, Unbound(), created_at)


def list_allocations(
    filters: tuple[AllocationFilter, ...], records: tuple[Allocation, ...]
) -> Ok[AllocationList]:
    matching = (item for item in records if all(filter_.matches(item) for filter_ in filters))
    return Ok(AllocationList(tuple(sorted(matching, key=lambda item: (item.created_at, str(item.uuid))))))


def get_allocation(identifier: str, records: tuple[Allocation, ...]) -> Result[Allocation]:
    allocation = next((item for item in records if str(item.uuid) == identifier), None)
    if allocation is None:
        return Error(ErrorKind.NOT_FOUND, f"Allocation not found: {identifier!r}")
    return Ok(allocation)


def allocation_reference(allocation: Allocation) -> AllocationReference:
    return AllocationReference(str(allocation.uuid))


def resolve_allocations(
    references: tuple[AllocationReference, ...], records: tuple[Allocation, ...]
) -> Result[frozenset[AllocationReference]]:
    existing = frozenset(map(allocation_reference, records))
    unresolved = tuple(ref.identifier for ref in references if ref not in existing)
    if unresolved:
        return Error(ErrorKind.NOT_FOUND, f"Allocations not found: {json.dumps(unresolved)}")
    return Ok(frozenset(references))


def bind_allocations(
    request: BindRequest, records: tuple[Allocation, ...]
) -> Result[AllocationChange[Accepted]]:
    resolved = resolve_allocations(tuple(ref for ref, _ in request.operations), records)
    if isinstance(resolved, Error):
        return resolved

    bound = Bound(request.assignment)
    if any(operation is BindOperation.ADD for _, operation in request.operations) and any(
        item.binding == bound for item in records
    ):
        return Error(
            ErrorKind.DUPLICATE_ASSIGNMENT,
            f"Assignment already has bound allocations: {request.assignment.identifier!r}",
        )

    bindings = {BindOperation.ADD: bound, BindOperation.REMOVE: Unbound()}
    updates = {reference: bindings[operation] for reference, operation in request.operations}
    updated = tuple(apply_binding(updates, request.tenant, item) for item in records)
    return Ok(AllocationChange(updated, Accepted()))


def apply_binding(
    updates: Mapping[AllocationReference, Binding], tenant: Tenant, allocation: Allocation
) -> Allocation:
    binding = updates.get(allocation_reference(allocation))
    if binding is None:
        return allocation
    assigned_tenant = tenant if isinstance(tenant, TenantId) else allocation.tenant
    return replace(allocation, binding=binding, tenant=assigned_tenant)


def remove_allocations(
    matches: Callable[[Allocation], bool], records: tuple[Allocation, ...]
) -> Ok[AllocationChange[Deleted]]:
    remaining = tuple(item for item in records if not matches(item))
    return Ok(AllocationChange(remaining, Deleted(len(records) - len(remaining))))


def delete_allocation_ids(
    command: DeleteAllocationIds, records: tuple[Allocation, ...]
) -> Result[AllocationChange[Deleted]]:
    resolved = resolve_allocations(command.references, records)
    if isinstance(resolved, Error):
        return resolved
    return remove_allocations(lambda item: allocation_reference(item) in resolved.value, records)


def get_unit(reference: UnitReference, records: tuple[Unit, ...]) -> Result[Unit]:
    unit = next((item for item in records if str(item.uuid) == reference.identifier), None)
    if unit is None:
        return Error(ErrorKind.NOT_FOUND, f"Unit not found: {reference.identifier!r}")
    return Ok(unit)


def create_unit(
    request: UnitRequest, identifier: UUID, created_at: datetime, records: tuple[Unit, ...]
) -> Result[UnitChange]:
    parent: TopLevel | UUID = TopLevel()
    if isinstance(request.parent, UnitReference):
        existing = get_unit(request.parent, records)
        if isinstance(existing, Error):
            return existing
        parent = existing.value.uuid
    unit = Unit(identifier, request.attributes, UnitStatus.ACTIVE, parent, (), created_at)
    return Ok(UnitChange((*records, unit), unit))


def transition_unit(
    command: ActivateUnit | DeactivateUnit, records: tuple[Unit, ...]
) -> Result[UnitChange]:
    found = get_unit(command.reference, records)
    if isinstance(found, Error):
        return found
    unit = found.value
    if unit.status is not command.source:
        return Error(
            ErrorKind.INVALID_TRANSITION,
            f"Cannot change unit {unit.uuid} from {unit.status.value} to {command.target.value}",
        )
    updated = replace(unit, status=command.target)
    return Ok(UnitChange(tuple(updated if item is unit else item for item in records), updated))


def list_capabilities(records: tuple[Unit, ...]) -> Ok[CapabilityLedger]:
    capabilities = frozenset(
        capability
        for unit in records
        if unit.status is UnitStatus.ACTIVE
        for capability in unit.attributes.capabilities
    )
    return Ok(CapabilityLedger(capabilities))


def unit_scalars(unit: Unit) -> ScalarFields:
    attributes = unit.attributes
    return {
        "uuid": str(unit.uuid),
        "category": attributes.category,
        "manufacturer": attributes.manufacturer,
        "host": attributes.host,
        "status": unit.status.value,
        "parent_uuid": str(unit.parent) if isinstance(unit.parent, UUID) else None,
        "capacity": attributes.capacity,
        "reserved_capacity": unit.reserved_capacity,
        "created_at": timestamp(unit.created_at),
    }


def matches_unit(filters: tuple[FieldFilter, ...], unit: Unit) -> bool:
    return matches_fields(filters, unit_scalars, unit)


def unit_order(unit: Unit) -> tuple[str, str, datetime, str]:
    return unit.attributes.host, unit.attributes.category, unit.created_at, str(unit.uuid)


def list_units(filters: tuple[FieldFilter, ...], records: tuple[Unit, ...]) -> Ok[UnitList]:
    matching = filter(partial(matches_unit, filters), records)
    return Ok(UnitList(tuple(sorted(matching, key=unit_order))))


def include_module_links(unit: Unit, modules: tuple[Module, ...]) -> Unit:
    # Module records own new links. Unit records can also contain legacy links.
    linked = frozenset(module.uuid for module in modules if module.unit_uuid == unit.uuid)
    new_links = linked.difference(unit.module_uuids)
    if not new_links:
        return unit
    return replace(unit, module_uuids=tuple(sorted((*unit.module_uuids, *new_links))))


def include_list_module_links(units: UnitList, modules: tuple[Module, ...]) -> UnitList:
    return UnitList(tuple(include_module_links(unit, modules) for unit in units.records))


def create_module(
    request: ModuleRequest, identifier: UUID, created_at: datetime,
    units: tuple[Unit, ...], modules: tuple[Module, ...],
) -> Result[ResourceChange[Module, Module]]:
    parent = get_unit(request.unit, units)
    if isinstance(parent, Error):
        return parent
    module = Module(identifier, parent.value.uuid, request.component_type, request.firmware, created_at)
    return Ok(ResourceChange((*modules, module), module))


def get_module(reference: ModuleReference, modules: tuple[Module, ...]) -> Result[Module]:
    module = next((item for item in modules if str(item.uuid) == reference.identifier), None)
    if module is None:
        return Error(ErrorKind.NOT_FOUND, f"Module not found: {reference.identifier!r}")
    return Ok(module)


def flash_module(command: FlashModule, modules: tuple[Module, ...]) -> Result[ResourceChange[Module, Module]]:
    found = get_module(command.reference, modules)
    if isinstance(found, Error):
        return found
    if not any(module.firmware == command.image for module in modules):
        return Error(ErrorKind.FLASH_FAILED, f"Unknown firmware image: {command.image}")
    updated = replace(found.value, firmware=command.image)
    return Ok(ResourceChange(tuple(updated if module is found.value else module for module in modules), updated))


def matches_fields(
    filters: tuple[FieldFilter, ...], fields_of: Callable[[T], ScalarFields], record: T
) -> bool:
    fields = fields_of(record)
    return all(filter_.matches(fields) for filter_ in filters)


def module_order(module: Module) -> tuple[UUID, datetime, UUID]:
    return module.unit_uuid, module.created_at, module.uuid


def list_modules(filters: tuple[FieldFilter, ...], modules: tuple[Module, ...]) -> Ok[ModuleList]:
    matching = filter(partial(matches_fields, filters, module_json), modules)
    return Ok(ModuleList(tuple(sorted(matching, key=module_order))))


def create_tag(
    request: TagRequest, identifier: UUID, created_at: datetime,
    modules: tuple[Module, ...], tags: tuple[Tag, ...],
) -> Result[ResourceChange[Tag, Tag]]:
    parent = get_module(request.module, modules)
    if isinstance(parent, Error):
        return parent
    module_uuid = parent.value.uuid
    if any(tag.module_uuid == module_uuid and tag.key == request.key for tag in tags):
        return Error(ErrorKind.CONFLICT, f"Tag key {request.key!r} already exists on module {module_uuid}")
    tag = Tag(identifier, module_uuid, request.key, request.value, created_at)
    return Ok(ResourceChange((*tags, tag), tag))


def get_tag(identifier: str, tags: tuple[Tag, ...]) -> Result[Tag]:
    tag = next((item for item in tags if str(item.uuid) == identifier), None)
    if tag is None:
        return Error(ErrorKind.NOT_FOUND, f"Tag not found: {identifier!r}")
    return Ok(tag)


def delete_tag(identifier: str, tags: tuple[Tag, ...]) -> Result[ResourceChange[Tag, Deleted]]:
    found = get_tag(identifier, tags)
    if isinstance(found, Error):
        return found
    return Ok(ResourceChange(tuple(tag for tag in tags if tag is not found.value), Deleted(1)))


def tag_order(tag: Tag) -> tuple[UUID, str, UUID]:
    return tag.module_uuid, tag.key, tag.uuid


def list_tags(filters: tuple[FieldFilter, ...], tags: tuple[Tag, ...]) -> Ok[TagList]:
    matching = filter(partial(matches_fields, filters, tag_json), tags)
    return Ok(TagList(tuple(sorted(matching, key=tag_order))))


def requirement_json(requirement: Requirement) -> dict:
    fields = {"resource_type": requirement.resource_type, "resource_count": requirement.resource_count}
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
    assignment = allocation.binding.assignment
    return {
        "uuid": str(allocation.uuid),
        "blueprint_name": allocation.blueprint_name,
        "requirement_set_index": allocation.requirement_set_index,
        "binding_status": allocation.binding.status,
        "assignment_id": assignment.identifier if isinstance(assignment, Assigned) else None,
        "created_at": timestamp(allocation.created_at),
    }


def stored_allocation_json(allocation: Allocation) -> dict:
    fields = allocation_json(allocation)
    if isinstance(allocation.tenant, TenantId):
        return {**fields, "tenant_id": allocation.tenant.value}
    return fields


def visible_allocation_json(revision: Revision, allocation: Allocation) -> dict:
    if revision.supports(Revision.V1_1):
        tenant_id = allocation.tenant.value if isinstance(allocation.tenant, TenantId) else None
        return {**allocation_json(allocation), "tenant_id": tenant_id}
    return allocation_json(allocation)


def unit_json(unit: Unit) -> dict:
    return {
        **unit_scalars(unit),
        "module_uuids": list(map(str, unit.module_uuids)),
        "capabilities": sorted(unit.attributes.capabilities),
    }


def module_json(module: Module) -> dict[str, str | None]:
    return {
        "uuid": str(module.uuid),
        "unit_uuid": str(module.unit_uuid),
        "component_type": module.component_type,
        "firmware_image": str(module.firmware) if isinstance(module.firmware, UUID) else None,
        "created_at": timestamp(module.created_at),
    }


def tag_json(tag: Tag) -> dict[str, str]:
    return {
        "uuid": str(tag.uuid),
        "module_uuid": str(tag.module_uuid),
        "key": tag.key,
        "value": tag.value,
        "created_at": timestamp(tag.created_at),
    }


def response_fields(revision: Revision, response: Payload | Error) -> dict:
    match response:
        case Error(kind, detail):
            return {"error": kind.value, "detail": detail}
        case Blueprint():
            return blueprint_json(response)
        case Deleted(count):
            return {"deleted": count}
        case Accepted():
            return {"status": "accepted"}
        case Allocation():
            return visible_allocation_json(revision, response)
        case AllocationList(records):
            return {"allocations": [visible_allocation_json(revision, item) for item in records]}
        case CreatedAllocations(records):
            return {"allocations": list(map(allocation_json, records))}
        case Unit():
            return unit_json(response)
        case UnitList(records):
            return {"units": list(map(unit_json, records))}
        case CapabilityLedger(capabilities):
            return {"capabilities": sorted(capabilities)}
        case Module():
            return module_json(response)
        case ModuleList(records):
            return {"modules": list(map(module_json, records))}
        case Tag():
            return tag_json(response)
        case TagList(records):
            return {"tags": list(map(tag_json, records))}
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
        case SchemaVersion(value):
            return {"version": str(value)}
        case SchemaUpToDate(version):
            return {"status": "up_to_date", "version": str(version.value)}
        case SchemaUpgraded(version):
            return {"status": "upgraded", "version": str(version.value)}
        case tuple():
            return {"blueprints": list(map(blueprint_json, response))}


def response_json(revision: Revision, response: Payload | Error) -> dict:
    return {"revision": str(revision), **response_fields(revision, response)}


def blueprint_reference(identifier: str) -> BlueprintId | BlueprintName:
    if UUID_FORMAT.fullmatch(identifier):
        return BlueprintId(UUID(identifier))
    return BlueprintName(identifier)


def parse_blueprint_command(arguments: list[str]) -> Result[BlueprintCommand]:
    match arguments:
        case ["blueprint", "create"]:
            return Ok(Create())
        case ["blueprint", "list"]:
            return Ok(ListBlueprints())
        case ["blueprint", "get", identifier] | ["blueprint", "get", "--", identifier]:
            return Ok(Get(blueprint_reference(identifier)))
        case ["blueprint", "delete", "--names", names]:
            return Ok(DeleteNames(tuple(names.split(","))))
        case ["blueprint", "delete", option] if option.startswith("--names="):
            return Ok(DeleteNames(tuple(option.removeprefix("--names=").split(","))))
        case ["blueprint", "delete", identifier] if identifier != "--names":
            return Ok(DeleteOne(identifier))
        case ["blueprint", "delete", "--", identifier]:
            return Ok(DeleteOne(identifier))
        case _:
            return invalid("Expected blueprint create, list, get <identifier>, delete <uuid>, or delete --names <names>")


def parse_allocation_filters(arguments: list[str]) -> Result[ListAllocations]:
    filters: tuple[AllocationFilter, ...] = ()
    while arguments:
        match arguments:
            case ["--assignment", value, *remaining]:
                allocation_filter = MatchAssignment(Assigned(value))
            case ["--status", value, *remaining]:
                allocation_filter = MatchStatus(value)
            case [option, *remaining] if option.startswith("--assignment="):
                allocation_filter = MatchAssignment(Assigned(option.removeprefix("--assignment=")))
            case [option, *remaining] if option.startswith("--status="):
                allocation_filter = MatchStatus(option.removeprefix("--status="))
            case _:
                return invalid("Expected allocation list [--assignment <id>] [--status <status>]")
        filters = (*filters, allocation_filter)
        arguments = remaining
    return Ok(ListAllocations(filters))


def parse_allocation_command(arguments: list[str]) -> Result[AllocationCommand]:
    match arguments:
        case ["allocation", "create"]:
            return Ok(CreateAllocations())
        case ["allocation", "list", *filters]:
            return parse_allocation_filters(filters)
        case ["allocation", "get", identifier] | ["allocation", "get", "--", identifier]:
            return Ok(GetAllocation(identifier))
        case ["allocation", "bind"]:
            return Ok(BindAllocations())
        case ["allocation", "delete", *options]:
            return parse_allocation_delete(options)
        case _:
            return invalid("Expected allocation create, list, get <uuid>, bind, or delete")


def parse_allocation_delete(arguments: list[str]) -> Result[DeleteAllocationAssignment | DeleteAllocationIds]:
    match arguments:
        case [option] if option.startswith(("--assignment=", "--ids=")):
            flag, _, value = option.partition("=")
        case ["--assignment" | "--ids" as flag, value] if not value.startswith("--"):
            pass
        case _:
            return invalid("Expected exactly one of --assignment <uuid> or --ids <uuid1,uuid2,...>")
    if flag == "--assignment":
        return Ok(DeleteAllocationAssignment(Assigned(value)))
    return Ok(DeleteAllocationIds(tuple(map(AllocationReference, value.split(",")))))


def parse_filter_expression(expression: str) -> Result[FieldFilter]:
    field, separator, value = expression.partition("=")
    if not separator:
        return invalid("--filter requires a key=value expression")
    return Ok(FieldFilter(field, value))


def parse_named_filter(field: str, value: str) -> Ok[FieldFilter]:
    return Ok(FieldFilter(field, value))


def parse_field_filters(
    arguments: list[str], resource: str, options: Mapping[str, Callable[[str], Result[FieldFilter]]]
) -> Result[tuple[FieldFilter, ...]]:
    filters: tuple[FieldFilter, ...] = ()
    while arguments:
        option, separator, value = arguments[0].partition("=")
        if option not in options:
            return invalid(f"Unknown {resource} list option: {option!r}")
        if separator:
            arguments = arguments[1:]
        elif len(arguments) > 1:
            value = arguments[1]
            arguments = arguments[2:]
        else:
            return invalid(f"{option} requires a value")
        parsed = options[option](value)
        if isinstance(parsed, Error):
            return parsed
        filters = (*filters, parsed.value)
    return Ok(filters)


def parse_unit_filters(arguments: list[str]) -> Result[ListUnits]:
    filters = parse_field_filters(
        arguments,
        "unit",
        {
            "--category": partial(parse_named_filter, "category"),
            "--manufacturer": partial(parse_named_filter, "manufacturer"),
            "--host": partial(parse_named_filter, "host"),
            "--filter": parse_filter_expression,
        },
    )
    return filters if isinstance(filters, Error) else Ok(ListUnits(filters.value))


def parse_unit_command(arguments: list[str]) -> Result[UnitCommand]:
    match arguments:
        case ["unit", "create"]:
            return Ok(CreateUnit())
        case ["unit", "list", *filters]:
            return parse_unit_filters(filters)
        case ["unit", "get", identifier] | ["unit", "get", "--", identifier]:
            return Ok(GetUnit(UnitReference(identifier)))
        case ["unit", "activate", identifier] | ["unit", "activate", "--", identifier]:
            return Ok(ActivateUnit(UnitReference(identifier)))
        case ["unit", "deactivate", identifier] | ["unit", "deactivate", "--", identifier]:
            return Ok(DeactivateUnit(UnitReference(identifier)))
        case _:
            return invalid("Expected unit create, list, get <uuid>, activate <uuid>, or deactivate <uuid>")


def parse_module_command(arguments: list[str]) -> Result[ModuleCommand]:
    match arguments:
        case ["module", "create"]:
            return Ok(CreateModule())
        case ["module", "list", *options]:
            filters = parse_field_filters(
                options, "module", {"--unit": partial(parse_named_filter, "unit_uuid"), "--filter": parse_filter_expression}
            )
            return filters if isinstance(filters, Error) else Ok(ListModules(filters.value))
        case ["module", "get", identifier] | ["module", "get", "--", identifier]:
            return Ok(GetModule(ModuleReference(identifier)))
        case ["module", "flash", identifier, "--image", image]:
            return parse_flash(identifier, image)
        case ["module", "flash", identifier, option] if option.startswith("--image="):
            return parse_flash(identifier, option.removeprefix("--image="))
        case _:
            return invalid("Expected module create, list, get <uuid>, or flash <uuid> --image <image_id>")


def parse_flash(identifier: str, image: str) -> Result[FlashModule]:
    parsed = parse_image(image)
    return parsed if isinstance(parsed, Error) else Ok(FlashModule(ModuleReference(identifier), parsed.value))


def parse_tag_command(arguments: list[str]) -> Result[TagCommand]:
    match arguments:
        case ["tag", "create"]:
            return Ok(CreateTag())
        case ["tag", "list", *options]:
            filters = parse_field_filters(
                options,
                "tag",
                {"--module": partial(parse_named_filter, "module_uuid"), "--key": partial(parse_named_filter, "key")},
            )
            return filters if isinstance(filters, Error) else Ok(ListTags(filters.value))
        case ["tag", "get", identifier] | ["tag", "get", "--", identifier]:
            return Ok(GetTag(identifier))
        case ["tag", "delete", identifier] | ["tag", "delete", "--", identifier]:
            return Ok(DeleteTag(identifier))
        case ["tag", "update", *_]:
            return Error(ErrorKind.UNKNOWN_COMMAND, "Unknown command: tag update")
        case _:
            return invalid("Expected tag create, list, get <uuid>, or delete <uuid>")


def parse_command(arguments: list[str]) -> Result[Command]:
    match arguments:
        case ["allocation", *_]:
            return parse_allocation_command(arguments)
        case ["unit", *_]:
            return parse_unit_command(arguments)
        case ["module", *_]:
            return parse_module_command(arguments)
        case ["tag", *_]:
            return parse_tag_command(arguments)
        case ["ledger", "capabilities"]:
            return Ok(ListCapabilities())
        case ["ledger", *_]:
            return invalid("Expected ledger capabilities")
        case ["schema", action] if action in tuple(command.value for command in SchemaCommand):
            return Ok(SchemaCommand(action))
        case ["schema", *_]:
            return invalid("Expected schema init, version, or upgrade")
        case _:
            return parse_blueprint_command(arguments)


REVISION_FORMAT = re.compile(r"([0-9]+)\.([0-9]+)")


def parse_revision(value: str) -> Result[Revision]:
    if value == "latest":
        return Ok(MAX_REVISION)
    components = REVISION_FORMAT.fullmatch(value)
    if components is None:
        return Error(ErrorKind.PARSE_ERROR, f"Invalid revision: {value!r}. Expected <major>.<minor> or latest")
    canonical = ".".join(component.lstrip("0") or "0" for component in components.groups())
    revision = next((candidate for candidate in Revision if str(candidate) == canonical), None)
    if revision is None:
        return Error(ErrorKind.UNSUPPORTED_REVISION, f"Unsupported revision: {canonical}")
    return Ok(revision)


def split_global_arguments(arguments: tuple[str, ...]) -> GlobalArguments:
    options: tuple[tuple[GlobalOption, str | MissingOptionValue], ...] = ()
    command_args: tuple[str, ...] = ()
    while arguments:
        argument, *remaining = arguments
        if argument == "--":
            return GlobalArguments(options, command_args + arguments)
        name, equals, inline_value = argument.partition("=")
        option = next((key for key in GlobalOption if key.value == name), None)
        if option is None:
            command_args += (argument,)
        elif equals:
            options += ((option, inline_value),)
        elif remaining and not remaining[0].startswith("--"):
            value, *remaining = remaining
            options += ((option, value),)
        else:
            options += ((option, MissingOptionValue()),)
        arguments = tuple(remaining)
    return GlobalArguments(options, command_args)


def negotiate_revision(arguments: GlobalArguments) -> Result[Revision]:
    revision = MIN_REVISION
    for option, value in arguments.options:
        if option is not GlobalOption.REVISION:
            continue
        if isinstance(value, MissingOptionValue):
            return Error(ErrorKind.PARSE_ERROR, "--revision requires a value")
        parsed = parse_revision(value)
        if isinstance(parsed, Error):
            return parsed
        revision = parsed.value
    return Ok(revision)


def split_data_directory(arguments: tuple[str, ...]) -> tuple[Path | None, tuple[str, ...]]:
    match arguments:
        case ["--data-dir", directory, *command_args]:
            pass
        case [option, *command_args] if option.startswith("--data-dir="):
            directory = option.removeprefix("--data-dir=")
        case [*command_args, "--data-dir", directory]:
            pass
        case [*command_args, option] if option.startswith("--data-dir="):
            directory = option.removeprefix("--data-dir=")
        case _:
            return None, arguments
    return Path(directory), tuple(command_args)


def parse_caller(arguments: GlobalArguments) -> Result[Caller]:
    roles = arguments.values(GlobalOption.ROLE)
    if isinstance(roles, Error):
        return roles
    scopes = arguments.values(GlobalOption.SCOPE)
    if isinstance(scopes, Error):
        return scopes
    scope = Scope.PROJECT
    for value in scopes.value:
        try:
            scope = Scope(value)
        except ValueError:
            return invalid(f"Unrecognized scope: {value!r}")
    return Ok(Caller(scope, roles.value[-1] if roles.value else None))


def parse_arguments(
    directory: Path | None, command_args: tuple[str, ...]
) -> Result[Invocation | DiscoverVersion | CheckReadiness]:
    match command_args:
        case ("version",):
            return Ok(DiscoverVersion())
        case ("check", "readiness"):
            return Ok(CheckReadiness())
        case ("check", *_):
            return invalid("Expected check readiness")
        case ("tag", "update", *_):
            return Error(ErrorKind.UNKNOWN_COMMAND, "Unknown command: tag update")
    if directory is None:
        return invalid("--data-dir <path> is required")
    command = parse_command(list(command_args))
    if isinstance(command, Error):
        return command
    return Ok(Invocation(directory, command.value))


def read_yaml(path: Path) -> Result[object]:
    try:
        return decode_yaml(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as error:
        return configuration_error(f"Cannot read {path}: {error}")


def load_configuration(arguments: GlobalArguments) -> Result[Configuration]:
    paths = arguments.values(GlobalOption.CONFIG)
    if isinstance(paths, Error):
        return configuration_error(paths.detail)
    if not paths.value:
        return Ok(Configuration())
    if not paths.value[-1]:
        return configuration_error("--config requires a non-empty path")
    path = Path(paths.value[-1])
    decoded = read_yaml(path)
    if isinstance(decoded, Error):
        return decoded
    return parse_configuration(decoded.value, path.parent)


def registered_plugins(directory: Path | None, names: tuple[str, ...]) -> frozenset[str]:
    if directory is None:
        return frozenset()
    root = directory / "plugins"
    return frozenset(
        name for name in names
        if Path(name).name == name and name != ".." and (root / name).is_dir()
    )


def resolve_rules_file(arguments: GlobalArguments, configuration: Configuration) -> Result[Path | None]:
    paths = arguments.values(GlobalOption.RULES_FILE)
    if isinstance(paths, Error):
        return paths
    if not paths.value:
        return Ok(configuration.rules_file)
    if not paths.value[-1]:
        return invalid("--rules-file requires a non-empty path")
    return Ok(Path(paths.value[-1]))


def check_rules_format(path: Path | None) -> RulesFormat:
    if path is None:
        return RulesFormat.UNCONFIGURED
    try:
        if not path.is_file():
            return RulesFormat.MISSING
        known_format = rules_format_from_extension(path)
        if known_format is not None:
            return known_format
        return rules_format_from_content(path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return RulesFormat.UNREADABLE


def check_blueprint_access(caller: Caller, operation: ProtectedOperation, path: Path | None) -> Result[None]:
    if caller.scope is Scope.SYSTEM or path is None:
        return authorize(caller, operation, ())
    decoded = read_yaml(path)
    if isinstance(decoded, Error):
        return decoded
    rules = parse_rules(decoded.value)
    if isinstance(rules, Error):
        return rules
    return authorize(caller, operation, rules.value)


def read_input(parse_input: Callable[[object], Result[T]]) -> Result[T]:
    decoded = decode_json(sys.stdin.read())
    if isinstance(decoded, Error):
        return decoded
    return parse_input(decoded.value)


def prepare_blueprint_get(revision: Revision, reference: BlueprintId | BlueprintName) -> Result[Operation]:
    if isinstance(reference, BlueprintName):
        allowed = require_revision(revision, Revision.V1_2, "blueprint get-by-name")
        if isinstance(allowed, Error):
            return allowed
    return Ok(partial(find_blueprint, str(reference.value), reference.matches))


def prepare_operation(revision: Revision, command: BlueprintCommand) -> Result[Operation]:
    match command:
        case Create():
            blueprint_input = read_input(parse_blueprint_input)
            if isinstance(blueprint_input, Error):
                return blueprint_input
            now = datetime.now(timezone.utc).replace(microsecond=0)
            return Ok(partial(create_blueprint, Blueprint(blueprint_input.value, uuid4(), now)))
        case ListBlueprints():
            return Ok(list_blueprints)
        case Get(reference):
            return prepare_blueprint_get(revision, reference)
        case DeleteOne(identifier):
            return Ok(partial(delete_one, identifier))
        case DeleteNames(names):
            return Ok(partial(delete_names, names))


def read_records(
    path: Path, collection: str, parse_record: Callable[[object], Result[T]]
) -> Result[tuple[T, ...]]:
    try:
        return parse_records(path.read_text(encoding="utf-8"), collection, parse_record)
    except FileNotFoundError:
        return Ok(())


def write_records(path: Path, records: tuple[T, ...], to_json: Callable[[T], dict]) -> None:
    write_json(path, list(map(to_json, records)))


def write_json(path: Path, value: object) -> None:
    contents = json.dumps(value)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as temporary:
        staged = Path(temporary.name)
        try:
            temporary.write(contents + "\n")
            temporary.flush()
            os.fsync(temporary.fileno())
            temporary.close()
            os.replace(staged, path)
        finally:
            staged.unlink(missing_ok=True)


@contextmanager
def locked_directory(directory: Path) -> Iterator[None]:
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".forge.lock").open("a", encoding="utf-8") as lock:
        flock(lock.fileno(), LOCK_EX)
        yield


def read_schema(path: Path) -> Result[SchemaAbsent | SchemaVersion]:
    try:
        return parse_schema_version(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return Ok(SchemaAbsent())


def write_schema(path: Path, version: SchemaVersion) -> None:
    write_json(path, {"version": str(version.value)})


def run_schema(
    directory: Path, command: SchemaCommand
) -> Result[SchemaCreated | SchemaVersion | SchemaUpToDate | SchemaUpgraded]:
    path = directory / "schema.json"
    if command is SchemaCommand.VERSION:
        stored = read_schema(path)
        return stored if isinstance(stored, Error) else schema_version(stored.value)
    with locked_directory(directory):
        if command is SchemaCommand.INIT:
            if path.exists():
                return Error(ErrorKind.CONFLICT, "Schema is already initialized")
            write_schema(path, SCHEMA_HEAD)
            return Ok(SchemaCreated())
        stored = read_schema(path)
        if isinstance(stored, Error):
            return stored
        upgraded = upgrade_schema(stored.value)
        if isinstance(upgraded, Ok) and isinstance(upgraded.value, SchemaUpgraded):
            write_schema(path, upgraded.value.version)
        return upgraded


def run_blueprint(directory: Path, command: BlueprintCommand, revision: Revision) -> Result[BlueprintPayload]:
    operation = prepare_operation(revision, command)
    if isinstance(operation, Error):
        return operation
    with locked_directory(directory):
        path = directory / "blueprints.json"
        catalog = read_records(path, "blueprints", parse_stored_blueprint)
        if isinstance(catalog, Error):
            return catalog
        result = operation.value(catalog.value)
        if isinstance(result, Error):
            return result
        if isinstance(result.value, Change):
            write_records(path, result.value.catalog, blueprint_json)
            return Ok(result.value.payload)
        return Ok(result.value)


def run_allocation_create(directory: Path) -> Result[CreatedAllocations]:
    request = read_input(parse_allocation_request)
    if isinstance(request, Error):
        return request
    with locked_directory(directory):
        catalog = read_records(directory / "blueprints.json", "blueprints", parse_stored_blueprint)
        if isinstance(catalog, Error):
            return catalog
        indices = allocation_indices(request.value, catalog.value)
        if isinstance(indices, Error):
            return indices
        path = directory / "allocations.json"
        records = read_records(path, "allocations", parse_stored_allocation)
        if isinstance(records, Error):
            return records
        now = datetime.now(timezone.utc).replace(microsecond=0)
        created = tuple(create_allocation(request.value, index, uuid4(), now) for index in indices.value)
        write_records(path, records.value + created, stored_allocation_json)
        return Ok(CreatedAllocations(created))


def with_records(
    path: Path, parse_record: Callable[[object], Result[R]], operation: Callable[[tuple[R, ...]], Result[T]]
) -> Result[T]:
    with locked_directory(path.parent):
        records = read_records(path, path.stem, parse_record)
        if isinstance(records, Error):
            return records
        return operation(records.value)


def with_allocation_records(
    directory: Path, operation: Callable[[tuple[Allocation, ...]], Result[T]]
) -> Result[T]:
    return with_records(directory / "allocations.json", parse_stored_allocation, operation)


def run_resource_change(
    path: Path, parse_record: Callable[[object], Result[R]], to_json: Callable[[R], dict],
    operation: Callable[[tuple[R, ...]], Result[ResourceChange[R, T]]],
) -> Result[T]:
    def apply_change(records: tuple[R, ...]) -> Result[T]:
        result = operation(records)
        if isinstance(result, Error):
            return result
        change = result.value
        if change.records != records:
            write_records(path, change.records, to_json)
        return Ok(change.payload)

    return with_records(path, parse_record, apply_change)


def run_child_create(
    path: Path, parse_record: Callable[[object], Result[R]], to_json: Callable[[R], dict],
    parent_path: Path, parse_parent: Callable[[object], Result[P]],
    parse_input: Callable[[object], Result[I]],
    create: Callable[[I, UUID, datetime, tuple[P, ...], tuple[R, ...]], Result[ResourceChange[R, R]]],
) -> Result[R]:
    request = read_input(parse_input)
    if isinstance(request, Error):
        return request
    identifier = uuid4()
    now = datetime.now(timezone.utc).replace(microsecond=0)

    def create_with_parents(records: tuple[R, ...]) -> Result[ResourceChange[R, R]]:
        parents = read_records(parent_path, parent_path.stem, parse_parent)
        if isinstance(parents, Error):
            return parents
        return create(request.value, identifier, now, parents.value, records)

    return run_resource_change(path, parse_record, to_json, create_with_parents)


def run_allocation_change(
    directory: Path, operation: Callable[[tuple[Allocation, ...]], Result[AllocationChange[T]]]
) -> Result[T]:
    def apply_change(records: tuple[Allocation, ...]) -> Result[T]:
        result = operation(records)
        if isinstance(result, Error):
            return result
        change = result.value
        if change.records != records:
            write_records(directory / "allocations.json", change.records, stored_allocation_json)
        return Ok(change.payload)

    return with_allocation_records(directory, apply_change)


def run_unit_change(path: Path, operation: Callable[[tuple[Unit, ...]], Result[UnitChange]]) -> Result[Unit]:
    def apply_change(records: tuple[Unit, ...]) -> Result[Unit]:
        result = operation(records)
        if isinstance(result, Error):
            return result
        modules = read_records(path.with_name("modules.json"), "modules", parse_stored_module)
        if isinstance(modules, Error):
            return modules
        change = result.value
        write_records(path, change.records, unit_json)
        return Ok(include_module_links(change.unit, modules.value))

    return with_records(path, parse_stored_unit, apply_change)


def run_unit_create(path: Path) -> Result[Unit]:
    request = read_input(parse_unit_request)
    if isinstance(request, Error):
        return request
    identifier = uuid4()
    now = datetime.now(timezone.utc).replace(microsecond=0)
    return run_unit_change(path, partial(create_unit, request.value, identifier, now))


def run_unit_query(
    path: Path, query: Callable[[tuple[Unit, ...]], Result[T]], include_links: Callable[[T, tuple[Module, ...]], T]
) -> Result[T]:
    def query_with_links(records: tuple[Unit, ...]) -> Result[T]:
        result = query(records)
        if isinstance(result, Error):
            return result
        modules = read_records(path.with_name("modules.json"), "modules", parse_stored_module)
        if isinstance(modules, Error):
            return modules
        return Ok(include_links(result.value, modules.value))

    return with_records(path, parse_stored_unit, query_with_links)


def run_unit(directory: Path, command: UnitCommand | ListCapabilities) -> Result[Unit | UnitList | CapabilityLedger]:
    path = directory / "units.json"
    match command:
        case CreateUnit():
            return run_unit_create(path)
        case ListUnits(filters):
            return run_unit_query(path, partial(list_units, filters), include_list_module_links)
        case GetUnit(reference):
            return run_unit_query(path, partial(get_unit, reference), include_module_links)
        case ActivateUnit() | DeactivateUnit():
            return run_unit_change(path, partial(transition_unit, command))
        case ListCapabilities():
            return with_records(path, parse_stored_unit, list_capabilities)


def run_module(directory: Path, command: ModuleCommand) -> Result[Module | ModuleList]:
    path = directory / "modules.json"
    match command:
        case CreateModule():
            return run_child_create(
                path, parse_stored_module, module_json, directory / "units.json", parse_stored_unit,
                parse_module_request, create_module,
            )
        case ListModules(filters):
            return with_records(path, parse_stored_module, partial(list_modules, filters))
        case GetModule(reference):
            return with_records(path, parse_stored_module, partial(get_module, reference))
        case FlashModule():
            return run_resource_change(path, parse_stored_module, module_json, partial(flash_module, command))


def run_tag(directory: Path, command: TagCommand) -> Result[Tag | TagList | Deleted]:
    path = directory / "tags.json"
    match command:
        case CreateTag():
            return run_child_create(
                path, parse_stored_tag, tag_json, directory / "modules.json", parse_stored_module,
                parse_tag_request, create_tag,
            )
        case ListTags(filters):
            return with_records(path, parse_stored_tag, partial(list_tags, filters))
        case GetTag(identifier):
            return with_records(path, parse_stored_tag, partial(get_tag, identifier))
        case DeleteTag(identifier):
            return run_resource_change(path, parse_stored_tag, tag_json, partial(delete_tag, identifier))


def run(
    invocation: Invocation | CheckReadiness, revision: Revision, caller: Caller, rules_file: Path | None
) -> Result[Payload]:
    if isinstance(invocation, CheckReadiness):
        return Ok(readiness(check_rules_format(rules_file)))
    directory, command = invocation.data_dir, invocation.command
    match command:
        case CreateAllocations():
            return run_allocation_create(directory)
        case ListAllocations(filters):
            return with_allocation_records(directory, partial(list_allocations, filters))
        case GetAllocation(identifier):
            return with_allocation_records(directory, partial(get_allocation, identifier))
        case BindAllocations():
            request = read_input(partial(parse_bind_request, revision))
            if isinstance(request, Error):
                return request
            return run_allocation_change(directory, partial(bind_allocations, request.value))
        case DeleteAllocationAssignment(assignment):
            return run_allocation_change(directory, partial(remove_allocations, MatchAssignment(assignment).matches))
        case DeleteAllocationIds():
            return run_allocation_change(directory, partial(delete_allocation_ids, command))
        case CreateUnit() | ListUnits() | GetUnit() | ActivateUnit() | DeactivateUnit() | ListCapabilities():
            return run_unit(directory, command)
        case CreateModule() | ListModules() | GetModule() | FlashModule():
            return run_module(directory, command)
        case CreateTag() | ListTags() | GetTag() | DeleteTag():
            return run_tag(directory, command)
        case SchemaCommand():
            return run_schema(directory, command)
        case Create() | DeleteOne() | DeleteNames():
            allowed = check_blueprint_access(caller, command.protected_operation, rules_file)
            if isinstance(allowed, Error):
                return allowed
            return run_blueprint(directory, command, revision)
        case _:
            return run_blueprint(directory, command, revision)


def startup_configuration(arguments: GlobalArguments, directory: Path | None) -> Result[Configuration]:
    configuration = load_configuration(arguments)
    if isinstance(configuration, Error) or not configuration.value.enabled_plugins:
        return configuration
    enabled = configuration.value.enabled_plugins
    try:
        registered = registered_plugins(directory, enabled)
    except (OSError, ValueError) as error:
        return configuration_error(f"Cannot check plugin directories: {error}")
    validated = validate_plugins(enabled, registered)
    return validated if isinstance(validated, Error) else configuration


def run_command(
    arguments: GlobalArguments,
    directory: Path | None,
    command_args: tuple[str, ...],
    revision: Revision,
    configuration: Configuration,
) -> Result[Payload | DiscoverVersion]:
    caller = parse_caller(arguments)
    if isinstance(caller, Error):
        return caller
    rules_file = resolve_rules_file(arguments, configuration)
    if isinstance(rules_file, Error):
        return rules_file
    invocation = parse_arguments(directory, command_args)
    if isinstance(invocation, Error) or isinstance(invocation.value, DiscoverVersion):
        return invocation
    return run(invocation.value, revision, caller.value, rules_file.value)


def main(arguments: list[str]) -> int:
    if hasattr(sys, "set_int_max_str_digits"):
        sys.set_int_max_str_digits(0)
    global_arguments = split_global_arguments(tuple(arguments))
    directory, command_args = split_data_directory(global_arguments.command_args)
    configuration = startup_configuration(global_arguments, directory)
    if isinstance(configuration, Error):
        print(json.dumps(response_fields(MIN_REVISION, configuration)))
        return 1
    negotiation = negotiate_revision(global_arguments)
    if isinstance(negotiation, Error):
        print(json.dumps(response_json(MIN_REVISION, negotiation)))
        return 1
    revision = negotiation.value
    try:
        result = run_command(global_arguments, directory, command_args, revision, configuration.value)
    except (OSError, UnicodeError, ValueError) as error:
        result = invalid(str(error))
    if isinstance(result, Error):
        print(json.dumps(response_json(revision, result)))
        return 1
    if isinstance(result.value, DiscoverVersion):
        print(json.dumps({"max_revision": str(MAX_REVISION), "min_revision": str(MIN_REVISION)}))
        return 0
    print(json.dumps(response_json(revision, result.value)))
    if isinstance(result.value, Readiness) and result.value.status is CheckResult.FAIL:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
