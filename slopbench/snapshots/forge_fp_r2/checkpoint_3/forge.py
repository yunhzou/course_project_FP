import json
import os
import sys
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum
from functools import partial
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Callable, Generic, Iterator, TypeVar
from uuid import UUID, uuid4

from fcntl import LOCK_EX, flock


class ErrorKind(str, Enum):
    VALIDATION = "validation_error"
    NOT_FOUND = "not_found"
    CONFLICT = "conflict"
    INVALID_OPERATION = "invalid_operation"
    DUPLICATE_ASSIGNMENT = "duplicate_assignment"


@dataclass(frozen=True)
class Error:
    kind: ErrorKind
    detail: str


T = TypeVar("T")


@dataclass(frozen=True)
class Ok(Generic[T]):
    value: T


Result = Ok[T] | Error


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
class Allocation:
    uuid: UUID
    blueprint_name: str
    requirement_set_index: int
    binding: Binding
    created_at: datetime


@dataclass(frozen=True)
class AllocationList:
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
class Create:
    pass


@dataclass(frozen=True)
class ListBlueprints:
    pass


@dataclass(frozen=True)
class Get:
    identifier: str


@dataclass(frozen=True)
class DeleteOne:
    identifier: str


@dataclass(frozen=True)
class DeleteNames:
    names: tuple[str, ...]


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
Command = BlueprintCommand | AllocationCommand


@dataclass(frozen=True)
class Invocation:
    data_dir: Path
    command: Command


@dataclass(frozen=True)
class Deleted:
    count: int


@dataclass(frozen=True)
class Accepted:
    pass


BlueprintPayload = Blueprint | Catalog | Deleted
Payload = BlueprintPayload | Allocation | AllocationList | Accepted


@dataclass(frozen=True)
class Change:
    catalog: Catalog
    payload: Blueprint | Deleted


@dataclass(frozen=True)
class AllocationChange(Generic[T]):
    records: tuple[Allocation, ...]
    payload: T


Operation = Callable[[Catalog], Result[BlueprintPayload | Change]]


def invalid(detail: str) -> Error:
    return Error(ErrorKind.VALIDATION, detail)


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
    if not isinstance(identifier, str) or not isinstance(created_at, str):
        return invalid(f"Stored {record}s require a UUID and a creation timestamp")
    invalid_metadata = invalid(f"Stored {record} has an invalid UUID or creation timestamp")
    try:
        parsed_uuid = UUID(identifier)
        parsed_time = datetime.strptime(created_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return invalid_metadata
    if parsed_uuid.version != 4 or str(parsed_uuid) != identifier or timestamp(parsed_time) != created_at:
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


def parse_bind_request(raw: object) -> Result[BindRequest]:
    if not isinstance(raw, dict):
        return invalid("Input must be a JSON object with assignment_id and allocations fields")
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
    return Ok(BindRequest(Assigned(assignment), parsed))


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
    assignment = Unassigned() if assignment_id is None else Assigned(assignment_id)
    metadata = parse_metadata(raw.get("uuid"), raw.get("created_at"), "allocation")
    if isinstance(metadata, Error):
        return metadata
    identifier, created_at = metadata.value
    binding = parse_stored_binding(status, assignment)
    return Ok(Allocation(identifier, request.value.blueprint_name, index, binding, created_at))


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


def get_blueprint(identifier: str, catalog: Catalog) -> Result[Blueprint]:
    blueprint = next((item for item in catalog if str(item.uuid) == identifier), None)
    if blueprint is None:
        return Error(ErrorKind.NOT_FOUND, f"Blueprint not found: {identifier!r}")
    return Ok(blueprint)


def remove_blueprints(catalog: Catalog, identifiers: frozenset[UUID]) -> Ok[Change]:
    remaining = tuple(item for item in catalog if item.uuid not in identifiers)
    return Ok(Change(remaining, Deleted(len(catalog) - len(remaining))))


def delete_one(identifier: str, catalog: Catalog) -> Result[Change]:
    blueprint = get_blueprint(identifier, catalog)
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
    updated = tuple(
        replace(item, binding=updates.get(allocation_reference(item), item.binding))
        for item in records
    )
    return Ok(AllocationChange(updated, Accepted()))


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


def response_json(response: Payload | Error) -> dict | list:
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
            return allocation_json(response)
        case AllocationList(records):
            return list(map(allocation_json, records))
        case tuple():
            return list(map(blueprint_json, response))


def parse_blueprint_command(arguments: list[str]) -> Result[BlueprintCommand]:
    match arguments:
        case ["blueprint", "create"]:
            return Ok(Create())
        case ["blueprint", "list"]:
            return Ok(ListBlueprints())
        case ["blueprint", "get", identifier] | ["blueprint", "get", "--", identifier]:
            return Ok(Get(identifier))
        case ["blueprint", "delete", "--names", names]:
            return Ok(DeleteNames(tuple(names.split(","))))
        case ["blueprint", "delete", option] if option.startswith("--names="):
            return Ok(DeleteNames(tuple(option.removeprefix("--names=").split(","))))
        case ["blueprint", "delete", identifier] if identifier != "--names":
            return Ok(DeleteOne(identifier))
        case ["blueprint", "delete", "--", identifier]:
            return Ok(DeleteOne(identifier))
        case _:
            return invalid("Expected blueprint create, list, get <uuid>, delete <uuid>, or delete --names <names>")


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


def parse_command(arguments: list[str]) -> Result[Command]:
    if arguments and arguments[0] == "allocation":
        return parse_allocation_command(arguments)
    return parse_blueprint_command(arguments)


def parse_arguments(arguments: list[str]) -> Result[Invocation]:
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
            return invalid("--data-dir <path> is required")
    command = parse_command(command_args)
    if isinstance(command, Error):
        return command
    return Ok(Invocation(Path(directory), command.value))


def read_input(parse_input: Callable[[object], Result[T]]) -> Result[T]:
    decoded = decode_json(sys.stdin.read())
    if isinstance(decoded, Error):
        return decoded
    return parse_input(decoded.value)


def prepare_operation(command: BlueprintCommand) -> Result[Operation]:
    match command:
        case Create():
            blueprint_input = read_input(parse_blueprint_input)
            if isinstance(blueprint_input, Error):
                return blueprint_input
            now = datetime.now(timezone.utc).replace(microsecond=0)
            return Ok(partial(create_blueprint, Blueprint(blueprint_input.value, uuid4(), now)))
        case ListBlueprints():
            return Ok(list_blueprints)
        case Get(identifier):
            return Ok(partial(get_blueprint, identifier))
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
    contents = json.dumps(list(map(to_json, records)))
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


def run_blueprint(directory: Path, command: BlueprintCommand) -> Result[BlueprintPayload]:
    operation = prepare_operation(command)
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


def run_allocation_create(directory: Path) -> Result[AllocationList]:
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
        write_records(path, records.value + created, allocation_json)
        return Ok(AllocationList(created))


def with_allocation_records(
    directory: Path, operation: Callable[[tuple[Allocation, ...]], Result[T]]
) -> Result[T]:
    with locked_directory(directory):
        records = read_records(directory / "allocations.json", "allocations", parse_stored_allocation)
        if isinstance(records, Error):
            return records
        return operation(records.value)


def run_allocation_change(
    directory: Path, operation: Callable[[tuple[Allocation, ...]], Result[AllocationChange[T]]]
) -> Result[T]:
    def apply_change(records: tuple[Allocation, ...]) -> Result[T]:
        result = operation(records)
        if isinstance(result, Error):
            return result
        change = result.value
        if change.records != records:
            write_records(directory / "allocations.json", change.records, allocation_json)
        return Ok(change.payload)

    return with_allocation_records(directory, apply_change)


def run(invocation: Invocation) -> Result[Payload]:
    directory, command = invocation.data_dir, invocation.command
    match command:
        case CreateAllocations():
            return run_allocation_create(directory)
        case ListAllocations(filters):
            return with_allocation_records(directory, partial(list_allocations, filters))
        case GetAllocation(identifier):
            return with_allocation_records(directory, partial(get_allocation, identifier))
        case BindAllocations():
            request = read_input(parse_bind_request)
            if isinstance(request, Error):
                return request
            return run_allocation_change(directory, partial(bind_allocations, request.value))
        case DeleteAllocationAssignment(assignment):
            return run_allocation_change(directory, partial(remove_allocations, MatchAssignment(assignment).matches))
        case DeleteAllocationIds():
            return run_allocation_change(directory, partial(delete_allocation_ids, command))
        case _:
            return run_blueprint(directory, command)


def main(arguments: list[str]) -> int:
    if hasattr(sys, "set_int_max_str_digits"):
        sys.set_int_max_str_digits(0)
    invocation = parse_arguments(arguments)
    try:
        result = invocation if isinstance(invocation, Error) else run(invocation.value)
    except (OSError, UnicodeError, ValueError) as error:
        result = invalid(str(error))
    if isinstance(result, Error):
        print(json.dumps(response_json(result)))
        return 1
    print(json.dumps(response_json(result.value)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
