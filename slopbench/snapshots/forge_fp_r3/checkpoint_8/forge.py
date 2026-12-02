import argparse
import json
import re
import sqlite3
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum, IntEnum
from pathlib import Path
from typing import ClassVar, Generic, Protocol, TypeVar
from uuid import UUID, uuid4

import yaml


class ErrorKind(str, Enum):
    VALIDATION = "validation_error"
    INVALID_OPERATION = "invalid_operation"
    INVALID_TRANSITION = "invalid_transition"
    NOT_FOUND = "not_found"
    DUPLICATE_ASSIGNMENT = "duplicate_assignment"
    CONFLICT = "conflict"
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


class Scope(str, Enum):
    PROJECT = "project"
    SYSTEM = "system"


class ProtectedOperation(str, Enum):
    CREATE = "blueprint:create"
    DELETE = "blueprint:delete"


@dataclass(frozen=True)
class Caller:
    scope: Scope
    role: str | None


@dataclass(frozen=True)
class Configuration:
    rules_file: Path | None = None
    enabled_plugins: tuple[str, ...] = ()


@dataclass(frozen=True)
class Rule:
    operation: ProtectedOperation
    role: str


def parse_configuration(value: object) -> Configuration | Error:
    if value is None:
        return Configuration()
    if not isinstance(value, dict):
        return Error(ErrorKind.CONFIGURATION, "Configuration must be a YAML mapping")
    rules_file = value.get("rules_file")
    if "rules_file" in value and (not isinstance(rules_file, str) or not rules_file):
        return Error(ErrorKind.CONFIGURATION, "rules_file must be a non-empty string path")
    plugins = value.get("enabled_plugins", [])
    if not isinstance(plugins, list) or any(not isinstance(name, str) for name in plugins):
        return Error(ErrorKind.CONFIGURATION, "enabled_plugins must be a list of strings")
    return Configuration(Path(rules_file) if isinstance(rules_file, str) else None, tuple(plugins))


def parse_rules(value: object) -> tuple[Rule, ...] | Error:
    if value is None:
        return ()
    if not isinstance(value, dict):
        return Error(ErrorKind.CONFIGURATION, "Rules file must contain a YAML mapping")
    rules: tuple[Rule, ...] = ()
    for operation in ProtectedOperation:
        if operation.value not in value:
            continue
        role = value[operation.value]
        if not isinstance(role, str):
            return Error(ErrorKind.CONFIGURATION, f"Rule for {operation.value} must specify a string role")
        rules = (*rules, Rule(operation, role))
    return rules


def parse_caller(scope: str, role: str | None) -> Caller | Error:
    try:
        return Caller(Scope(scope), role)
    except ValueError:
        return Error(ErrorKind.VALIDATION, f"Unrecognized scope: {scope!r}")


def authorize(operation: ProtectedOperation, caller: Caller, rules: tuple[Rule, ...]) -> Error | None:
    if caller.scope is Scope.SYSTEM:
        return Error(ErrorKind.FORBIDDEN, f"System scope is unsupported for {operation.value}")
    required_role = next((rule.role for rule in rules if rule.operation is operation), None)
    if required_role is not None and caller.role != required_role:
        return Error(ErrorKind.FORBIDDEN, f"{operation.value} requires the role {required_role!r}")
    return None


class CheckResult(str, Enum):
    PASS = "pass"
    FAIL = "fail"


class RulesFileFormat(Enum):
    UNCONFIGURED = "No rules file configured"
    MISSING = "Rules file does not exist"
    YAML = "Rules file uses YAML"
    JSON = "Rules file uses JSON"
    UNKNOWN = "Rules file format is unsupported"
    UNREADABLE = "Rules file could not be read"


@dataclass(frozen=True)
class ReadinessCheck:
    name: str
    detail: str
    result: CheckResult

    def to_json(self) -> dict[str, str]:
        return {"name": self.name, "detail": self.detail, "result": self.result.value}


@dataclass(frozen=True)
class Readiness:
    checks: tuple[ReadinessCheck, ...]

    @property
    def status(self) -> CheckResult:
        return CheckResult.PASS if all(check.result is CheckResult.PASS for check in self.checks) else CheckResult.FAIL

    def to_json(self) -> dict:
        return {"status": self.status.value, "checks": [check.to_json() for check in self.checks]}


def check_readiness(rules_format: RulesFileFormat) -> Readiness:
    passing_formats = (RulesFileFormat.UNCONFIGURED, RulesFileFormat.YAML)
    result = CheckResult.PASS if rules_format in passing_formats else CheckResult.FAIL
    return Readiness((ReadinessCheck("rules_file_format", rules_format.value, result),))


SCHEMA_HEAD = 1


@dataclass(frozen=True)
class UninitializedSchema:
    pass


@dataclass(frozen=True)
class StoredSchema:
    version: int


@dataclass(frozen=True)
class SchemaCreated:
    def to_json(self) -> dict[str, str]:
        return {"status": "created"}


@dataclass(frozen=True)
class SchemaVersion:
    schema: StoredSchema

    def to_json(self) -> dict[str, str]:
        return {"version": str(self.schema.version)}


class UpgradeStatus(str, Enum):
    UP_TO_DATE = "up_to_date"
    UPGRADED = "upgraded"


@dataclass(frozen=True)
class SchemaUpgrade(SchemaVersion):
    status: UpgradeStatus

    def to_json(self) -> dict[str, str]:
        return {**super().to_json(), "status": self.status.value}


SchemaState = UninitializedSchema | StoredSchema
SchemaResponse = SchemaCreated | SchemaVersion


@dataclass(frozen=True)
class WriteSchema:
    schema: StoredSchema
    response: SchemaResponse


def initialize_schema(schema: SchemaState) -> WriteSchema | Error:
    if isinstance(schema, StoredSchema):
        return Error(ErrorKind.CONFLICT, "Schema already exists")
    return WriteSchema(StoredSchema(SCHEMA_HEAD), SchemaCreated())


def schema_not_initialized() -> Error:
    return Error(ErrorKind.NOT_FOUND, "Schema has not been initialized")


def schema_version(schema: SchemaState) -> SchemaVersion | Error:
    if isinstance(schema, UninitializedSchema):
        return schema_not_initialized()
    if schema.version < 1:
        return Error(ErrorKind.VALIDATION, "Stored schema version must be positive")
    return SchemaVersion(schema)


def upgrade_schema(schema: SchemaState) -> SchemaUpgrade | WriteSchema | Error:
    if isinstance(schema, UninitializedSchema):
        return schema_not_initialized()
    if schema.version == SCHEMA_HEAD:
        return SchemaUpgrade(schema, UpgradeStatus.UP_TO_DATE)
    if schema.version > SCHEMA_HEAD:
        return Error(ErrorKind.VALIDATION, "Stored schema version exceeds the supported schema version")
    head = StoredSchema(SCHEMA_HEAD)
    return WriteSchema(head, SchemaUpgrade(head, UpgradeStatus.UPGRADED))


class Revision(IntEnum):
    V1_0 = 0
    V1_1 = 1
    V1_2 = 2

    def __str__(self) -> str:
        return f"1.{self.value}"


MIN_REVISION = min(Revision)
MAX_REVISION = max(Revision)
LOWERCASE_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def parse_revision(value: str) -> Revision | Error:
    if value == "latest":
        return MAX_REVISION
    if not re.fullmatch(r"[0-9]+\.[0-9]+", value):
        return Error(ErrorKind.PARSE, f"Invalid revision: {value!r}. Expected major.minor or latest")
    major, minor = (component.lstrip("0") or "0" for component in value.split("."))
    for revision in Revision:
        if f"{major}.{minor}" == str(revision):
            return revision
    return Error(ErrorKind.UNSUPPORTED_REVISION, f"Unsupported revision: {value!r}")


def require_revision(revision: Revision, minimum: Revision, feature: str) -> Error | None:
    if revision < minimum:
        return Error(ErrorKind.REVISION_TOO_LOW, f"{feature} requires revision {minimum} or higher")
    return None


@dataclass(frozen=True)
class VersionDiscovery:
    def to_json(self) -> dict[str, str]:
        return {"max_revision": str(MAX_REVISION), "min_revision": str(MIN_REVISION)}


@dataclass(frozen=True)
class Requirement:
    resource_type: str
    resource_count: int

    def to_json(self) -> dict:
        return {
            "resource_type": self.resource_type,
            "resource_count": self.resource_count,
        }


@dataclass(frozen=True)
class ConstrainedRequirement(Requirement):
    capabilities: tuple[str, ...]

    def to_json(self) -> dict:
        return {**super().to_json(), "capabilities": list(self.capabilities)}


@dataclass(frozen=True)
class Draft:
    name: str
    requirement_sets: tuple[Requirement, ...]


@dataclass(frozen=True)
class Blueprint:
    uuid: UUID
    created_at: datetime
    draft: Draft

    def to_json(self) -> dict:
        return {
            "uuid": str(self.uuid),
            "name": self.draft.name,
            "requirement_sets": [item.to_json() for item in self.draft.requirement_sets],
            "created_at": self.created_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }


@dataclass(frozen=True)
class Violations:
    details: tuple[str, ...]


def parse_capabilities(value: object, field: str) -> tuple[str, ...] | Violations:
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return tuple(value)
    return Violations((f"{field} must be an array of strings",))


def parse_requirement(value: object, index: int) -> Requirement | Violations:
    field = f"requirement_sets[{index}]"
    if not isinstance(value, dict):
        return Violations((f"{field} must be an object",))

    unknown = value.keys() - {"resource_type", "resource_count", "capabilities"}
    unsupported = tuple(f"{field} contains unsupported key {key!r}" for key in sorted(unknown))
    resource_type = value.get("resource_type")
    resource_count = value.get("resource_count")
    type_errors = () if isinstance(resource_type, str) else (
        f"{field}.resource_type must be present and a string",
    )
    count_errors = () if type(resource_count) is int and resource_count > 0 else (
        f"{field}.resource_count must be present and a positive integer",
    )
    capabilities = (
        parse_capabilities(value["capabilities"], f"{field}.capabilities")
        if "capabilities" in value else None
    )
    capability_errors = capabilities.details if isinstance(capabilities, Violations) else ()
    errors = unsupported + type_errors + count_errors + capability_errors
    if errors:
        return Violations(errors)
    if isinstance(capabilities, tuple):
        return ConstrainedRequirement(resource_type, resource_count, capabilities)
    return Requirement(resource_type, resource_count)


def parse_requirements(value: object) -> tuple[Requirement, ...] | Violations:
    if not isinstance(value, list) or not value:
        return Violations(("requirement_sets must be present and a non-empty array",))
    parsed = tuple(parse_requirement(item, index) for index, item in enumerate(value))
    errors = tuple(detail for item in parsed if isinstance(item, Violations) for detail in item.details)
    if errors:
        return Violations(errors)
    return tuple(item for item in parsed if isinstance(item, Requirement))


def parse_draft(value: object) -> Draft | Error:
    if not isinstance(value, dict):
        return Error(ErrorKind.VALIDATION, "Blueprint input must be a JSON object")
    name = value.get("name")
    name_errors = () if isinstance(name, str) and name else (
        "name must be present and a non-empty string",
    )
    requirements = parse_requirements(value.get("requirement_sets"))
    requirement_errors = requirements.details if isinstance(requirements, Violations) else ()
    errors = name_errors + requirement_errors
    if errors:
        return Error(ErrorKind.VALIDATION, "; ".join(errors))
    return Draft(name, requirements)


class BindingStatus(str, Enum):
    UNBOUND = "unbound"
    BOUND = "bound"


@dataclass(frozen=True)
class Unbound:
    status: ClassVar[BindingStatus] = BindingStatus.UNBOUND


@dataclass(frozen=True)
class Bound:
    assignment_id: UUID
    status: ClassVar[BindingStatus] = BindingStatus.BOUND


@dataclass(frozen=True)
class NoTenant:
    pass


@dataclass(frozen=True)
class TenantID:
    value: str


@dataclass(frozen=True)
class Allocation:
    uuid: UUID
    blueprint_name: str
    requirement_set_index: int
    created_at: datetime

    binding: Unbound | Bound = Unbound()
    tenant: NoTenant | TenantID = NoTenant()

    def to_json(self) -> dict:
        return {
            "uuid": str(self.uuid),
            "blueprint_name": self.blueprint_name,
            "requirement_set_index": self.requirement_set_index,
            "binding_status": self.binding.status.value,
            "assignment_id": str(self.binding.assignment_id) if isinstance(self.binding, Bound) else None,
            "created_at": self.created_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }

    def stored_fields(self) -> dict:
        return {
            **self.to_json(),
            "tenant_id": self.tenant.value if isinstance(self.tenant, TenantID) else None,
        }

    def response_fields(self, revision: Revision) -> dict:
        return self.stored_fields() if revision >= Revision.V1_1 else self.to_json()


Blueprints = tuple[Blueprint, ...]
Allocations = tuple[Allocation, ...]


@dataclass(frozen=True)
class UnitDetails:
    category: str
    manufacturer: str
    host: str
    capacity: int
    capabilities: frozenset[str] = frozenset()


@dataclass(frozen=True)
class TopLevel:
    pass


ParentID = TypeVar("ParentID", str, UUID)


@dataclass(frozen=True)
class ChildOf(Generic[ParentID]):
    identifier: ParentID


@dataclass(frozen=True)
class UnitDraft:
    details: UnitDetails
    parent: TopLevel | ChildOf[str]


class UnitStatus(str, Enum):
    ACTIVE = "active"
    INACTIVE = "inactive"


@dataclass(frozen=True)
class Unit:
    uuid: UUID
    created_at: datetime
    details: UnitDetails
    parent: TopLevel | ChildOf[UUID]
    module_uuids: tuple[UUID, ...] = ()
    status: UnitStatus = UnitStatus.ACTIVE

    @property
    def reserved_capacity(self) -> int:
        return self.details.capacity if self.status is UnitStatus.INACTIVE else 0

    def scalar_fields(self) -> dict[str, str | int | None]:
        return {
            "uuid": str(self.uuid),
            "category": self.details.category,
            "manufacturer": self.details.manufacturer,
            "host": self.details.host,
            "status": self.status.value,
            "parent_uuid": str(self.parent.identifier) if isinstance(self.parent, ChildOf) else None,
            "capacity": self.details.capacity,
            "created_at": self.created_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }

    def creation_fields(self) -> dict:
        return {
            **self.scalar_fields(),
            "module_uuids": sorted(map(str, self.module_uuids)),
        }

    def to_json(self) -> dict:
        return {
            **self.creation_fields(),
            "capabilities": sorted(self.details.capabilities),
            "reserved_capacity": self.reserved_capacity,
        }


Units = tuple[Unit, ...]


@dataclass(frozen=True)
class NoFirmware:
    pass


@dataclass(frozen=True)
class FirmwareImage:
    uuid: UUID


Firmware = NoFirmware | FirmwareImage


@dataclass(frozen=True)
class ModuleDraft:
    unit_uuid: str
    component_type: str
    firmware: Firmware


@dataclass(frozen=True)
class Module:
    uuid: UUID
    unit_uuid: UUID
    component_type: str
    firmware: Firmware
    created_at: datetime

    def to_json(self) -> dict[str, str | None]:
        return {
            "uuid": str(self.uuid),
            "unit_uuid": str(self.unit_uuid),
            "component_type": self.component_type,
            "firmware_image": str(self.firmware.uuid) if isinstance(self.firmware, FirmwareImage) else None,
            "created_at": self.created_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }


@dataclass(frozen=True)
class TagDraft:
    module_uuid: str
    key: str
    value: str


@dataclass(frozen=True)
class Tag:
    uuid: UUID
    module_uuid: UUID
    key: str
    value: str
    created_at: datetime

    def to_json(self) -> dict[str, str]:
        return {
            "uuid": str(self.uuid),
            "module_uuid": str(self.module_uuid),
            "key": self.key,
            "value": self.value,
            "created_at": self.created_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }


Modules = tuple[Module, ...]
Tags = tuple[Tag, ...]
MetadataResource = TypeVar("MetadataResource", bound=Module | Tag)


@dataclass(frozen=True)
class State:
    blueprints: Blueprints
    allocations: Allocations
    units: Units = ()
    modules: Modules = ()
    tags: Tags = ()


@dataclass(frozen=True)
class Listed:
    blueprints: Blueprints

    def to_json(self) -> dict:
        return {"blueprints": [item.to_json() for item in self.blueprints]}


@dataclass(frozen=True)
class Deleted:
    count: int

    def to_json(self) -> dict:
        return {"deleted": self.count}


@dataclass(frozen=True)
class ListedModules:
    modules: Modules

    def to_json(self) -> dict:
        return {"modules": [item.to_json() for item in self.modules]}


@dataclass(frozen=True)
class ListedTags:
    tags: Tags

    def to_json(self) -> dict:
        return {"tags": [item.to_json() for item in self.tags]}


@dataclass(frozen=True)
class WriteInventory:
    state: State
    response: Module | Tag | Deleted


@dataclass(frozen=True)
class Write:
    blueprints: Blueprints
    response: Blueprint | Deleted


@dataclass(frozen=True)
class ListedAllocations:
    allocations: Allocations

    def response_fields(self, revision: Revision) -> dict:
        return {"allocations": [item.response_fields(revision) for item in self.allocations]}


@dataclass(frozen=True)
class CreatedAllocations:
    allocations: Allocations

    def to_json(self) -> dict:
        return {"allocations": [item.to_json() for item in self.allocations]}


@dataclass(frozen=True)
class Accepted:
    def to_json(self) -> dict:
        return {"status": "accepted"}


@dataclass(frozen=True)
class WriteAllocations:
    allocations: Allocations
    response: CreatedAllocations | Accepted | Deleted


@dataclass(frozen=True)
class ListedUnits:
    units: Units

    def to_json(self) -> dict:
        return {"units": [unit.to_json() for unit in self.units]}


@dataclass(frozen=True)
class CreatedUnit:
    unit: Unit

    def to_json(self) -> dict:
        return self.unit.creation_fields()


@dataclass(frozen=True)
class WriteUnits:
    units: Units
    response: Unit | CreatedUnit


@dataclass(frozen=True)
class ListedCapabilities:
    capabilities: frozenset[str]

    def to_json(self) -> dict:
        return {"capabilities": sorted(self.capabilities)}


@dataclass(frozen=True)
class AllocationPlan:
    blueprint_name: str
    requirement_set_indices: tuple[int, ...]

    def create(
        self, existing: Allocations, identifiers: tuple[UUID, ...], created_at: datetime
    ) -> WriteAllocations | Error:
        if len(identifiers) != len(self.requirement_set_indices):
            return Error(ErrorKind.VALIDATION, "Allocation plan requires one UUID per allocation")
        created = tuple(
            Allocation(identifier, self.blueprint_name, index, created_at)
            for identifier, index in zip(identifiers, self.requirement_set_indices)
        )
        return WriteAllocations(existing + created, CreatedAllocations(created))


Response = (
    Blueprint | Listed | Deleted | Allocation | ListedAllocations | CreatedAllocations | Accepted
    | Unit | CreatedUnit | ListedUnits | ListedCapabilities
    | Module | Tag | ListedModules | ListedTags
)
Outcome = Response | Write | WriteAllocations | WriteUnits | WriteInventory | AllocationPlan | Error


class Command(Protocol):
    def execute(self, state: State) -> Outcome: ...


def unit_not_found(identifier: str | UUID) -> Error:
    return Error(ErrorKind.NOT_FOUND, f"Unit not found: '{identifier}'")


def find_unit(units: Units, identifier: str | UUID) -> Unit | Error:
    key = str(identifier)
    return next(
        (unit for unit in units if str(unit.uuid) == key),
        unit_not_found(identifier),
    )


def resolve_parent(units: Units, parent: TopLevel | ChildOf[str]) -> TopLevel | ChildOf[UUID] | Error:
    if isinstance(parent, TopLevel):
        return parent
    unit = find_unit(units, parent.identifier)
    return unit if isinstance(unit, Error) else ChildOf(unit.uuid)


@dataclass(frozen=True)
class CreateUnit:
    draft: UnitDraft
    identifier: UUID
    created_at: datetime

    def execute(self, state: State) -> WriteUnits | Error:
        parent = resolve_parent(state.units, self.draft.parent)
        if isinstance(parent, Error):
            return parent
        unit = Unit(self.identifier, self.created_at, self.draft.details, parent)
        return WriteUnits((*state.units, unit), CreatedUnit(unit))


@dataclass(frozen=True)
class GetUnit:
    identifier: str

    def execute(self, state: State) -> Unit | Error:
        return find_unit(state.units, self.identifier)


@dataclass(frozen=True)
class SetUnitStatus:
    identifier: UUID
    status: UnitStatus

    def execute(self, state: State) -> WriteUnits | Error:
        unit = find_unit(state.units, self.identifier)
        if isinstance(unit, Error):
            return unit
        if unit.status is self.status:
            return Error(
                ErrorKind.INVALID_TRANSITION,
                f"Unit '{unit.uuid}' is already {self.status.value}",
            )
        updated = replace(unit, status=self.status)
        return WriteUnits(tuple(updated if item.uuid == unit.uuid else item for item in state.units), updated)


@dataclass(frozen=True)
class ListCapabilities:
    def execute(self, state: State) -> ListedCapabilities:
        return ListedCapabilities(frozenset(
            capability
            for unit in state.units
            if unit.status is UnitStatus.ACTIVE
            for capability in unit.details.capabilities
        ))


@dataclass(frozen=True)
class FieldFilter:
    field: str
    expected: str

    def matches(self, fields: Mapping[str, str | int | None]) -> bool:
        if self.field not in fields:
            return False
        value = fields[self.field]
        return self.expected == ("null" if value is None else str(value))


@dataclass(frozen=True)
class ListUnits:
    filters: tuple[FieldFilter, ...]

    def matches(self, unit: Unit) -> bool:
        fields = unit.scalar_fields()
        return all(unit_filter.matches(fields) for unit_filter in self.filters)

    def execute(self, state: State) -> ListedUnits:
        return ListedUnits(tuple(sorted(
            filter(self.matches, state.units),
            key=lambda unit: (unit.details.host, unit.details.category, unit.created_at, unit.uuid),
        )))


def find_resource(
    records: tuple[MetadataResource, ...], identifier: str, name: str,
) -> MetadataResource | Error:
    return next(
        (record for record in records if str(record.uuid) == identifier),
        Error(ErrorKind.NOT_FOUND, f"{name} not found: '{identifier}'"),
    )


def list_resources(
    records: tuple[MetadataResource, ...],
    filters: tuple[FieldFilter, ...],
    sort_key: Callable[[MetadataResource], tuple[UUID, datetime | str, UUID]],
) -> tuple[MetadataResource, ...]:
    def matches(record: MetadataResource) -> bool:
        fields = record.to_json()
        return all(field_filter.matches(fields) for field_filter in filters)

    return tuple(sorted(filter(matches, records), key=sort_key))


@dataclass(frozen=True)
class CreateModule:
    draft: ModuleDraft
    identifier: UUID
    created_at: datetime

    def execute(self, state: State) -> WriteInventory | Error:
        unit = find_unit(state.units, self.draft.unit_uuid)
        if isinstance(unit, Error):
            return unit
        module = Module(self.identifier, unit.uuid, self.draft.component_type, self.draft.firmware, self.created_at)
        parent = replace(unit, module_uuids=tuple(sorted((*unit.module_uuids, module.uuid))))
        units = tuple(parent if item.uuid == unit.uuid else item for item in state.units)
        return WriteInventory(replace(state, units=units, modules=(*state.modules, module)), module)


@dataclass(frozen=True)
class ListModules:
    filters: tuple[FieldFilter, ...]

    def execute(self, state: State) -> ListedModules:
        return ListedModules(list_resources(
            state.modules, self.filters, lambda module: (module.unit_uuid, module.created_at, module.uuid)
        ))


@dataclass(frozen=True)
class GetModule:
    identifier: str

    def execute(self, state: State) -> Module | Error:
        return find_resource(state.modules, self.identifier, "Module")


@dataclass(frozen=True)
class FlashModule:
    identifier: str
    image: FirmwareImage

    def execute(self, state: State) -> WriteInventory | Error:
        module = find_resource(state.modules, self.identifier, "Module")
        if isinstance(module, Error):
            return module
        if not any(item.firmware == self.image for item in state.modules):
            return Error(ErrorKind.FLASH_FAILED, f"Firmware image not found: '{self.image.uuid}'")
        updated = replace(module, firmware=self.image)
        modules = tuple(updated if item.uuid == module.uuid else item for item in state.modules)
        return WriteInventory(replace(state, modules=modules), updated)


@dataclass(frozen=True)
class CreateTag:
    draft: TagDraft
    identifier: UUID
    created_at: datetime

    def execute(self, state: State) -> WriteInventory | Error:
        module = find_resource(state.modules, self.draft.module_uuid, "Module")
        if isinstance(module, Error):
            return module
        if any(tag.module_uuid == module.uuid and tag.key == self.draft.key for tag in state.tags):
            return Error(ErrorKind.CONFLICT, f"Tag key already exists on module '{module.uuid}': {self.draft.key!r}")
        tag = Tag(self.identifier, module.uuid, self.draft.key, self.draft.value, self.created_at)
        return WriteInventory(replace(state, tags=(*state.tags, tag)), tag)


@dataclass(frozen=True)
class ListTags:
    filters: tuple[FieldFilter, ...]

    def execute(self, state: State) -> ListedTags:
        return ListedTags(list_resources(state.tags, self.filters, lambda tag: (tag.module_uuid, tag.key, tag.uuid)))


@dataclass(frozen=True)
class GetTag:
    identifier: str

    def execute(self, state: State) -> Tag | Error:
        return find_resource(state.tags, self.identifier, "Tag")


@dataclass(frozen=True)
class DeleteTag:
    identifier: str

    def execute(self, state: State) -> WriteInventory | Error:
        tag = find_resource(state.tags, self.identifier, "Tag")
        if isinstance(tag, Error):
            return tag
        tags = tuple(item for item in state.tags if item.uuid != tag.uuid)
        return WriteInventory(replace(state, tags=tags), Deleted(1))


@dataclass(frozen=True)
class Create:
    blueprint: Blueprint

    def execute(self, state: State) -> Outcome:
        name = self.blueprint.draft.name
        if any(item.draft.name == name for item in state.blueprints):
            return Error(ErrorKind.CONFLICT, f"Blueprint name already exists: '{name}'")
        return Write((*state.blueprints, self.blueprint), self.blueprint)


@dataclass(frozen=True)
class ListBlueprints:
    def execute(self, state: State) -> Outcome:
        return Listed(tuple(sorted(
            state.blueprints, key=lambda item: (item.created_at, item.draft.name, item.uuid)
        )))


def find_blueprint(
    blueprints: Blueprints,
    identifier: str | UUID,
    lookup_key: Callable[[Blueprint], str | UUID],
) -> Blueprint | Error:
    return next(
        (item for item in blueprints if lookup_key(item) == identifier),
        Error(ErrorKind.NOT_FOUND, f"Blueprint not found: '{identifier}'"),
    )


@dataclass(frozen=True)
class GetBlueprintByUUID:
    identifier: UUID

    def execute(self, state: State) -> Outcome:
        return find_blueprint(state.blueprints, self.identifier, lambda item: item.uuid)


@dataclass(frozen=True)
class GetBlueprintByName:
    name: str

    def execute(self, state: State) -> Outcome:
        return find_blueprint(state.blueprints, self.name, lambda item: item.draft.name)


def parse_blueprint_lookup(identifier: str, revision: Revision) -> Command | Error:
    if LOWERCASE_UUID.fullmatch(identifier):
        return GetBlueprintByUUID(UUID(identifier))
    gate = require_revision(revision, Revision.V1_2, "blueprint get-by-name")
    return gate if gate is not None else GetBlueprintByName(identifier)


@dataclass(frozen=True)
class DeleteByIdentifier:
    identifier: str

    def execute(self, state: State) -> Outcome:
        match = find_blueprint(state.blueprints, self.identifier, lambda item: str(item.uuid))
        if isinstance(match, Error):
            return match
        return Write(tuple(item for item in state.blueprints if item.uuid != match.uuid), Deleted(1))


@dataclass(frozen=True)
class DeleteByNames:
    names: tuple[str, ...]

    def execute(self, state: State) -> Outcome:
        existing = frozenset(item.draft.name for item in state.blueprints)
        unresolved = tuple(name for name in self.names if name not in existing)
        if unresolved:
            return Error(
                ErrorKind.NOT_FOUND,
                "Blueprint names not found: " + json.dumps(unresolved, ensure_ascii=False),
            )
        requested = frozenset(self.names)
        remaining = tuple(item for item in state.blueprints if item.draft.name not in requested)
        return Write(remaining, Deleted(len(state.blueprints) - len(remaining)))


def allocation_count(requirement: Requirement) -> int:
    if isinstance(requirement, ConstrainedRequirement) and "category=TYPE_A" in requirement.capabilities:
        return 2
    return 1


@dataclass(frozen=True)
class CreateAllocations:
    blueprint_name: str

    def execute(self, state: State) -> Outcome:
        blueprint = next((item for item in state.blueprints if item.draft.name == self.blueprint_name), None)
        if blueprint is None:
            return Error(ErrorKind.NOT_FOUND, f"Blueprint not found: '{self.blueprint_name}'")
        indices = tuple(
            index
            for index, requirement in enumerate(blueprint.draft.requirement_sets)
            for _ in range(allocation_count(requirement))
        )
        return AllocationPlan(self.blueprint_name, indices)


@dataclass(frozen=True)
class ListAllocations:
    filters: tuple[Callable[[Allocation], bool], ...]

    def execute(self, state: State) -> Outcome:
        matches = (item for item in state.allocations if all(match(item) for match in self.filters))
        return ListedAllocations(tuple(sorted(matches, key=lambda item: (item.created_at, item.uuid))))


@dataclass(frozen=True)
class GetAllocation:
    identifier: str

    def execute(self, state: State) -> Outcome:
        return next(
            (item for item in state.allocations if str(item.uuid) == self.identifier),
            Error(ErrorKind.NOT_FOUND, f"Allocation not found: '{self.identifier}'"),
        )


class Operation(str, Enum):
    ADD = "add"
    REMOVE = "remove"


@dataclass(frozen=True)
class BindingChange:
    identifier: UUID
    operation: Operation


def allocation_not_found(identifier: str | UUID) -> Error:
    return Error(ErrorKind.NOT_FOUND, f"Allocation not found: '{identifier}'")


def find_missing_allocation(allocations: Allocations, identifiers: Iterable[UUID]) -> Error | None:
    existing = frozenset(item.uuid for item in allocations)
    return next((allocation_not_found(identifier) for identifier in identifiers if identifier not in existing), None)


@dataclass(frozen=True)
class BindAllocations:
    assignment: Bound
    changes: tuple[BindingChange, ...]
    tenant: NoTenant | TenantID

    def execute(self, state: State) -> Outcome:
        missing = find_missing_allocation(state.allocations, (change.identifier for change in self.changes))
        if missing is not None:
            return missing
        if any(change.operation is Operation.ADD for change in self.changes) and any(
            item.binding == self.assignment for item in state.allocations
        ):
            return Error(
                ErrorKind.DUPLICATE_ASSIGNMENT,
                f"Assignment already has bound allocations: '{self.assignment.assignment_id}'",
            )
        bindings = {Operation.ADD: self.assignment, Operation.REMOVE: Unbound()}
        updates = {change.identifier: bindings[change.operation] for change in self.changes}
        allocations = tuple(
            self.apply(item, updates[item.uuid]) if item.uuid in updates else item
            for item in state.allocations
        )
        return WriteAllocations(allocations, Accepted())

    def apply(self, allocation: Allocation, binding: Unbound | Bound) -> Allocation:
        tenant = self.tenant if isinstance(self.tenant, TenantID) else allocation.tenant
        return replace(allocation, binding=binding, tenant=tenant)


def delete_allocations(allocations: Allocations, matches: Callable[[Allocation], bool]) -> WriteAllocations:
    remaining = tuple(item for item in allocations if not matches(item))
    return WriteAllocations(remaining, Deleted(len(allocations) - len(remaining)))


@dataclass(frozen=True)
class DeleteAllocationsByAssignment:
    assignment: Bound

    def execute(self, state: State) -> Outcome:
        return delete_allocations(state.allocations, lambda item: item.binding == self.assignment)


@dataclass(frozen=True)
class DeleteAllocationsByIDs:
    identifiers: tuple[UUID, ...]

    def execute(self, state: State) -> Outcome:
        missing = find_missing_allocation(state.allocations, self.identifiers)
        if missing is not None:
            return missing
        requested = frozenset(self.identifiers)
        return delete_allocations(state.allocations, lambda item: item.uuid in requested)


def parse_assignment(value: object) -> Bound | Error:
    if isinstance(value, str):
        try:
            return Bound(UUID(value))
        except ValueError:
            pass
    return Error(ErrorKind.VALIDATION, "assignment_id must be present and a UUID")


def parse_allocation_ids(values: Iterable[str]) -> tuple[UUID, ...] | Error:
    def parse(value: str) -> UUID | Error:
        try:
            return UUID(value)
        except ValueError:
            return allocation_not_found(value)

    identifiers = tuple(map(parse, values))
    error = next((item for item in identifiers if isinstance(item, Error)), None)
    if error is not None:
        return error
    return tuple(item for item in identifiers if isinstance(item, UUID))


def parse_bind_tenant(value: Mapping[str, object], revision: Revision) -> NoTenant | TenantID | Error:
    if "tenant_id" not in value:
        return NoTenant()
    gate = require_revision(revision, Revision.V1_1, "tenant_id in allocation bind")
    if gate is not None:
        return gate
    tenant = value["tenant_id"]
    return TenantID(tenant) if isinstance(tenant, str) else Error(ErrorKind.VALIDATION, "tenant_id must be a string")


def parse_bind_allocations(value: object, revision: Revision) -> BindAllocations | Error:
    if not isinstance(value, dict):
        return Error(ErrorKind.VALIDATION, "Bind input must be a JSON object")
    tenant = parse_bind_tenant(value, revision)
    if isinstance(tenant, Error):
        return tenant
    assignment = parse_assignment(value.get("assignment_id"))
    if isinstance(assignment, Error):
        return assignment
    allocations = value.get("allocations")
    if not isinstance(allocations, dict) or not allocations:
        return Error(ErrorKind.VALIDATION, "allocations must be present and a non-empty object")
    try:
        operations = tuple(map(Operation, allocations.values()))
    except ValueError:
        return Error(ErrorKind.INVALID_OPERATION, "Allocation operations must be 'add' or 'remove'")
    identifiers = parse_allocation_ids(allocations)
    if isinstance(identifiers, Error):
        return identifiers
    changes = tuple(BindingChange(identifier, operation) for identifier, operation in zip(identifiers, operations))
    return BindAllocations(assignment, changes, tenant)


def parse_create_allocations(value: object) -> CreateAllocations | Error:
    if not isinstance(value, dict):
        return Error(ErrorKind.VALIDATION, "Allocation input must be a JSON object")
    name = value.get("blueprint_name")
    if not isinstance(name, str) or not name:
        return Error(ErrorKind.VALIDATION, "blueprint_name must be present and a non-empty string")
    return CreateAllocations(name)


def parse_unit_text(value: object, field: str) -> str | Violations:
    if isinstance(value, str) and value:
        return value
    return Violations((f"{field} must be a non-empty string",))


def parse_unit_capacity(value: object) -> int | Violations:
    if type(value) is int and value >= 0:
        return value
    return Violations(("capacity must be a non-negative integer",))


def parse_unit_details(fields: dict) -> UnitDetails | Violations:
    parsed = (
        parse_unit_text(fields.get("category"), "category"),
        parse_unit_text(fields.get("manufacturer"), "manufacturer"),
        parse_unit_text(fields.get("host"), "host"),
        parse_unit_capacity(fields.get("capacity")),
        parse_capabilities(fields.get("capabilities", []), "capabilities"),
    )
    match parsed:
        case (str() as category, str() as manufacturer, str() as host, int() as capacity, tuple() as capabilities):
            return UnitDetails(category, manufacturer, host, capacity, frozenset(capabilities))
        case _:
            return Violations(tuple(
                detail for item in parsed if isinstance(item, Violations) for detail in item.details
            ))


def parse_unit_draft(value: object) -> UnitDraft | Error:
    if not isinstance(value, dict):
        return Error(ErrorKind.VALIDATION, "Unit input must be a JSON object")
    details = parse_unit_details(value)
    parent = parse_unit_text(value["parent_uuid"], "parent_uuid") if "parent_uuid" in value else TopLevel()
    forbidden = tuple(
        f"{field} is system-assigned"
        for field in ("uuid", "status", "module_uuids", "created_at")
        if field in value
    )
    errors = tuple(
        detail for item in (details, parent) if isinstance(item, Violations) for detail in item.details
    ) + forbidden
    if isinstance(details, Violations) or isinstance(parent, Violations) or forbidden:
        return Error(ErrorKind.VALIDATION, "; ".join(errors))
    return UnitDraft(details, ChildOf(parent) if isinstance(parent, str) else parent)


def parse_filter(expression: str) -> FieldFilter | Error:
    field, separator, expected = expression.partition("=")
    if not separator:
        return Error(ErrorKind.VALIDATION, f"Invalid filter {expression!r}. Expected key=value")
    return FieldFilter(field, expected)


def parse_filters(expressions: tuple[str, ...]) -> tuple[FieldFilter, ...] | Error:
    parsed = tuple(map(parse_filter, expressions))
    errors = tuple(item.detail for item in parsed if isinstance(item, Error))
    if errors:
        return Error(ErrorKind.VALIDATION, "; ".join(errors))
    return tuple(item for item in parsed if isinstance(item, FieldFilter))


def parse_required_text(value: Mapping[str, object], *fields: str) -> tuple[str, ...] | Error:
    parsed = tuple(parse_unit_text(value.get(field), field) for field in fields)
    errors = tuple(detail for item in parsed if isinstance(item, Violations) for detail in item.details)
    if errors:
        return Error(ErrorKind.VALIDATION, ", ".join(errors))
    return tuple(item for item in parsed if isinstance(item, str))


def parse_image(value: object) -> FirmwareImage | Error:
    if isinstance(value, str) and LOWERCASE_UUID.fullmatch(value):
        return FirmwareImage(UUID(value))
    return Error(ErrorKind.INVALID_IMAGE, "Firmware image must be a lowercase hexadecimal UUID")


def parse_module_draft(value: object) -> ModuleDraft | Error:
    if not isinstance(value, dict):
        return Error(ErrorKind.VALIDATION, "Module input must be a JSON object")
    fields = parse_required_text(value, "unit_uuid", "component_type")
    if isinstance(fields, Error):
        return fields
    unit_uuid, component_type = fields
    raw_image = value.get("firmware_image")
    image = NoFirmware() if raw_image is None else parse_image(raw_image)
    if isinstance(image, Error):
        return image
    return ModuleDraft(unit_uuid, component_type, image)


def parse_tag_draft(value: object) -> TagDraft | Error:
    if not isinstance(value, dict):
        return Error(ErrorKind.VALIDATION, "Tag input must be a JSON object")
    fields = parse_required_text(value, "module_uuid", "key", "value")
    if isinstance(fields, Error):
        return fields
    module_uuid, key, tag_value = fields
    return TagDraft(module_uuid, key, tag_value)


def reject_json_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant {value}")


Parsed = TypeVar("Parsed")


def parse_payload(payload: str, parse: Callable[[object], Parsed | Error]) -> Parsed | Error:
    try:
        value = json.loads(payload, parse_constant=reject_json_constant)
    except (ValueError, RecursionError) as exc:
        return Error(ErrorKind.VALIDATION, f"Invalid JSON: {exc}")
    return parse(value)


def read_create(_args: argparse.Namespace) -> Command | Error:
    draft = parse_payload(sys.stdin.read(), parse_draft)
    if isinstance(draft, Error):
        return draft
    now = datetime.now(timezone.utc).replace(microsecond=0)
    return Create(Blueprint(uuid4(), now, draft))


def read_delete(args: argparse.Namespace) -> Command:
    if args.names is not None:
        return DeleteByNames(tuple(args.names.split(",")))
    return DeleteByIdentifier(args.identifier)


def read_create_allocations(_args: argparse.Namespace) -> Command | Error:
    return parse_payload(sys.stdin.read(), parse_create_allocations)


def read_list_allocations(args: argparse.Namespace) -> Command:
    assignment = None if args.assignment is None else parse_assignment(args.assignment)
    if isinstance(assignment, Error):
        return ListAllocations((lambda _: False,))
    try:
        status = None if args.status is None else BindingStatus(args.status)
    except ValueError:
        return ListAllocations((lambda _: False,))
    by_assignment = () if assignment is None else (lambda item: item.binding == assignment,)
    by_status = () if status is None else (lambda item: item.binding.status is status,)
    return ListAllocations(by_assignment + by_status)


def read_bind_allocations(args: argparse.Namespace) -> Command | Error:
    return parse_payload(sys.stdin.read(), lambda value: parse_bind_allocations(value, args.revision))


def read_delete_allocations(args: argparse.Namespace) -> Command | Error:
    if args.assignment is not None:
        assignment = parse_assignment(args.assignment)
        return assignment if isinstance(assignment, Error) else DeleteAllocationsByAssignment(assignment)
    identifiers = parse_allocation_ids(args.ids.split(","))
    return identifiers if isinstance(identifiers, Error) else DeleteAllocationsByIDs(identifiers)


def read_create_unit(_args: argparse.Namespace) -> Command | Error:
    draft = parse_payload(sys.stdin.read(), parse_unit_draft)
    if isinstance(draft, Error):
        return draft
    return CreateUnit(draft, uuid4(), datetime.now(timezone.utc).replace(microsecond=0))


def read_list_units(args: argparse.Namespace) -> Command | Error:
    generic = parse_filters(tuple(args.filter or ()))
    if isinstance(generic, Error):
        return generic
    named = tuple(
        FieldFilter(field, value)
        for field in ("category", "manufacturer", "host")
        for value in getattr(args, field) or ()
    )
    return ListUnits(named + generic)


def read_created_resource(
    parse: Callable[[object], Parsed | Error],
    create: Callable[[Parsed, UUID, datetime], Command],
) -> Command | Error:
    draft = parse_payload(sys.stdin.read(), parse)
    if isinstance(draft, Error):
        return draft
    return create(draft, uuid4(), datetime.now(timezone.utc).replace(microsecond=0))


def named_filters(*fields: tuple[str, str | None]) -> tuple[FieldFilter, ...]:
    return tuple(FieldFilter(field, value) for field, value in fields if value is not None)


def read_list_modules(args: argparse.Namespace) -> Command | Error:
    generic = parse_filters(tuple(args.filter or ()))
    if isinstance(generic, Error):
        return generic
    return ListModules(named_filters(("unit_uuid", args.unit)) + generic)


def read_flash_module(args: argparse.Namespace) -> Command | Error:
    image = parse_image(args.image)
    return image if isinstance(image, Error) else FlashModule(args.identifier, image)


def read_list_tags(args: argparse.Namespace) -> Command:
    return ListTags(named_filters(("module_uuid", args.module), ("key", args.key)))


def read_tag_update(_args: argparse.Namespace) -> Error:
    return Error(ErrorKind.UNKNOWN_COMMAND, "Unknown command: 'tag update'")


def parse_unit_transition(identifier: str, status: UnitStatus) -> SetUnitStatus | Error:
    try:
        return SetUnitStatus(UUID(identifier), status)
    except ValueError:
        return unit_not_found(identifier)


def add_unit_arguments(resources: argparse._SubParsersAction) -> None:
    unit = resources.add_parser("unit", allow_abbrev=False, add_help=False)
    commands = unit.add_subparsers(required=True)
    create = commands.add_parser("create", allow_abbrev=False, add_help=False)
    create.set_defaults(read_command=read_create_unit)
    listing = commands.add_parser("list", allow_abbrev=False, add_help=False)
    for flag in ("--category", "--manufacturer", "--host", "--filter"):
        listing.add_argument(flag, action="append")
    listing.set_defaults(read_command=read_list_units)
    get = commands.add_parser("get", allow_abbrev=False, add_help=False)
    get.add_argument("identifier")
    get.set_defaults(read_command=lambda args: GetUnit(args.identifier))
    for name, status in (("activate", UnitStatus.ACTIVE), ("deactivate", UnitStatus.INACTIVE)):
        transition = commands.add_parser(name, allow_abbrev=False, add_help=False)
        transition.add_argument("identifier")
        transition.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)
        transition.set_defaults(read_command=lambda args, target=status: parse_unit_transition(args.identifier, target))
    for command in (create, listing, get):
        command.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)


def add_ledger_arguments(resources: argparse._SubParsersAction) -> None:
    ledger = resources.add_parser("ledger", allow_abbrev=False, add_help=False)
    commands = ledger.add_subparsers(required=True)
    capabilities = commands.add_parser("capabilities", allow_abbrev=False, add_help=False)
    capabilities.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)
    capabilities.set_defaults(read_command=lambda _: ListCapabilities())


class InvocationError(Exception):
    pass


class ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise InvocationError(message)


MODULE_LIST_LITERALS = ("--unit", "--filter")
MODULE_FLASH_LITERALS = ("--image",)
TAG_LIST_LITERALS = ("--module", "--key")


def inventory_literal_options(command: tuple[str, ...]) -> tuple[str, ...]:
    match command:
        case ("module", "list"):
            return MODULE_LIST_LITERALS
        case ("module", "flash"):
            return MODULE_FLASH_LITERALS
        case ("tag", "list"):
            return TAG_LIST_LITERALS
        case _:
            return ()


@dataclass(frozen=True)
class NegotiatedArguments:
    revision: Revision
    arguments: tuple[str, ...]


class GlobalOption(str, Enum):
    REVISION = "--revision"
    DATA_DIR = "--data-dir"
    CONFIG = "--config"
    RULES_FILE = "--rules-file"
    ROLE = "--role"
    SCOPE = "--scope"


@dataclass(frozen=True)
class GlobalArgument:
    option: GlobalOption
    value: str | None


def scan_global_arguments(arguments: Sequence[str]) -> Iterable[str | GlobalArgument]:
    options = {option.value: option for option in GlobalOption}
    remaining = iter(enumerate(arguments))
    command: tuple[str, ...] = ()
    for index, argument in remaining:
        if argument == "--":
            yield argument
            yield from (token for _, token in remaining)
            return
        name, separator, value = argument.partition("=")
        option = options.get(name)
        if option is not None:
            following = None
            if not separator:
                prefix = "-" if option is GlobalOption.DATA_DIR else "--"
                if index + 1 < len(arguments) and not arguments[index + 1].startswith(prefix):
                    _, following = next(remaining)
            yield GlobalArgument(option, value if separator else following)
            if option is GlobalOption.DATA_DIR:
                yield argument
                if following is not None:
                    yield following
            continue
        yield argument
        if argument in inventory_literal_options(command):
            following = next(remaining, None)
            if following is not None:
                yield following[1]
        elif not argument.startswith("-") and len(command) < 2:
            command = (*command, argument)


def global_value(arguments: Sequence[GlobalArgument], option: GlobalOption) -> str | None:
    return next((argument.value for argument in reversed(arguments) if argument.option is option), None)


def negotiate_arguments(tokens: Sequence[str | GlobalArgument]) -> NegotiatedArguments | Error:
    revision = MIN_REVISION
    for token in tokens:
        if isinstance(token, GlobalArgument) and token.option is GlobalOption.REVISION:
            if token.value is None:
                return Error(ErrorKind.PARSE, "--revision requires a value")
            parsed = parse_revision(token.value)
            if isinstance(parsed, Error):
                return parsed
            revision = parsed
    return NegotiatedArguments(revision, tuple(token for token in tokens if isinstance(token, str)))


def bind_literal_options(arguments: Sequence[str], options: frozenset[str]) -> tuple[str, ...]:
    remaining = iter(arguments)

    def bound_arguments() -> Iterable[str]:
        for argument in remaining:
            if argument == "--":
                yield argument
                yield from remaining
                return
            if argument in options:
                value = next(remaining, None)
                yield argument if value is None else f"{argument}={value}"
            else:
                yield argument

    return tuple(bound_arguments())


class InventoryArgumentParser(ArgumentParser):
    literal_options: frozenset[str] = frozenset()

    def parse_known_args(
        self, args: Sequence[str] | None = None, namespace: argparse.Namespace | None = None,
    ) -> tuple[argparse.Namespace, list[str]]:
        if self.literal_options and args is not None:
            args = bind_literal_options(args, self.literal_options)
        return super().parse_known_args(args, namespace)


def add_inventory_command(
    commands: argparse._SubParsersAction,
    name: str,
    read: Callable[[argparse.Namespace], Command | Error],
    *literal_options: str,
) -> InventoryArgumentParser:
    command = commands.add_parser(name, allow_abbrev=False, add_help=False)
    command.literal_options = frozenset(literal_options)
    command.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)
    command.set_defaults(read_command=read)
    return command


def add_module_arguments(resources: argparse._SubParsersAction) -> None:
    module = resources.add_parser("module", allow_abbrev=False, add_help=False)
    commands = module.add_subparsers(required=True, parser_class=InventoryArgumentParser)
    add_inventory_command(commands, "create", lambda _: read_created_resource(parse_module_draft, CreateModule))
    listing = add_inventory_command(commands, "list", read_list_modules, *MODULE_LIST_LITERALS)
    listing.add_argument("--unit")
    listing.add_argument("--filter", action="append")
    get = add_inventory_command(commands, "get", lambda args: GetModule(args.identifier))
    get.add_argument("identifier")
    flash = add_inventory_command(commands, "flash", read_flash_module, *MODULE_FLASH_LITERALS)
    flash.add_argument("identifier")
    flash.add_argument("--image", required=True)


def add_tag_arguments(resources: argparse._SubParsersAction) -> None:
    tag = resources.add_parser("tag", allow_abbrev=False, add_help=False)
    commands = tag.add_subparsers(required=True, parser_class=InventoryArgumentParser)
    add_inventory_command(commands, "create", lambda _: read_created_resource(parse_tag_draft, CreateTag))
    listing = add_inventory_command(commands, "list", read_list_tags, *TAG_LIST_LITERALS)
    listing.add_argument("--module")
    listing.add_argument("--key")
    get = add_inventory_command(commands, "get", lambda args: GetTag(args.identifier))
    get.add_argument("identifier")
    delete = add_inventory_command(commands, "delete", lambda args: DeleteTag(args.identifier))
    delete.add_argument("identifier")
    commands.add_parser("update", allow_abbrev=False, add_help=False).set_defaults(read_command=read_tag_update)


@dataclass(frozen=True)
class CheckReadiness:
    pass


@dataclass(frozen=True)
class SchemaAction:
    execute: Callable[[SchemaState], SchemaResponse | WriteSchema | Error]


def read_readiness(_args: argparse.Namespace) -> CheckReadiness:
    return CheckReadiness()


def add_administrative_arguments(resources: argparse._SubParsersAction) -> None:
    check = resources.add_parser("check", allow_abbrev=False, add_help=False)
    checks = check.add_subparsers(required=True)
    readiness = checks.add_parser("readiness", allow_abbrev=False, add_help=False)
    readiness.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)
    readiness.set_defaults(read_command=read_readiness)

    schema = resources.add_parser("schema", allow_abbrev=False, add_help=False)
    commands = schema.add_subparsers(required=True)
    for name, execute in (("init", initialize_schema), ("version", schema_version), ("upgrade", upgrade_schema)):
        command = commands.add_parser(name, allow_abbrev=False, add_help=False)
        command.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)
        action = SchemaAction(execute)
        command.set_defaults(read_command=lambda _, action=action: action)


def parse_arguments(argv: Sequence[str], revision: Revision) -> argparse.Namespace:
    parser = ArgumentParser(allow_abbrev=False, add_help=False)
    parser.add_argument("--data-dir", type=Path)
    resources = parser.add_subparsers(required=True)
    version = resources.add_parser("version", allow_abbrev=False, add_help=False)
    version.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)
    version.set_defaults(read_command=read_version)
    blueprint = resources.add_parser("blueprint", allow_abbrev=False, add_help=False)
    commands = blueprint.add_subparsers(required=True)
    create = commands.add_parser("create", allow_abbrev=False, add_help=False)
    create.set_defaults(read_command=read_create, protected_operation=ProtectedOperation.CREATE)
    listing = commands.add_parser("list", allow_abbrev=False, add_help=False)
    listing.set_defaults(read_command=lambda _: ListBlueprints())
    get = commands.add_parser("get", allow_abbrev=False, add_help=False)
    get.add_argument("identifier")
    get.set_defaults(read_command=lambda args: parse_blueprint_lookup(args.identifier, args.revision))
    delete = commands.add_parser("delete", allow_abbrev=False, add_help=False)
    target = delete.add_mutually_exclusive_group(required=True)
    target.add_argument("identifier", nargs="?")
    target.add_argument("--names")
    delete.set_defaults(read_command=read_delete, protected_operation=ProtectedOperation.DELETE)

    allocation = resources.add_parser("allocation", allow_abbrev=False, add_help=False)
    allocation_commands = allocation.add_subparsers(required=True)
    allocation_create = allocation_commands.add_parser("create", allow_abbrev=False, add_help=False)
    allocation_create.set_defaults(read_command=read_create_allocations)
    allocation_list = allocation_commands.add_parser("list", allow_abbrev=False, add_help=False)
    allocation_list.add_argument("--assignment")
    allocation_list.add_argument("--status")
    allocation_list.set_defaults(read_command=read_list_allocations)
    allocation_get = allocation_commands.add_parser("get", allow_abbrev=False, add_help=False)
    allocation_get.add_argument("identifier")
    allocation_get.set_defaults(read_command=lambda args: GetAllocation(args.identifier))
    allocation_bind = allocation_commands.add_parser("bind", allow_abbrev=False, add_help=False)
    allocation_bind.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)
    allocation_bind.set_defaults(read_command=read_bind_allocations)
    allocation_delete = allocation_commands.add_parser("delete", allow_abbrev=False, add_help=False)
    allocation_delete.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)
    allocation_target = allocation_delete.add_mutually_exclusive_group(required=True)
    allocation_target.add_argument("--assignment")
    allocation_target.add_argument("--ids")
    allocation_delete.set_defaults(read_command=read_delete_allocations)
    add_unit_arguments(resources)
    add_ledger_arguments(resources)
    add_module_arguments(resources)
    add_tag_arguments(resources)
    add_administrative_arguments(resources)
    args, extras = parser.parse_known_args(argv, argparse.Namespace(revision=revision))
    if args.read_command is read_tag_update:
        return args
    if extras:
        parser.error(f"unrecognized arguments: {' '.join(extras)}")
    if args.data_dir is None and args.read_command not in (read_version, read_readiness):
        parser.error("the following arguments are required: --data-dir")
    return args


def read_version(_args: argparse.Namespace) -> VersionDiscovery:
    return VersionDiscovery()


def decode_blueprints(payload: str) -> Blueprints | Error:
    def decode_blueprint(item: dict) -> Blueprint | Error:
        draft = parse_draft(item)
        if isinstance(draft, Error):
            return draft
        created_at = datetime.strptime(item["created_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        return Blueprint(UUID(item["uuid"]), created_at, draft)

    try:
        value = json.loads(payload, parse_constant=reject_json_constant)
        if not isinstance(value, list):
            return Error(ErrorKind.VALIDATION, "Stored blueprints must be an array")
        entries = tuple(decode_blueprint(item) for item in value)
    except (KeyError, TypeError, ValueError, RecursionError) as exc:
        return Error(ErrorKind.VALIDATION, f"Invalid stored blueprint data: {exc}")
    error = next((entry for entry in entries if isinstance(entry, Error)), None)
    if error is not None:
        return error
    return tuple(entry for entry in entries if isinstance(entry, Blueprint))


def parse_allocation(value: object) -> Allocation | Error:
    if not isinstance(value, dict):
        return Error(ErrorKind.VALIDATION, "Stored allocation must be an object")
    identifier = value.get("uuid")
    name = value.get("blueprint_name")
    index = value.get("requirement_set_index")
    created_at = value.get("created_at")
    tenant = value.get("tenant_id")
    if (
        not isinstance(identifier, str)
        or not isinstance(name, str) or not name
        or type(index) is not int or index < 0
        or not isinstance(created_at, str)
        or "assignment_id" not in value
        or (tenant is not None and not isinstance(tenant, str))
    ):
        return Error(ErrorKind.VALIDATION, "Invalid stored allocation fields")
    status, assignment_id = value.get("binding_status"), value["assignment_id"]
    if status == BindingStatus.UNBOUND.value and assignment_id is None:
        binding = Unbound()
    elif status == BindingStatus.BOUND.value:
        binding = parse_assignment(assignment_id)
        if isinstance(binding, Error):
            return binding
    else:
        return Error(ErrorKind.VALIDATION, "Invalid stored allocation binding")
    try:
        timestamp = datetime.strptime(created_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        return Allocation(
            UUID(identifier), name, index, timestamp, binding,
            NoTenant() if tenant is None else TenantID(tenant),
        )
    except ValueError as exc:
        return Error(ErrorKind.VALIDATION, f"Invalid stored allocation data: {exc}")


def parse_allocations(value: object) -> Allocations | Error:
    if not isinstance(value, list):
        return Error(ErrorKind.VALIDATION, "Stored allocations must be an array")
    entries = tuple(map(parse_allocation, value))
    error = next((item for item in entries if isinstance(item, Error)), None)
    if error is not None:
        return error
    return tuple(item for item in entries if isinstance(item, Allocation))


def parse_stored_unit(value: object) -> Unit | Error:
    if not isinstance(value, dict):
        return Error(ErrorKind.VALIDATION, "Stored unit must be an object")
    details = parse_unit_details(value)
    if isinstance(details, Violations):
        return Error(ErrorKind.VALIDATION, "; ".join(details.details))
    identifier, created_at = value.get("uuid"), value.get("created_at")
    parent, modules = value.get("parent_uuid"), value.get("module_uuids")
    if (
        not isinstance(identifier, str)
        or not isinstance(created_at, str)
        or "parent_uuid" not in value
        or (parent is not None and not isinstance(parent, str))
        or not isinstance(modules, list)
        or not all(isinstance(module, str) for module in modules)
    ):
        return Error(ErrorKind.VALIDATION, "Invalid stored unit fields")
    try:
        timestamp = datetime.strptime(created_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        return Unit(
            UUID(identifier), timestamp, details,
            TopLevel() if parent is None else ChildOf(UUID(parent)),
            tuple(map(UUID, modules)),
            UnitStatus(value.get("status")),
        )
    except ValueError as exc:
        return Error(ErrorKind.VALIDATION, f"Invalid stored unit data: {exc}")


def parse_units(value: object) -> Units | Error:
    if not isinstance(value, list):
        return Error(ErrorKind.VALIDATION, "Stored units must be an array")
    entries = tuple(map(parse_stored_unit, value))
    error = next((item for item in entries if isinstance(item, Error)), None)
    if error is not None:
        return error
    return tuple(item for item in entries if isinstance(item, Unit))


def parse_stored_record(
    value: object,
    parse: Callable[[object], Parsed | Error],
    restore: Callable[[Parsed, UUID, datetime], MetadataResource],
) -> MetadataResource | Error:
    if not isinstance(value, dict):
        return Error(ErrorKind.VALIDATION, "Stored module or tag must be an object")
    draft = parse(value)
    if isinstance(draft, Error):
        return draft
    identifier, created_at = value.get("uuid"), value.get("created_at")
    if not isinstance(identifier, str) or not isinstance(created_at, str):
        return Error(ErrorKind.VALIDATION, "Invalid stored identifier or timestamp")
    try:
        timestamp = datetime.strptime(created_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        return restore(draft, UUID(identifier), timestamp)
    except ValueError as exc:
        return Error(ErrorKind.VALIDATION, f"Invalid stored module or tag data: {exc}")


def restore_module(draft: ModuleDraft, identifier: UUID, timestamp: datetime) -> Module:
    return Module(identifier, UUID(draft.unit_uuid), draft.component_type, draft.firmware, timestamp)


def restore_tag(draft: TagDraft, identifier: UUID, timestamp: datetime) -> Tag:
    return Tag(identifier, UUID(draft.module_uuid), draft.key, draft.value, timestamp)


def decode_inventory(
    payload: str,
    parse: Callable[[object], Parsed | Error],
    restore: Callable[[Parsed, UUID, datetime], MetadataResource],
) -> tuple[MetadataResource, ...] | Error:
    def parse_records(value: object) -> tuple[MetadataResource, ...] | Error:
        if not isinstance(value, list):
            return Error(ErrorKind.VALIDATION, "Stored modules or tags must be an array")
        records = tuple(parse_stored_record(item, parse, restore) for item in value)
        error = next((record for record in records if isinstance(record, Error)), None)
        if error is not None:
            return error
        return tuple(record for record in records if not isinstance(record, Error))

    return parse_payload(payload, parse_records)


def load_payload(
    connection: sqlite3.Connection, key: int, decode: Callable[[str], tuple[Parsed, ...] | Error],
) -> tuple[Parsed, ...] | Error:
    row = connection.execute("SELECT payload FROM state WHERE id = ?", (key,)).fetchone()
    return () if row is None else decode(row[0])


def store_payload(connection: sqlite3.Connection, key: int, payload: list[dict]) -> None:
    connection.execute("INSERT OR REPLACE INTO state (id, payload) VALUES (?, ?)", (key, json.dumps(payload)))


DATABASE_NAME = "forge.sqlite3"
CREATE_STATE_TABLE = "CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY, payload TEXT NOT NULL)"


def run_command(directory: Path, command: Command) -> Response | Error:
    directory.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(directory / DATABASE_NAME, timeout=30)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(CREATE_STATE_TABLE)
        blueprints = load_payload(connection, 1, decode_blueprints)
        if isinstance(blueprints, Error):
            return blueprints
        allocations = load_payload(connection, 2, lambda payload: parse_payload(payload, parse_allocations))
        if isinstance(allocations, Error):
            return allocations
        units = load_payload(connection, 3, lambda payload: parse_payload(payload, parse_units))
        if isinstance(units, Error):
            return units
        modules = load_payload(
            connection, 4, lambda payload: decode_inventory(payload, parse_module_draft, restore_module)
        )
        if isinstance(modules, Error):
            return modules
        tags = load_payload(
            connection, 5, lambda payload: decode_inventory(payload, parse_tag_draft, restore_tag)
        )
        if isinstance(tags, Error):
            return tags
        outcome = command.execute(State(blueprints, allocations, units, modules, tags))
        if isinstance(outcome, Write):
            store_payload(connection, 1, [item.to_json() for item in outcome.blueprints])
            return outcome.response
        if isinstance(outcome, AllocationPlan):
            identifiers = tuple(uuid4() for _ in outcome.requirement_set_indices)
            now = datetime.now(timezone.utc).replace(microsecond=0)
            outcome = outcome.create(allocations, identifiers, now)
        if isinstance(outcome, WriteAllocations):
            if outcome.allocations != allocations:
                store_payload(connection, 2, [item.stored_fields() for item in outcome.allocations])
            return outcome.response
        if isinstance(outcome, WriteUnits):
            store_payload(connection, 3, [item.to_json() for item in outcome.units])
            return outcome.response
        if isinstance(outcome, WriteInventory):
            updated = outcome.state
            for key, previous, records in (
                (3, units, updated.units),
                (4, modules, updated.modules),
                (5, tags, updated.tags),
            ):
                if records != previous:
                    store_payload(connection, key, [record.to_json() for record in records])
            return outcome.response
        return outcome


def load_schema(connection: sqlite3.Connection) -> SchemaState | Error:
    table = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'forge_schema'"
    ).fetchone()
    if table is None:
        return UninitializedSchema()
    row = connection.execute("SELECT version FROM forge_schema WHERE id = 1").fetchone()
    if row is None:
        return UninitializedSchema()
    if not isinstance(row[0], int):
        return Error(ErrorKind.VALIDATION, "Stored schema version must be an integer")
    return StoredSchema(row[0])


def run_schema_command(directory: Path, command: SchemaAction) -> SchemaResponse | Error:
    database = directory / DATABASE_NAME
    if command.execute is initialize_schema:
        directory.mkdir(parents=True, exist_ok=True)
    elif not database.exists():
        return schema_not_initialized()

    with closing(sqlite3.connect(database, timeout=30)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        schema = load_schema(connection)
        if isinstance(schema, Error):
            return schema
        outcome = command.execute(schema)
        if isinstance(outcome, WriteSchema):
            connection.execute(CREATE_STATE_TABLE)
            connection.execute(
                "CREATE TABLE IF NOT EXISTS forge_schema ("
                "id INTEGER PRIMARY KEY CHECK (id = 1), version INTEGER NOT NULL)"
            )
            connection.execute(
                "INSERT OR REPLACE INTO forge_schema (id, version) VALUES (1, ?)", (outcome.schema.version,)
            )
            return outcome.response
        return outcome


def read_yaml(path: Path, parse: Callable[[object], Parsed | Error]) -> Parsed | Error:
    try:
        value = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError, yaml.YAMLError) as exc:
        return Error(ErrorKind.CONFIGURATION, f"Could not load {str(path)!r}: {exc}")
    return parse(value)


def load_configuration(options: Sequence[GlobalArgument]) -> Configuration | Error:
    config_path = global_value(options, GlobalOption.CONFIG)
    if config_path is None:
        return Configuration()
    config = read_yaml(Path(config_path), parse_configuration)
    if isinstance(config, Error):
        return config
    directory = global_value(options, GlobalOption.DATA_DIR)
    try:
        for name in config.enabled_plugins:
            if directory is None or Path(name).name != name or name in ("", ".."):
                return Error(ErrorKind.CONFIGURATION, f"Unregistered plugin: {name!r}")
            if not (Path(directory) / "plugins" / name).is_dir():
                return Error(ErrorKind.CONFIGURATION, f"Unregistered plugin: {name!r}")
    except (OSError, ValueError) as exc:
        return Error(ErrorKind.CONFIGURATION, f"Could not check plugin registration: {exc}")
    return config


def rules_format_from_extension(extension: str) -> RulesFileFormat:
    if extension in (".yaml", ".yml"):
        return RulesFileFormat.YAML
    if extension == ".json":
        return RulesFileFormat.JSON
    return RulesFileFormat.UNKNOWN


def inspect_rules_file(path: Path | None) -> RulesFileFormat:
    if path is None:
        return RulesFileFormat.UNCONFIGURED
    try:
        if not path.is_file():
            return RulesFileFormat.MISSING
        file_format = rules_format_from_extension(path.suffix)
        if file_format is not RulesFileFormat.UNKNOWN:
            return file_format
        contents = path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return RulesFileFormat.UNREADABLE
    return RulesFileFormat.JSON if contents.lstrip().startswith("{") else RulesFileFormat.UNKNOWN


def check_access(operation: ProtectedOperation, caller: Caller, rules_file: Path | None) -> Error | None:
    scope_error = authorize(operation, caller, ())
    if scope_error is not None or rules_file is None:
        return scope_error
    rules = read_yaml(rules_file, parse_rules)
    return rules if isinstance(rules, Error) else authorize(operation, caller, rules)


InvocationResult = Response | VersionDiscovery | Readiness | SchemaResponse | Error


def execute_invocation(
    invocation: NegotiatedArguments, options: Sequence[GlobalArgument], config: Configuration
) -> InvocationResult:
    missing = next(
        (option for option in options if option.option is not GlobalOption.DATA_DIR and option.value is None),
        None,
    )
    if missing is not None:
        return Error(ErrorKind.VALIDATION, f"{missing.option.value} requires a value")
    scope = global_value(options, GlobalOption.SCOPE)
    caller = parse_caller(Scope.PROJECT.value if scope is None else scope, global_value(options, GlobalOption.ROLE))
    if isinstance(caller, Error):
        return caller
    rules_override = global_value(options, GlobalOption.RULES_FILE)
    rules_file = config.rules_file if rules_override is None else Path(rules_override)
    try:
        args = parse_arguments(invocation.arguments, invocation.revision)
        operation = getattr(args, "protected_operation", None)
        if operation is not None:
            access_error = check_access(operation, caller, rules_file)
            if access_error is not None:
                return access_error
        command = args.read_command(args)
        if isinstance(command, (VersionDiscovery, Error)):
            return command
        if isinstance(command, CheckReadiness):
            return check_readiness(inspect_rules_file(rules_file))
        if isinstance(command, SchemaAction):
            return run_schema_command(args.data_dir, command)
        return run_command(args.data_dir, command)
    except (InvocationError, OSError, sqlite3.Error, UnicodeError) as exc:
        return Error(ErrorKind.VALIDATION, str(exc))


def error_json(error: Error) -> dict[str, str]:
    return {"error": error.kind.value, "detail": error.detail}


def response_json(result: InvocationResult, revision: Revision) -> dict:
    if isinstance(result, VersionDiscovery):
        return result.to_json()
    if isinstance(result, Error):
        fields = error_json(result)
    elif isinstance(result, (Allocation, ListedAllocations)):
        fields = result.response_fields(revision)
    else:
        fields = result.to_json()
    return {"revision": str(revision), **fields}


def main(argv: list[str]) -> int:
    if hasattr(sys, "set_int_max_str_digits"):
        sys.set_int_max_str_digits(0)
    tokens = tuple(scan_global_arguments(argv))
    options = tuple(token for token in tokens if isinstance(token, GlobalArgument))
    config = load_configuration(options)
    if isinstance(config, Error):
        print(json.dumps(error_json(config)))
        return 1
    invocation = negotiate_arguments(tokens)
    if isinstance(invocation, Error):
        result = invocation
        revision = MIN_REVISION
    else:
        result = execute_invocation(invocation, options, config)
        revision = invocation.revision
    print(json.dumps(response_json(result, revision)))
    failed = isinstance(result, Error) or isinstance(result, Readiness) and result.status is CheckResult.FAIL
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
