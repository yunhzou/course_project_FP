import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import sys
from uuid import uuid4


class ForgeError(Exception):
    def __init__(self, category, detail):
        super().__init__(detail)
        self.category = category
        self.detail = detail


class ArgumentParser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs, add_help=False, allow_abbrev=False)

    def error(self, message):
        raise ForgeError("validation_error", message)


def parse_arguments():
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
    bind.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)
    delete = commands.add_parser("delete")
    delete.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)
    target = delete.add_mutually_exclusive_group(required=True)
    target.add_argument("--assignment")
    target.add_argument("--ids")

    unit = resources.add_parser("unit")
    commands = unit.add_subparsers(dest="command", required=True)
    commands.add_parser("create")
    listing = commands.add_parser("list")
    listing.add_argument("--category", action="append", default=[])
    listing.add_argument("--manufacturer", action="append", default=[])
    listing.add_argument("--host", action="append", default=[])
    listing.add_argument("--filter", action="append", default=[])
    commands.add_parser("get").add_argument("uuid")
    commands.add_parser("activate").add_argument("uuid")
    commands.add_parser("deactivate").add_argument("uuid")

    ledger = resources.add_parser("ledger")
    commands = ledger.add_subparsers(dest="command", required=True)
    commands.add_parser("capabilities")

    args = parser.parse_args()
    if args.data_dir is None:
        parser.error("the following arguments are required: --data-dir")
    return args


def reject_json_constant(value):
    raise ValueError(f"Invalid JSON constant {value}")


def read_json_input():
    try:
        return json.load(sys.stdin.buffer, parse_constant=reject_json_constant)
    except (ValueError, RecursionError) as error:
        raise ForgeError("validation_error", f"Invalid JSON: {error}") from error


def read_blueprint():
    data = read_json_input()
    if not isinstance(data, dict):
        raise ForgeError("validation_error", "The blueprint must be a JSON object.")

    violations = []
    name = data.get("name")
    if not isinstance(name, str) or not name:
        violations.append("name must be a non-empty string")

    requirement_sets = data.get("requirement_sets")
    if not isinstance(requirement_sets, list) or not requirement_sets:
        violations.append("requirement_sets must be a non-empty array")
    else:
        for index, requirement in enumerate(requirement_sets):
            path = f"requirement_sets[{index}]"
            if not isinstance(requirement, dict):
                violations.append(f"{path} must be an object")
                continue

            unsupported = requirement.keys() - {
                "resource_type", "resource_count", "capabilities"
            }
            if unsupported:
                violations.append(
                    f"{path} contains unsupported keys: {json.dumps(sorted(unsupported))}"
                )
            if not isinstance(requirement.get("resource_type"), str):
                violations.append(f"{path}.resource_type must be a string")
            count = requirement.get("resource_count")
            if type(count) is not int or count < 1:
                violations.append(f"{path}.resource_count must be a positive integer")
            if "capabilities" in requirement:
                capabilities = requirement["capabilities"]
                if not isinstance(capabilities, list) or any(
                    not isinstance(capability, str) for capability in capabilities
                ):
                    violations.append(f"{path}.capabilities must be an array of strings")

    if violations:
        raise ForgeError("validation_error", ". ".join(violations) + ".")
    return name, requirement_sets


def utc_timestamp():
    created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return created_at.removesuffix("+00:00") + "Z"


def create_blueprint(database, name, requirement_sets):
    identifier = str(uuid4())
    created_at = utc_timestamp()
    result = database.execute(
        """
        INSERT INTO blueprints (uuid, name, requirement_sets, created_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(name) DO NOTHING
        """,
        (
            identifier,
            name.encode("utf-8", errors="surrogatepass"),
            json.dumps(requirement_sets),
            created_at,
        ),
    )
    if result.rowcount == 0:
        raise ForgeError("conflict", f"A blueprint named {name!r} already exists.")
    return {
        "uuid": identifier,
        "name": name,
        "requirement_sets": requirement_sets,
        "created_at": created_at,
    }


def blueprint_from_row(row):
    identifier, name, requirement_sets, created_at = row
    return {
        "uuid": identifier,
        "name": name.decode("utf-8", errors="surrogatepass"),
        "requirement_sets": json.loads(requirement_sets),
        "created_at": created_at,
    }


def list_blueprints(database):
    rows = database.execute(
        """
        SELECT uuid, name, requirement_sets, created_at
        FROM blueprints
        ORDER BY created_at, name, uuid
        """
    )
    return [blueprint_from_row(row) for row in rows]


def get_blueprint(database, identifier):
    row = database.execute(
        "SELECT uuid, name, requirement_sets, created_at FROM blueprints WHERE uuid = ?",
        (identifier,),
    ).fetchone()
    if row is None:
        raise ForgeError("not_found", f"No blueprint matches UUID {identifier!r}.")
    return blueprint_from_row(row)


def delete_blueprint(database, identifier):
    result = database.execute("DELETE FROM blueprints WHERE uuid = ?", (identifier,))
    if result.rowcount == 0:
        raise ForgeError("not_found", f"No blueprint matches UUID {identifier!r}.")
    return {"deleted": 1}


def delete_by_names(database, names):
    requested_names = names.split(",")
    deleted_by_name = {}
    for name in dict.fromkeys(requested_names):
        result = database.execute(
            "DELETE FROM blueprints WHERE name = ?",
            (name.encode("utf-8", errors="surrogatepass"),),
        )
        deleted_by_name[name] = result.rowcount

    unresolved = [name for name in requested_names if not deleted_by_name[name]]
    if unresolved:
        names_detail = json.dumps(unresolved, ensure_ascii=False)
        raise ForgeError("not_found", f"No blueprints match names {names_detail}.")
    return {"deleted": sum(deleted_by_name.values())}


def read_allocation_blueprint_name():
    data = read_json_input()
    if not isinstance(data, dict):
        raise ForgeError("validation_error", "The allocation must be a JSON object.")
    name = data.get("blueprint_name")
    if not isinstance(name, str) or not name:
        raise ForgeError("validation_error", "blueprint_name must be a non-empty string.")
    return name


def allocation_from_row(row):
    identifier, name, index, status, assignment_id, created_at = row
    return {
        "uuid": identifier,
        "blueprint_name": name.decode("utf-8", errors="surrogatepass"),
        "requirement_set_index": index,
        "binding_status": status,
        "assignment_id": assignment_id,
        "created_at": created_at,
    }


def create_allocations(database, name):
    database.execute("BEGIN IMMEDIATE")
    encoded_name = name.encode("utf-8", errors="surrogatepass")
    blueprint = database.execute(
        "SELECT requirement_sets FROM blueprints WHERE name = ?", (encoded_name,)
    ).fetchone()
    if blueprint is None:
        raise ForgeError("not_found", f"No blueprint matches name {name!r}.")

    created_at = utc_timestamp()
    rows = []
    for index, requirement in enumerate(json.loads(blueprint[0])):
        count = 2 if "category=TYPE_A" in requirement.get("capabilities", []) else 1
        for _ in range(count):
            rows.append((str(uuid4()), encoded_name, index, "unbound", None, created_at))

    database.executemany(
        """
        INSERT INTO allocations (
            uuid, blueprint_name, requirement_set_index, binding_status, assignment_id, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    return [allocation_from_row(row) for row in rows]


def list_allocations(database, assignment, status):
    query = """
        SELECT uuid, blueprint_name, requirement_set_index, binding_status, assignment_id, created_at
        FROM allocations
        WHERE 1 = 1
    """
    parameters = []
    for column, value in (("assignment_id", assignment), ("binding_status", status)):
        if value is not None:
            query += f" AND {column} = CAST(? AS TEXT)"
            parameters.append(value.encode("utf-8", errors="surrogatepass"))
    rows = database.execute(query + " ORDER BY created_at, uuid", parameters)
    return [allocation_from_row(row) for row in rows]


def get_allocation(database, identifier):
    if identifier.isascii():
        row = database.execute(
            """
            SELECT uuid, blueprint_name, requirement_set_index, binding_status, assignment_id, created_at
            FROM allocations WHERE uuid = ?
            """,
            (identifier,),
        ).fetchone()
        if row is not None:
            return allocation_from_row(row)
    raise ForgeError("not_found", f"No allocation matches UUID {identifier!r}.")


def read_allocation_binding():
    data = read_json_input()
    if not isinstance(data, dict):
        raise ForgeError("validation_error", "The binding must be a JSON object.")
    assignment_id = data.get("assignment_id")
    if not isinstance(assignment_id, str) or not assignment_id:
        raise ForgeError("validation_error", "assignment_id must be a non-empty string.")
    try:
        assignment_id.encode("utf-8")
    except UnicodeEncodeError as error:
        raise ForgeError("validation_error", "assignment_id must be valid UTF-8.") from error

    operations = data.get("allocations")
    if not isinstance(operations, dict) or not operations:
        raise ForgeError("validation_error", "allocations must be a non-empty object.")
    for identifier, operation in operations.items():
        if operation not in ("add", "remove"):
            raise ForgeError("invalid_operation", f"Invalid operation for allocation {identifier!r}.")
    return assignment_id, operations


def bind_allocations(database, assignment_id, operations):
    database.execute("BEGIN IMMEDIATE")
    for identifier in operations:
        get_allocation(database, identifier)

    additions = [(assignment_id, uuid) for uuid, operation in operations.items() if operation == "add"]
    if additions:
        existing = database.execute(
            "SELECT 1 FROM allocations WHERE assignment_id = ? AND binding_status = 'bound' LIMIT 1",
            (assignment_id,),
        ).fetchone()
        if existing is not None:
            raise ForgeError("duplicate_assignment", f"Assignment {assignment_id!r} already has bound allocations.")
        database.executemany(
            "UPDATE allocations SET binding_status = 'bound', assignment_id = ? WHERE uuid = ?",
            additions,
        )

    database.executemany(
        """
        UPDATE allocations SET binding_status = 'unbound', assignment_id = NULL
        WHERE uuid = ? AND binding_status <> 'unbound'
        """,
        ((uuid,) for uuid, operation in operations.items() if operation == "remove"),
    )
    return {"status": "accepted"}


def delete_allocations(database, assignment, ids):
    if assignment is not None:
        result = database.execute(
            "DELETE FROM allocations WHERE assignment_id = CAST(? AS TEXT)",
            (assignment.encode("utf-8", errors="surrogatepass"),),
        )
        return {"deleted": result.rowcount}

    identifiers = dict.fromkeys(ids.split(","))
    for identifier in identifiers:
        if not identifier or not identifier.isascii():
            raise ForgeError("not_found", f"No allocation matches UUID {identifier!r}.")
        result = database.execute("DELETE FROM allocations WHERE uuid = ?", (identifier,))
        if result.rowcount == 0:
            raise ForgeError("not_found", f"No allocation matches UUID {identifier!r}.")
    return {"deleted": len(identifiers)}


def read_unit():
    data = read_json_input()
    if not isinstance(data, dict):
        raise ForgeError("validation_error", "The unit must be a JSON object.")

    violations = []
    string_fields = ["category", "manufacturer", "host"]
    if "parent_uuid" in data:
        string_fields.append("parent_uuid")
    for field in string_fields:
        value = data.get(field)
        if not isinstance(value, str) or not value:
            violations.append(f"{field} must be a non-empty string")
    capacity = data.get("capacity")
    if type(capacity) is not int or capacity < 0:
        violations.append("capacity must be a non-negative integer")
    capabilities = data.get("capabilities", [])
    if not isinstance(capabilities, list) or any(
        not isinstance(capability, str) for capability in capabilities
    ):
        violations.append("capabilities must be an array of strings")
    for field in ("uuid", "status", "module_uuids", "created_at"):
        if field in data:
            violations.append(f"{field} is system-assigned")
    if violations:
        raise ForgeError("validation_error", ". ".join(violations) + ".")
    return (
        data["category"], data["manufacturer"], data["host"], capacity,
        data.get("parent_uuid"), sorted(set(capabilities)),
    )


def unit_from_row(row):
    (
        identifier, category, manufacturer, host, status, parent_uuid,
        module_uuids, capacity, created_at, capabilities,
    ) = row
    capacity = int(capacity)
    return {
        "uuid": identifier,
        "category": category.decode("utf-8", errors="surrogatepass"),
        "manufacturer": manufacturer.decode("utf-8", errors="surrogatepass"),
        "host": host.decode("utf-8", errors="surrogatepass"),
        "status": status,
        "parent_uuid": parent_uuid,
        "module_uuids": sorted(json.loads(module_uuids)),
        "capacity": capacity,
        "created_at": created_at,
        "capabilities": json.loads(capabilities),
        "reserved_capacity": capacity if status == "inactive" else 0,
    }


def get_unit(database, identifier):
    if identifier.isascii():
        row = database.execute(
            """
            SELECT uuid, category, manufacturer, host, status, parent_uuid,
                   module_uuids, capacity, created_at, capabilities
            FROM units WHERE uuid = ?
            """,
            (identifier,),
        ).fetchone()
        if row is not None:
            return unit_from_row(row)
    raise ForgeError("not_found", f"No unit matches UUID {identifier!r}.")


def create_unit(database, category, manufacturer, host, capacity, parent_uuid, capabilities):
    if parent_uuid is not None:
        get_unit(database, parent_uuid)

    row = (
        str(uuid4()),
        category.encode("utf-8", errors="surrogatepass"),
        manufacturer.encode("utf-8", errors="surrogatepass"),
        host.encode("utf-8", errors="surrogatepass"),
        "active",
        parent_uuid,
        "[]",
        str(capacity),
        utc_timestamp(),
        json.dumps(capabilities),
    )
    database.execute(
        """
        INSERT INTO units (
            uuid, category, manufacturer, host, status, parent_uuid,
            module_uuids, capacity, created_at, capabilities
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        row,
    )
    return unit_from_row(row)


def transition_unit(database, identifier, current_status, new_status):
    database.execute("BEGIN IMMEDIATE")
    unit = get_unit(database, identifier)
    if unit["status"] != current_status:
        raise ForgeError(
            "invalid_transition",
            f"Unit {identifier!r} cannot transition from {unit['status']!r} to {new_status!r}.",
        )
    database.execute("UPDATE units SET status = ? WHERE uuid = ?", (new_status, identifier))
    return get_unit(database, identifier)


def list_capabilities(database):
    rows = database.execute("SELECT capabilities FROM units WHERE status = 'active'")
    return sorted({capability for (capabilities,) in rows for capability in json.loads(capabilities)})


def read_unit_filters(args):
    filters = [
        (field, value)
        for field in ("category", "manufacturer", "host")
        for value in getattr(args, field)
    ]
    for expression in args.filter:
        field, separator, value = expression.partition("=")
        if not separator:
            raise ForgeError("validation_error", f"Invalid filter {expression!r}. Expected key=value.")
        filters.append((field, value))
    return filters


def unit_matches(unit, field, value):
    if field not in unit:
        return False
    actual = unit[field]
    if actual is None:
        return value == "null"
    if isinstance(actual, int):
        return str(actual) == value
    return actual == value


def list_units(database, filters):
    rows = database.execute(
        """
        SELECT uuid, category, manufacturer, host, status, parent_uuid,
               module_uuids, capacity, created_at, capabilities
        FROM units ORDER BY host, category, created_at, uuid
        """
    )
    units = map(unit_from_row, rows)
    return [unit for unit in units if all(unit_matches(unit, field, value) for field, value in filters)]


def prepare_units(database):
    database.execute("PRAGMA foreign_keys = ON")
    # Store capacity as decimal text so it can exceed SQLite's integer range.
    database.execute(
        """
        CREATE TABLE IF NOT EXISTS units (
            uuid TEXT PRIMARY KEY NOT NULL,
            category BLOB NOT NULL,
            manufacturer BLOB NOT NULL,
            host BLOB NOT NULL,
            status TEXT NOT NULL,
            parent_uuid TEXT REFERENCES units(uuid),
            module_uuids TEXT NOT NULL,
            capacity TEXT NOT NULL,
            created_at TEXT NOT NULL,
            capabilities TEXT NOT NULL DEFAULT '[]'
        )
        """
    )
    if "capabilities" not in {column[1] for column in database.execute("PRAGMA table_info(units)")}:
        # Recheck under a write lock in case another command migrated the table first.
        with database:
            database.execute("BEGIN IMMEDIATE")
            columns = {column[1] for column in database.execute("PRAGMA table_info(units)")}
            if "capabilities" not in columns:
                database.execute("ALTER TABLE units ADD COLUMN capabilities TEXT NOT NULL DEFAULT '[]'")


def run_unit(args, database):
    if args.command == "create":
        return create_unit(database, *read_unit())
    if args.command == "list":
        return list_units(database, read_unit_filters(args))
    if args.command == "activate":
        return transition_unit(database, args.uuid, "inactive", "active")
    if args.command == "deactivate":
        return transition_unit(database, args.uuid, "active", "inactive")
    return get_unit(database, args.uuid)


def run(args):
    if args.command == "create":
        if args.resource == "blueprint":
            name, requirement_sets = read_blueprint()
        elif args.resource == "allocation":
            name = read_allocation_blueprint_name()
    if args.command == "bind":
        assignment_id, operations = read_allocation_binding()
    args.data_dir.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(args.data_dir / "forge.sqlite3")) as database:
        if args.resource in ("unit", "ledger"):
            prepare_units(database)
            if args.resource == "ledger":
                return list_capabilities(database)
            with database:
                return run_unit(args, database)
        # UTF-8 bytes preserve the lexicographic order of names, including escaped surrogates.
        database.execute(
            """
            CREATE TABLE IF NOT EXISTS blueprints (
                uuid TEXT PRIMARY KEY NOT NULL,
                name BLOB UNIQUE NOT NULL,
                requirement_sets TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        with database:
            if args.resource == "allocation":
                database.execute(
                    """
                    CREATE TABLE IF NOT EXISTS allocations (
                        uuid TEXT PRIMARY KEY NOT NULL,
                        blueprint_name BLOB NOT NULL,
                        requirement_set_index INTEGER NOT NULL,
                        binding_status TEXT NOT NULL,
                        assignment_id TEXT,
                        created_at TEXT NOT NULL
                    )
                    """
                )
                if args.command == "create":
                    return create_allocations(database, name)
                if args.command == "list":
                    return list_allocations(database, args.assignment, args.status)
                if args.command == "bind":
                    return bind_allocations(database, assignment_id, operations)
                if args.command == "delete":
                    return delete_allocations(database, args.assignment, args.ids)
                return get_allocation(database, args.uuid)
            if args.command == "create":
                return create_blueprint(database, name, requirement_sets)
            if args.command == "list":
                return list_blueprints(database)
            if args.command == "delete" and args.names is not None:
                return delete_by_names(database, args.names)
            if not args.uuid.isascii():
                raise ForgeError("not_found", f"No blueprint matches UUID {args.uuid!r}.")
            if args.command == "get":
                return get_blueprint(database, args.uuid)
            return delete_blueprint(database, args.uuid)


def main():
    if hasattr(sys, "set_int_max_str_digits"):
        sys.set_int_max_str_digits(0)
    try:
        result = run(parse_arguments())
    except ForgeError as error:
        print(json.dumps({"error": error.category, "detail": error.detail}))
        return 1
    except (OSError, sqlite3.Error) as error:
        print(json.dumps({"error": "validation_error", "detail": str(error)}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
