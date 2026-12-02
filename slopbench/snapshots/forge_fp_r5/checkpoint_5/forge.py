from __future__ import annotations

import argparse
import fcntl
import json
import os
import sys
import tempfile
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Callable, TypeVar, cast
from uuid import UUID, uuid4


class ErrorKind(str, Enum):
    VALIDATION = "validation_error"
    NOT_FOUND = "not_found"
    CONFLICT = "conflict"
    INVALID_OPERATION = "invalid_operation"
    INVALID_TRANSITION = "invalid_transition"
    DUPLICATE_ASSIGNMENT = "duplicate_assignment"


@dataclass(frozen=True)
class Error:
    kind: ErrorKind
    detail: str


def validation_error(detail: str) -> Error:
    return Error(ErrorKind.VALIDATION, detail)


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
class Get:
    identifier: str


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
class Allocation:
    uuid: UUID
    blueprint_name: str
    requirement_set_index: int
    binding_status: str
    assignment: Unassigned | Assigned
    created_at: datetime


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
class UnitFilter:
    field: str
    value: str


@dataclass(frozen=True)
class ListUnits:
    filters: tuple[UnitFilter, ...]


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


State = tuple[Blueprint, ...]
BlueprintOperation = Create | ListBlueprints | Get | Delete | DeleteNames
AllocationEdit = BindAllocations | DeleteAllocationsByAssignment | DeleteAllocationsByIds
AllocationOperation = CreateAllocations | ListAllocations | GetAllocation | AllocationEdit
UnitOperation = CreateUnit | ListUnits | GetUnit | TransitionUnit | ListCapabilities
Operation = BlueprintOperation | AllocationOperation | UnitOperation
Response = (
    Blueprint | State | Deleted | Allocation | Allocations | Accepted
    | Unit | Units | CreatedUnit | LedgerCapabilities | Error
)
Record = TypeVar("Record")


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


def parse_binding_request(raw: object) -> BindAllocations | Error:
    if not isinstance(raw, dict):
        return validation_error("Binding input must be a JSON object")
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
    return BindAllocations(Assigned(assignment_id), operations)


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
    return Allocation(uuid, name, index, status, assignment, created_at)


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


def parse_unit_filters(
    named: tuple[UnitFilter, ...], expressions: tuple[str, ...]
) -> ListUnits | Error:
    parts = tuple(expression.partition("=") for expression in expressions)
    malformed = tuple(field for field, separator, _ in parts if not separator)
    if malformed:
        return validation_error(
            f"--filter expressions must use key=value: {', '.join(map(repr, malformed))}"
        )
    return ListUnits(named + tuple(UnitFilter(field, value) for field, _, value in parts))


def get_unit(state: tuple[Unit, ...], identifier: str) -> Unit | Error:
    return next(
        (unit for unit in state if str(unit.uuid) == identifier),
        Error(ErrorKind.NOT_FOUND, f"Unit not found for identifier {identifier!r}"),
    )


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


def unit_matches(unit: Unit, filters: tuple[UnitFilter, ...]) -> bool:
    fields = {
        field: "null" if value is None else str(value)
        for field, value in unit_scalar_fields(unit).items()
    }
    return all(fields.get(predicate.field) == predicate.value for predicate in filters)


def list_units(state: tuple[Unit, ...], operation: ListUnits) -> Units:
    matching = (unit for unit in state if unit_matches(unit, operation.filters))
    return Units(tuple(sorted(matching, key=lambda unit: (
        unit.spec.host, unit.spec.category, unit.created_at, unit.uuid
    ))))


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
) -> Allocations:
    return Allocations(tuple(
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
        apply_binding(record, operations.get(str(record.uuid)), request.assignment)
        for record in state
    ), Accepted())


def apply_binding(
    record: Allocation, operation: BindingOperation | None, assignment: Assigned
) -> Allocation:
    match operation:
        case BindingOperation.ADD:
            return replace(record, binding_status="bound", assignment=assignment)
        case BindingOperation.REMOVE if record.binding_status != "unbound":
            return replace(record, binding_status="unbound", assignment=Unassigned())
        case _:
            return record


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


def lookup(state: State, identifier: str) -> Blueprint | Error:
    return next(
        (blueprint for blueprint in state if str(blueprint.uuid) == identifier),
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
            return tuple(sorted(state, key=sort_key))
        case Get(identifier):
            return lookup(state, identifier)
        case Delete(identifier):
            found = lookup(state, identifier)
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


def unit_fields(unit: Unit) -> dict[str, object]:
    return {**unit_scalar_fields(unit), "module_uuids": list(map(str, unit.module_uuids))}


def unit_json(unit: Unit) -> dict[str, object]:
    return {
        **unit_fields(unit),
        "capabilities": sorted(unit.spec.capabilities),
        "reserved_capacity": unit.reserved_capacity,
    }


def response_json(response: Response) -> dict[str, object] | list[dict[str, object]] | list[str]:
    match response:
        case Error(kind, detail):
            return {"error": kind.value, "detail": detail}
        case Deleted(count):
            return {"deleted": count}
        case Accepted():
            return {"status": "accepted"}
        case Blueprint():
            return blueprint_json(response)
        case Allocation():
            return allocation_json(response)
        case Allocations(records):
            return list(map(allocation_json, records))
        case CreatedUnit(unit):
            return unit_fields(unit)
        case Unit():
            return unit_json(response)
        case Units(records):
            return list(map(unit_json, records))
        case LedgerCapabilities(names):
            return sorted(names)
        case tuple():
            return list(map(blueprint_json, response))


class ArgumentError(Exception):
    pass


class JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ArgumentError(message)


def parse_arguments(arguments: list[str]) -> argparse.Namespace:
    parser = JsonArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--data-dir", type=Path)
    groups = parser.add_subparsers(dest="resource", required=True)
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
    bind = commands.add_parser("bind", add_help=False, allow_abbrev=False)
    delete = commands.add_parser("delete", add_help=False, allow_abbrev=False)
    for command in (bind, delete):
        command.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)
    targets = delete.add_mutually_exclusive_group(required=True)
    targets.add_argument("--assignment")
    targets.add_argument("--ids")

    unit = groups.add_parser("unit", add_help=False, allow_abbrev=False)
    commands = unit.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create", add_help=False, allow_abbrev=False)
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
    capabilities = commands.add_parser("capabilities", add_help=False, allow_abbrev=False)
    for command in (create, listing, get, activate, deactivate, capabilities):
        command.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)

    parsed = parser.parse_args(arguments)
    if parsed.data_dir is None:
        parser.error("the following arguments are required: --data-dir")
    return parsed


def read_operation(arguments: argparse.Namespace) -> Operation | Error:
    if arguments.resource == "allocation":
        return read_allocation_operation(arguments)
    if arguments.resource == "unit":
        return read_unit_operation(arguments)
    if arguments.resource == "ledger":
        return ListCapabilities()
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
            return Get(arguments.identifier)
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


def read_allocation_operation(arguments: argparse.Namespace) -> AllocationOperation | Error:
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
            return decoded if isinstance(decoded, Error) else parse_binding_request(decoded)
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
                UnitFilter(field, value)
                for field in ("category", "manufacturer", "host")
                for value in (getattr(arguments, field) or ())
            )
            return parse_unit_filters(named, tuple(arguments.filter or ()))
        case "get":
            return GetUnit(arguments.identifier)
        case "activate":
            return TransitionUnit(arguments.identifier, UnitStatus.ACTIVE)
        case "deactivate":
            return TransitionUnit(arguments.identifier, UnitStatus.INACTIVE)


def read_state(
    path: Path, parse: Callable[[bytes], tuple[Record, ...] | Error]
) -> tuple[Record, ...] | Error:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return ()
    return parse(raw)


def write_state(path: Path, state: State | Allocations | Units) -> None:
    payload = json.dumps(response_json(state))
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
) -> Allocations | Error:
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
    match operation:
        case CreateUnit():
            created_at = datetime.now(timezone.utc).replace(microsecond=0)
            (uuid,) = fresh_identifiers(1, frozenset(unit.uuid for unit in state))
            result = create_unit(state, operation, uuid, created_at)
            if isinstance(result, Error):
                return result
            write_state(path, Units((*state, result)))
            return CreatedUnit(result)
        case ListUnits():
            return list_units(state, operation)
        case GetUnit(identifier):
            return get_unit(state, identifier)
        case TransitionUnit():
            change = transition_unit(state, operation)
            if isinstance(change, Error):
                return change
            write_state(path, change.state)
            return change.unit
        case ListCapabilities():
            return list_capabilities(state)


def run(data_dir: Path, operation: Operation) -> Response:
    data_dir.mkdir(parents=True, exist_ok=True)
    with (data_dir / ".forge.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if isinstance(operation, AllocationOperation):
            return run_allocation(data_dir, operation)
        if isinstance(operation, UnitOperation):
            return run_unit(data_dir, operation)
        return run_blueprint(data_dir, operation)


def main(arguments: list[str]) -> int:
    if hasattr(sys, "set_int_max_str_digits"):
        sys.set_int_max_str_digits(0)
    try:
        parsed = parse_arguments(arguments)
        operation = read_operation(parsed)
        response = operation if isinstance(operation, Error) else run(parsed.data_dir, operation)
    except (ArgumentError, OSError, ValueError) as error:
        response = validation_error(str(error))
    print(json.dumps(response_json(response)))
    return int(isinstance(response, Error))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
