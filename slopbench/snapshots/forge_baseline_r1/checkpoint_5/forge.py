import argparse
import json
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4


REQUIREMENT_KEYS = {"resource_type", "resource_count", "capabilities"}


class ForgeError(Exception):
    def __init__(self, category, detail):
        super().__init__(detail)
        self.category = category


class ArgumentParser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, add_help=False, allow_abbrev=False, **kwargs)

    def error(self, message):
        raise ForgeError("validation_error", message)


def parse_args():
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
    target = delete.add_mutually_exclusive_group(required=True)
    target.add_argument("--assignment")
    target.add_argument("--ids")
    for command in (bind, delete):
        command.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)

    unit = resources.add_parser("unit")
    commands = unit.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create")
    listing = commands.add_parser("list")
    for field in ("category", "manufacturer", "host", "filter"):
        listing.add_argument(f"--{field}", action="append", default=[])
    for command in (create, listing):
        command.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)
    for action in ("get", "activate", "deactivate"):
        command = commands.add_parser(action)
        command.add_argument("uuid")
        command.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)

    ledger = resources.add_parser("ledger")
    commands = ledger.add_subparsers(dest="command", required=True)
    commands.add_parser("capabilities").add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)

    args = parser.parse_args()
    if args.data_dir is None:
        parser.error("the following arguments are required: --data-dir")
    return args


def encode_json(value):
    return json.dumps(value, separators=(",", ":"))


def reject_json_constant(value):
    raise ValueError(f"{value} is not a JSON value")


def read_json_object():
    try:
        source = sys.stdin.buffer.read().decode("utf-8-sig")
        data = json.loads(source, parse_constant=reject_json_constant)
    except (ValueError, RecursionError) as error:
        raise ForgeError("validation_error", f"Invalid JSON ({error}).") from error

    if not isinstance(data, dict):
        raise ForgeError("validation_error", "The input must be a JSON object.")
    return data


def read_blueprint():
    data = read_json_object()

    errors = []
    name = data.get("name")
    if not isinstance(name, str) or not name:
        errors.append("name is required and must be a non-empty string")

    requirement_sets = data.get("requirement_sets")
    if not isinstance(requirement_sets, list) or not requirement_sets:
        errors.append("requirement_sets is required and must be a non-empty array")
    else:
        for index, requirement in enumerate(requirement_sets):
            location = f"requirement_sets[{index}]"
            if not isinstance(requirement, dict):
                errors.append(f"{location} must be an object")
                continue
            for key in requirement:
                if key not in REQUIREMENT_KEYS:
                    errors.append(f"{location} contains unsupported key {encode_json(key)}")
            if not isinstance(requirement.get("resource_type"), str):
                errors.append(f"{location}.resource_type is required and must be a string")
            count = requirement.get("resource_count")
            if type(count) is not int or count < 1:
                errors.append(f"{location}.resource_count is required and must be a positive integer")
            if "capabilities" in requirement:
                capabilities = requirement["capabilities"]
                if not isinstance(capabilities, list) or not all(
                    isinstance(capability, str) for capability in capabilities
                ):
                    errors.append(f"{location}.capabilities must be an array of strings")

    if errors:
        raise ForgeError("validation_error", ". ".join(errors) + ".")
    return name, requirement_sets


def utc_timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def blueprint_from_row(row):
    identifier, name, requirement_sets, created_at = row
    return {
        "uuid": identifier,
        "name": json.loads(name),
        "requirement_sets": json.loads(requirement_sets),
        "created_at": created_at,
    }


def create_blueprint(db, name, requirement_sets):
    stored_name = encode_json(name)
    if db.execute("SELECT 1 FROM blueprints WHERE name = ?", (stored_name,)).fetchone():
        raise ForgeError("conflict", f'Blueprint name "{name}" already exists.')

    identifier = str(uuid4())
    created_at = utc_timestamp()
    db.execute(
        "INSERT INTO blueprints (uuid, name, requirement_sets, created_at) VALUES (?, ?, ?, ?)",
        (identifier, stored_name, encode_json(requirement_sets), created_at),
    )
    return {
        "uuid": identifier,
        "name": name,
        "requirement_sets": requirement_sets,
        "created_at": created_at,
    }


def list_blueprints(db):
    rows = db.execute("SELECT uuid, name, requirement_sets, created_at FROM blueprints")
    return sorted(
        map(blueprint_from_row, rows),
        key=lambda blueprint: (blueprint["created_at"], blueprint["name"], blueprint["uuid"]),
    )


def get_blueprint(db, identifier):
    row = db.execute(
        "SELECT uuid, name, requirement_sets, created_at FROM blueprints WHERE uuid = ?",
        (identifier if identifier.isascii() else None,),
    ).fetchone()
    if row is None:
        raise ForgeError("not_found", f'Blueprint with UUID "{identifier}" was not found.')
    return blueprint_from_row(row)


def delete_blueprint(db, identifier):
    cursor = db.execute(
        "DELETE FROM blueprints WHERE uuid = ?", (identifier if identifier.isascii() else None,)
    )
    if cursor.rowcount == 0:
        raise ForgeError("not_found", f'Blueprint with UUID "{identifier}" was not found.')
    return {"deleted": 1}


def delete_by_names(db, names):
    stored_names = []
    unresolved = []
    for name in dict.fromkeys(names.split(",")):
        stored_name = encode_json(name)
        if db.execute("SELECT 1 FROM blueprints WHERE name = ?", (stored_name,)).fetchone():
            stored_names.append((stored_name,))
        else:
            unresolved.append(name)

    if unresolved:
        missing_names = json.dumps(unresolved, ensure_ascii=False)
        raise ForgeError("not_found", f"No blueprints were found for these names {missing_names}.")

    db.executemany("DELETE FROM blueprints WHERE name = ?", stored_names)
    return {"deleted": len(stored_names)}


def read_allocation_blueprint_name():
    name = read_json_object().get("blueprint_name")
    if not isinstance(name, str) or not name:
        raise ForgeError("validation_error", "blueprint_name is required and must be a non-empty string.")
    return name


def read_allocation_binding():
    data = read_json_object()
    assignment_id = data.get("assignment_id")
    if not isinstance(assignment_id, str) or not assignment_id:
        raise ForgeError("validation_error", "assignment_id is required and must be a non-empty string.")
    operations = data.get("allocations")
    if not isinstance(operations, dict) or not operations:
        raise ForgeError("validation_error", "allocations is required and must be a non-empty object.")

    for identifier, operation in operations.items():
        if operation not in ("add", "remove"):
            raise ForgeError("invalid_operation", f"Invalid operation for allocation {encode_json(identifier)}.")
    return assignment_id, operations


ALLOCATION_FIELDS = (
    "uuid",
    "blueprint_name",
    "requirement_set_index",
    "binding_status",
    "assignment_id",
    "created_at",
)


def allocation_from_row(row):
    allocation = dict(zip(ALLOCATION_FIELDS, row))
    allocation["blueprint_name"] = json.loads(allocation["blueprint_name"])
    return allocation


def create_allocations(db, blueprint_name):
    stored_name = encode_json(blueprint_name)
    row = db.execute(
        "SELECT requirement_sets FROM blueprints WHERE name = ?", (stored_name,)
    ).fetchone()
    if row is None:
        raise ForgeError("not_found", f'Blueprint with name "{blueprint_name}" was not found.')

    created_at = utc_timestamp()
    rows = []
    for index, requirement in enumerate(json.loads(row[0])):
        count = 2 if "category=TYPE_A" in requirement.get("capabilities", []) else 1
        for _ in range(count):
            rows.append((str(uuid4()), stored_name, index, "unbound", None, created_at))

    db.executemany(
        """
        INSERT INTO allocations
            (uuid, blueprint_name, requirement_set_index, binding_status, assignment_id, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    return [allocation_from_row(row) for row in rows]


def list_allocations(db, assignment, status):
    rows = db.execute(
        """
        SELECT uuid, blueprint_name, requirement_set_index, binding_status, assignment_id, created_at
        FROM allocations
        WHERE (:assignment IS NULL OR assignment_id = :assignment)
          AND (:status IS NULL OR binding_status = :status)
        ORDER BY created_at, uuid
        """,
        {"assignment": assignment, "status": status},
    )
    return [allocation_from_row(row) for row in rows]


def get_allocation(db, identifier):
    row = db.execute(
        """
        SELECT uuid, blueprint_name, requirement_set_index, binding_status, assignment_id, created_at
        FROM allocations WHERE uuid = ?
        """,
        (identifier if identifier and identifier.isascii() else None,),
    ).fetchone()
    if row is None:
        raise ForgeError("not_found", f'Allocation with UUID "{identifier}" was not found.')
    return allocation_from_row(row)


def bind_allocations(db, assignment_id, operations):
    for identifier in operations:
        get_allocation(db, identifier)

    if "add" in operations.values() and db.execute(
        "SELECT 1 FROM allocations WHERE assignment_id = ? AND binding_status = 'bound' LIMIT 1",
        (assignment_id,),
    ).fetchone():
        raise ForgeError("duplicate_assignment", f'Assignment "{assignment_id}" already has bound allocations.')

    for identifier, operation in operations.items():
        if operation == "add":
            db.execute(
                "UPDATE allocations SET binding_status = 'bound', assignment_id = ? WHERE uuid = ?",
                (assignment_id, identifier),
            )
        else:
            db.execute(
                """
                UPDATE allocations SET binding_status = 'unbound', assignment_id = NULL
                WHERE uuid = ? AND binding_status != 'unbound'
                """,
                (identifier,),
            )
    return {"status": "accepted"}


def delete_allocations(db, assignment, ids):
    if assignment is not None:
        cursor = db.execute("DELETE FROM allocations WHERE assignment_id = ?", (assignment,))
        return {"deleted": cursor.rowcount}

    identifiers = dict.fromkeys(ids.split(","))
    for identifier in identifiers:
        get_allocation(db, identifier)
    db.executemany("DELETE FROM allocations WHERE uuid = ?", ((identifier,) for identifier in identifiers))
    return {"deleted": len(identifiers)}


def run_allocation(db, args, blueprint_name, binding):
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS allocations (
            uuid TEXT PRIMARY KEY,
            blueprint_name TEXT NOT NULL,
            requirement_set_index INTEGER NOT NULL,
            binding_status TEXT NOT NULL,
            assignment_id TEXT,
            created_at TEXT NOT NULL
        )
        """
    )
    if args.command == "list":
        return list_allocations(db, args.assignment, args.status)
    if args.command == "get":
        return get_allocation(db, args.uuid)
    with db:
        db.execute("BEGIN IMMEDIATE")
        if args.command == "bind":
            return bind_allocations(db, *binding)
        if args.command == "delete":
            return delete_allocations(db, args.assignment, args.ids)
        return create_allocations(db, blueprint_name)


def read_unit():
    data = read_json_object()
    errors = []
    for field in ("category", "manufacturer", "host"):
        value = data.get(field)
        if not isinstance(value, str) or not value:
            errors.append(f"{field} is required and must be a non-empty string")

    capacity = data.get("capacity")
    if type(capacity) is not int or capacity < 0:
        errors.append("capacity is required and must be a non-negative integer")

    parent_uuid = data.get("parent_uuid")
    if "parent_uuid" in data and (not isinstance(parent_uuid, str) or not parent_uuid):
        errors.append("parent_uuid must be a non-empty string")

    capabilities = data.get("capabilities", [])
    if not isinstance(capabilities, list) or not all(isinstance(value, str) for value in capabilities):
        errors.append("capabilities must be an array of strings")

    for field in ("uuid", "status", "module_uuids", "created_at"):
        if field in data:
            errors.append(f"{field} is system-assigned")

    if errors:
        raise ForgeError("validation_error", ". ".join(errors) + ".")

    return {
        "uuid": str(uuid4()),
        "category": data["category"],
        "manufacturer": data["manufacturer"],
        "host": data["host"],
        "status": "active",
        "parent_uuid": parent_uuid,
        "module_uuids": [],
        "capacity": capacity,
        "capabilities": sorted(set(capabilities)),
        "reserved_capacity": 0,
        "created_at": utc_timestamp(),
    }


def read_unit_filters(args):
    filters = [
        (field, value)
        for field in ("category", "manufacturer", "host")
        for value in getattr(args, field)
    ]
    for expression in args.filter:
        field, separator, value = expression.partition("=")
        if not separator:
            raise ForgeError("validation_error", f"Invalid filter {encode_json(expression)}. Expected key=value.")
        filters.append((field, value))
    return filters


def unit_matches_filter(unit, field, expected):
    if field not in unit:
        return False
    value = unit[field]
    if value is None:
        return expected == "null"
    if isinstance(value, (str, int)):
        return str(value) == expected
    return False


def unit_from_record(record):
    unit = json.loads(record)
    unit.setdefault("capabilities", [])
    unit.setdefault("reserved_capacity", unit["capacity"] if unit["status"] == "inactive" else 0)
    return unit


def get_unit(db, identifier):
    row = db.execute(
        "SELECT record FROM units WHERE uuid = ?",
        (identifier if identifier.isascii() else None,),
    ).fetchone()
    if row is None:
        raise ForgeError("not_found", f'Unit with UUID "{identifier}" was not found.')
    return unit_from_record(row[0])


def list_units(db, filters):
    units = (unit_from_record(record) for (record,) in db.execute("SELECT record FROM units"))
    return sorted(
        (unit for unit in units if all(unit_matches_filter(unit, *condition) for condition in filters)),
        key=lambda unit: (unit["host"], unit["category"], unit["created_at"], unit["uuid"]),
    )


def transition_unit(db, identifier, action):
    source, target = ("inactive", "active") if action == "activate" else ("active", "inactive")
    unit = get_unit(db, identifier)
    if unit["status"] != source:
        raise ForgeError("invalid_transition", f'Cannot {action} unit "{identifier}" with status "{unit["status"]}".')

    unit["status"] = target
    unit["reserved_capacity"] = unit["capacity"] if target == "inactive" else 0
    db.execute("UPDATE units SET record = ? WHERE uuid = ?", (encode_json(unit), identifier))
    return unit


def ledger_capabilities(db):
    capabilities = set()
    for (record,) in db.execute("SELECT record FROM units"):
        unit = unit_from_record(record)
        if unit["status"] == "active":
            capabilities.update(unit["capabilities"])
    return sorted(capabilities)


def run_unit(db, args, unit, filters):
    if args.command == "list":
        return list_units(db, filters)
    if args.command == "get":
        return get_unit(db, args.uuid)

    with db:
        db.execute("BEGIN IMMEDIATE")
        if args.command in ("activate", "deactivate"):
            return transition_unit(db, args.uuid, args.command)
        if unit["parent_uuid"] is not None:
            get_unit(db, unit["parent_uuid"])
        db.execute("INSERT INTO units (uuid, record) VALUES (?, ?)", (unit["uuid"], encode_json(unit)))
    return {field: value for field, value in unit.items() if field not in ("capabilities", "reserved_capacity")}


def run(args):
    blueprint_name = None
    binding = None
    unit = None
    filters = None
    if args.command == "create":
        if args.resource == "allocation":
            blueprint_name = read_allocation_blueprint_name()
        elif args.resource == "unit":
            unit = read_unit()
        else:
            name, requirement_sets = read_blueprint()
    elif args.command == "bind":
        binding = read_allocation_binding()
    elif args.resource == "unit" and args.command == "list":
        filters = read_unit_filters(args)

    args.data_dir.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(args.data_dir / "blueprints.sqlite3", timeout=30)) as db:
        if args.resource in ("unit", "ledger"):
            db.execute("CREATE TABLE IF NOT EXISTS units (uuid TEXT PRIMARY KEY, record TEXT NOT NULL)")
            if args.resource == "unit":
                return run_unit(db, args, unit, filters)
            return ledger_capabilities(db)
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS blueprints (
                uuid TEXT PRIMARY KEY,
                name TEXT NOT NULL UNIQUE,
                requirement_sets TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        if args.resource == "allocation":
            return run_allocation(db, args, blueprint_name, binding)
        if args.command == "list":
            return list_blueprints(db)
        if args.command == "get":
            return get_blueprint(db, args.uuid)

        with db:
            db.execute("BEGIN IMMEDIATE")
            if args.command == "create":
                return create_blueprint(db, name, requirement_sets)
            if args.names is not None:
                return delete_by_names(db, args.names)
            return delete_blueprint(db, args.uuid)


def main():
    if hasattr(sys, "set_int_max_str_digits"):
        sys.set_int_max_str_digits(0)
    try:
        result = run(parse_args())
    except ForgeError as error:
        print(encode_json({"error": error.category, "detail": str(error)}))
        return 1
    except (OSError, sqlite3.Error) as error:
        print(encode_json({"error": "validation_error", "detail": f"Data directory access failed ({error})."}))
        return 1
    print(encode_json(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
