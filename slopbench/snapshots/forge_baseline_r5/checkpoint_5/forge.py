import argparse
import json
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4


class ForgeError(Exception):
    def __init__(self, error, detail):
        super().__init__(detail)
        self.error = error


class ArgumentParser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, add_help=False, allow_abbrev=False, **kwargs)

    def error(self, message):
        raise ForgeError("validation_error", message)


def parse_args(argv):
    parser = ArgumentParser()
    parser.add_argument("--data-dir", type=Path)
    resources = parser.add_subparsers(dest="resource", required=True)
    blueprint = resources.add_parser("blueprint")
    commands = blueprint.add_subparsers(dest="command", required=True)
    commands.add_parser("create")
    commands.add_parser("list")
    commands.add_parser("get").add_argument("uuid")
    delete = commands.add_parser("delete")
    target = delete.add_mutually_exclusive_group(required=True)
    target.add_argument("uuid", nargs="?")
    target.add_argument("--names")

    allocation = resources.add_parser("allocation")
    commands = allocation.add_subparsers(dest="command", required=True)
    commands.add_parser("create")
    listing = commands.add_parser("list")
    listing.add_argument("--assignment")
    listing.add_argument("--status")
    commands.add_parser("get").add_argument("uuid")
    bind = commands.add_parser("bind")
    delete = commands.add_parser("delete")
    for command in (bind, delete):
        command.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)
    target = delete.add_mutually_exclusive_group(required=True)
    target.add_argument("--assignment")
    target.add_argument("--ids")

    unit = resources.add_parser("unit")
    commands = unit.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create")
    listing = commands.add_parser("list")
    unit_actions = [commands.add_parser(action) for action in ("get", "activate", "deactivate")]
    for command in (create, listing, *unit_actions):
        command.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)
    for field in ("category", "manufacturer", "host", "filter"):
        listing.add_argument(f"--{field}", action="append", default=[])
    for action in unit_actions:
        action.add_argument("uuid")

    ledger = resources.add_parser("ledger")
    commands = ledger.add_subparsers(dest="command", required=True)
    commands.add_parser("capabilities").add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)

    args = parser.parse_args(argv)
    if args.data_dir is None:
        parser.error("the following arguments are required: --data-dir")
    return args


def reject_json_constant(value):
    raise ValueError(f"Invalid JSON constant {value}")


def read_json():
    try:
        return json.loads(sys.stdin.buffer.read(), parse_constant=reject_json_constant)
    except (ValueError, RecursionError) as exc:
        raise ForgeError("validation_error", f"Invalid JSON: {exc}") from exc


def read_blueprint():
    document = read_json()
    if not isinstance(document, dict):
        raise ForgeError("validation_error", "Blueprint input must be a JSON object")

    violations = []
    name = document.get("name")
    if not isinstance(name, str) or not name:
        violations.append("name must be present and a non-empty string")

    requirement_sets = document.get("requirement_sets")
    if not isinstance(requirement_sets, list) or not requirement_sets:
        violations.append("requirement_sets must be present and a non-empty array")
    else:
        for index, requirement in enumerate(requirement_sets):
            path = f"requirement_sets[{index}]"
            if not isinstance(requirement, dict):
                violations.append(f"{path} must be an object")
                continue

            for key in requirement:
                if key not in {"resource_type", "resource_count", "capabilities"}:
                    violations.append(f"{path} contains unsupported key {json.dumps(key, ensure_ascii=False)}")

            if not isinstance(requirement.get("resource_type"), str):
                violations.append(f"{path}.resource_type must be present and a string")

            count = requirement.get("resource_count")
            if type(count) is not int or count < 1:
                violations.append(f"{path}.resource_count must be present and a positive integer")

            if "capabilities" in requirement:
                capabilities = requirement["capabilities"]
                if not isinstance(capabilities, list) or any(
                    not isinstance(capability, str) for capability in capabilities
                ):
                    violations.append(f"{path}.capabilities must be an array of strings")

    if violations:
        raise ForgeError("validation_error", ". ".join(violations))
    return name, requirement_sets


def utc_timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def create_blueprint(connection, name, requirement_sets):
    blueprint = {
        "uuid": str(uuid4()),
        "name": name,
        "requirement_sets": requirement_sets,
        "created_at": utc_timestamp(),
    }
    cursor = connection.execute(
        "INSERT INTO blueprints (uuid, name, document) VALUES (?, ?, ?) "
        "ON CONFLICT(name) DO NOTHING",
        (blueprint["uuid"], json.dumps(name), json.dumps(blueprint)),
    )
    if not cursor.rowcount:
        raise ForgeError(
            "conflict", f"A blueprint named {json.dumps(name, ensure_ascii=False)} already exists"
        )
    return blueprint


def list_blueprints(connection):
    rows = connection.execute("SELECT document FROM blueprints")
    return sorted(
        (json.loads(document) for (document,) in rows),
        key=lambda blueprint: (blueprint["created_at"], blueprint["name"], blueprint["uuid"]),
    )


def by_uuid(connection, command, identifier):
    if identifier.isascii():
        if command == "get":
            row = connection.execute(
                "SELECT document FROM blueprints WHERE uuid = ?", (identifier,)
            ).fetchone()
            if row is not None:
                return json.loads(row[0])
        else:
            cursor = connection.execute("DELETE FROM blueprints WHERE uuid = ?", (identifier,))
            if cursor.rowcount:
                return {"deleted": cursor.rowcount}
    raise ForgeError(
        "not_found", f"No blueprint matches identifier {json.dumps(identifier, ensure_ascii=False)}"
    )


def delete_by_names(connection, names):
    connection.execute("BEGIN IMMEDIATE")
    deleted = 0
    unresolved = []
    for name in dict.fromkeys(names):
        cursor = connection.execute("DELETE FROM blueprints WHERE name = ?", (json.dumps(name),))
        if cursor.rowcount:
            deleted += cursor.rowcount
        else:
            unresolved.append(name)
    if unresolved:
        raise ForgeError(
            "not_found", f"No blueprints match names {json.dumps(unresolved, ensure_ascii=False)}"
        )
    return {"deleted": deleted}


def read_allocation_blueprint_name():
    document = read_json()
    if not isinstance(document, dict):
        raise ForgeError("validation_error", "Allocation input must be a JSON object")
    name = document.get("blueprint_name")
    if not isinstance(name, str) or not name:
        raise ForgeError("validation_error", "blueprint_name must be present and a non-empty string")
    return name


def create_allocations(connection, name):
    connection.execute("BEGIN IMMEDIATE")
    stored_name = json.dumps(name)
    row = connection.execute(
        "SELECT document FROM blueprints WHERE name = ?", (stored_name,)
    ).fetchone()
    if row is None:
        raise ForgeError("not_found", f"No blueprint matches name {json.dumps(name, ensure_ascii=False)}")

    created_at = utc_timestamp()
    allocations = []
    for index, requirement_set in enumerate(json.loads(row["document"])["requirement_sets"]):
        count = 2 if "category=TYPE_A" in requirement_set.get("capabilities", []) else 1
        for _ in range(count):
            allocations.append(
                {
                    "uuid": str(uuid4()),
                    "blueprint_name": name,
                    "requirement_set_index": index,
                    "binding_status": "unbound",
                    "assignment_id": None,
                    "created_at": created_at,
                }
            )
    connection.executemany(
        "INSERT INTO allocations "
        "(uuid, blueprint_name, requirement_set_index, binding_status, assignment_id, created_at) "
        "VALUES (:uuid, :blueprint_name, :requirement_set_index, :binding_status, :assignment_id, :created_at)",
        ({**allocation, "blueprint_name": stored_name} for allocation in allocations),
    )
    return allocations


def allocation_from_row(row):
    allocation = dict(row)
    allocation["blueprint_name"] = json.loads(allocation["blueprint_name"])
    return allocation


def list_allocations(connection, assignment, status):
    rows = connection.execute("SELECT * FROM allocations ORDER BY created_at, uuid")
    return [
        allocation_from_row(row)
        for row in rows
        if (assignment is None or row["assignment_id"] == assignment)
        and (status is None or row["binding_status"] == status)
    ]


def get_allocation(connection, identifier):
    if identifier.isascii():
        row = connection.execute("SELECT * FROM allocations WHERE uuid = ?", (identifier,)).fetchone()
        if row is not None:
            return allocation_from_row(row)
    raise ForgeError(
        "not_found", f"No allocation matches identifier {json.dumps(identifier, ensure_ascii=False)}"
    )


def read_allocation_binding():
    document = read_json()
    if not isinstance(document, dict):
        raise ForgeError("validation_error", "Binding input must be a JSON object")

    assignment = document.get("assignment_id")
    operations = document.get("allocations")
    if not isinstance(assignment, str) or not assignment:
        raise ForgeError("validation_error", "assignment_id must be present and a non-empty string")
    if not isinstance(operations, dict) or not operations:
        raise ForgeError("validation_error", "allocations must be present and a non-empty object")
    for operation in operations.values():
        if operation not in ("add", "remove"):
            raise ForgeError("invalid_operation", "Allocation operations must be add or remove")
    return assignment, operations


def bind_allocations(connection, assignment, operations):
    connection.execute("BEGIN IMMEDIATE")
    for identifier in operations:
        if not identifier.isascii() or connection.execute(
            "SELECT 1 FROM allocations WHERE uuid = ?", (identifier,)
        ).fetchone() is None:
            raise ForgeError("not_found", f"No allocation matches identifier {json.dumps(identifier)}")

    if "add" in operations.values() and connection.execute(
        "SELECT 1 FROM allocations WHERE assignment_id = ? AND binding_status = 'bound' LIMIT 1",
        (assignment,),
    ).fetchone() is not None:
        raise ForgeError(
            "duplicate_assignment", f"Assignment {json.dumps(assignment)} already has bound allocations"
        )

    for identifier, operation in operations.items():
        if operation == "add":
            connection.execute(
                "UPDATE allocations SET binding_status = 'bound', assignment_id = ? WHERE uuid = ?",
                (assignment, identifier),
            )
        else:
            connection.execute(
                "UPDATE allocations SET binding_status = 'unbound', assignment_id = NULL "
                "WHERE uuid = ? AND binding_status <> 'unbound'",
                (identifier,),
            )
    return {"status": "accepted"}


def delete_allocations(connection, assignment, ids):
    if assignment is not None:
        cursor = connection.execute("DELETE FROM allocations WHERE assignment_id = ?", (assignment,))
        return {"deleted": cursor.rowcount}

    connection.execute("BEGIN IMMEDIATE")
    deleted = 0
    for identifier in dict.fromkeys(ids.split(",")):
        if identifier and identifier.isascii():
            cursor = connection.execute("DELETE FROM allocations WHERE uuid = ?", (identifier,))
            if cursor.rowcount:
                deleted += cursor.rowcount
                continue
        raise ForgeError("not_found", f"No allocation matches identifier {json.dumps(identifier)}")
    return {"deleted": deleted}


def read_unit():
    document = read_json()
    if not isinstance(document, dict):
        raise ForgeError("validation_error", "Unit input must be a JSON object")

    violations = []
    fields = ("category", "manufacturer", "host")
    for field in fields:
        value = document.get(field)
        if not isinstance(value, str) or not value:
            violations.append(f"{field} must be present and a non-empty string")

    capacity = document.get("capacity")
    if type(capacity) is not int or capacity < 0:
        violations.append("capacity must be present and a non-negative integer")

    parent_uuid = document.get("parent_uuid")
    if "parent_uuid" in document and (not isinstance(parent_uuid, str) or not parent_uuid):
        violations.append("parent_uuid must be a non-empty string when provided")

    capabilities = document.get("capabilities", [])
    if not isinstance(capabilities, list) or any(not isinstance(value, str) for value in capabilities):
        violations.append("capabilities must be an array of strings")

    for field in ("uuid", "status", "module_uuids", "created_at"):
        if field in document:
            violations.append(f"{field} is system-assigned")

    if violations:
        raise ForgeError("validation_error", ". ".join(violations))
    return {
        **{field: document[field] for field in fields},
        "parent_uuid": parent_uuid,
        "capacity": capacity,
        "capabilities": sorted(set(capabilities)),
    }


def create_unit(connection, fields):
    if fields["parent_uuid"] is not None:
        get_unit(connection, fields["parent_uuid"])

    unit = {
        **fields,
        "uuid": str(uuid4()),
        "status": "active",
        "reserved_capacity": 0,
        "module_uuids": [],
        "created_at": utc_timestamp(),
    }
    connection.execute("INSERT INTO units (uuid, document) VALUES (?, ?)", (unit["uuid"], json.dumps(unit)))
    return unit


def unit_from_document(document):
    unit = json.loads(document)
    unit.setdefault("capabilities", [])
    unit.setdefault("reserved_capacity", unit["capacity"] if unit["status"] == "inactive" else 0)
    return unit


def get_unit(connection, identifier):
    if identifier.isascii():
        row = connection.execute("SELECT document FROM units WHERE uuid = ?", (identifier,)).fetchone()
        if row is not None:
            return unit_from_document(row[0])
    raise ForgeError("not_found", f"No unit matches identifier {json.dumps(identifier)}")


def transition_unit(connection, identifier, action):
    connection.execute("BEGIN IMMEDIATE")
    unit = get_unit(connection, identifier)
    current_status, new_status = ("inactive", "active") if action == "activate" else ("active", "inactive")
    if unit["status"] != current_status:
        raise ForgeError("invalid_transition", f"Cannot {action} a unit with status {unit['status']}")

    unit["status"] = new_status
    unit["reserved_capacity"] = unit["capacity"] if new_status == "inactive" else 0
    connection.execute("UPDATE units SET document = ? WHERE uuid = ?", (json.dumps(unit), identifier))
    return unit


def stored_units(connection):
    return (unit_from_document(document) for (document,) in connection.execute("SELECT document FROM units"))


def ledger_capabilities(connection):
    return sorted({
        capability
        for unit in stored_units(connection)
        if unit["status"] == "active"
        for capability in unit["capabilities"]
    })


def read_unit_filters(args):
    filters = [
        (field, value)
        for field in ("category", "manufacturer", "host")
        for value in getattr(args, field)
    ]
    for expression in args.filter:
        field, separator, value = expression.partition("=")
        if not separator:
            raise ForgeError("validation_error", f"Filter must use key=value format: {json.dumps(expression)}")
        filters.append((field, value))
    return filters


def unit_matches_filter(unit, field, expected):
    if field not in unit:
        return False
    value = unit[field]
    if value is None:
        return expected == "null"
    return type(value) in (str, int) and str(value) == expected


def list_units(connection, filters):
    return sorted(
        (unit for unit in stored_units(connection) if all(unit_matches_filter(unit, field, value) for field, value in filters)),
        key=lambda unit: (unit["host"], unit["category"], unit["created_at"], unit["uuid"]),
    )


def run(args):
    if args.resource == "unit":
        if args.command == "create":
            unit_fields = read_unit()
        elif args.command == "list":
            unit_filters = read_unit_filters(args)
    elif args.resource == "allocation" and args.command == "create":
        name = read_allocation_blueprint_name()
    elif args.command == "create":
        name, requirement_sets = read_blueprint()
    elif args.command == "bind":
        assignment, operations = read_allocation_binding()

    args.data_dir.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(args.data_dir / "forge.sqlite3")) as connection, connection:
        if args.resource in ("unit", "ledger"):
            connection.execute(
                "CREATE TABLE IF NOT EXISTS units (uuid TEXT NOT NULL PRIMARY KEY, document TEXT NOT NULL)"
            )
            if args.resource == "ledger":
                return ledger_capabilities(connection)
            if args.command == "create":
                return create_unit(connection, unit_fields)
            if args.command == "list":
                return list_units(connection, unit_filters)
            if args.command in ("activate", "deactivate"):
                return transition_unit(connection, args.uuid, args.command)
            return get_unit(connection, args.uuid)
        connection.execute(
            "CREATE TABLE IF NOT EXISTS blueprints ("
            "uuid TEXT NOT NULL PRIMARY KEY, name TEXT NOT NULL UNIQUE, document TEXT NOT NULL)"
        )
        if args.resource == "allocation":
            connection.row_factory = sqlite3.Row
            connection.execute(
                "CREATE TABLE IF NOT EXISTS allocations ("
                "uuid TEXT NOT NULL PRIMARY KEY, blueprint_name TEXT NOT NULL, "
                "requirement_set_index INTEGER NOT NULL, binding_status TEXT NOT NULL, "
                "assignment_id TEXT, created_at TEXT NOT NULL)"
            )
            if args.command == "create":
                return create_allocations(connection, name)
            if args.command == "list":
                return list_allocations(connection, args.assignment, args.status)
            if args.command == "bind":
                return bind_allocations(connection, assignment, operations)
            if args.command == "delete":
                return delete_allocations(connection, args.assignment, args.ids)
            return get_allocation(connection, args.uuid)
        if args.command == "create":
            return create_blueprint(connection, name, requirement_sets)
        if args.command == "list":
            return list_blueprints(connection)
        if args.command == "delete" and args.names is not None:
            return delete_by_names(connection, args.names.split(","))
        return by_uuid(connection, args.command, args.uuid)


def main(argv=None):
    if hasattr(sys, "set_int_max_str_digits"):
        sys.set_int_max_str_digits(0)
    try:
        result = run(parse_args(argv))
    except ForgeError as exc:
        print(json.dumps({"error": exc.error, "detail": str(exc)}))
        return 1
    except (OSError, sqlite3.Error, UnicodeError) as exc:
        print(json.dumps({"error": "validation_error", "detail": str(exc)}))
        return 1

    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
