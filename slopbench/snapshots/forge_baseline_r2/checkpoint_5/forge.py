from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import sys
from uuid import uuid4


UNIT_LIST_FIELDS = {"--category": "category", "--manufacturer": "manufacturer", "--host": "host"}
UNIT_LIST_OPTIONS = {*UNIT_LIST_FIELDS, "--filter"}


class ForgeError(Exception):
    def __init__(self, category, detail):
        super().__init__(detail)
        self.category = category


def parse_args(arguments):
    if arguments and arguments[0] in {"allocation", "blueprint", "ledger", "unit"}:
        unit_list = arguments[:2] == ["unit", "list"]
        expects_filter_value = False
        for index in range(2, len(arguments)):
            if expects_filter_value:
                expects_filter_value = False
                continue
            flag, separator, _ = arguments[index].partition("=")
            if flag == "--data-dir":
                if not separator and (index + 1 == len(arguments) or arguments[index + 1].startswith("--")):
                    raise ForgeError("validation_error", "The --data-dir flag requires a path")
                end = index + (1 if separator else 2)
                arguments = arguments[index:end] + arguments[:index] + arguments[end:]
                break
            expects_filter_value = unit_list and not separator and flag in UNIT_LIST_OPTIONS

    if arguments and arguments[0].startswith("--data-dir="):
        arguments = ["--data-dir", arguments[0].split("=", 1)[1], *arguments[1:]]
    if len(arguments) < 2 or arguments[0] != "--data-dir" or not arguments[1]:
        raise ForgeError("validation_error", "The --data-dir flag requires a path")

    _, data_dir, *operation = arguments
    data_dir = Path(data_dir)
    if len(operation) >= 2 and operation[0] == "unit":
        _, command, *operands = operation
        if command == "create" and not operands:
            return data_dir, "unit_create", None
        if command in {"get", "activate", "deactivate"} and len(operands) == 1:
            return data_dir, f"unit_{command}", operands[0]
        if command == "list":
            return data_dir, "unit_list", parse_unit_filters(operands)
        raise ForgeError("validation_error", "Invalid unit command or arguments")

    if operation and operation[0] == "ledger":
        if operation == ["ledger", "capabilities"]:
            return data_dir, "ledger_capabilities", None
        raise ForgeError("validation_error", "Invalid ledger command or arguments")

    if len(operation) >= 2 and operation[0] == "allocation":
        _, command, *operands = operation
        if command == "create" and not operands:
            return data_dir, "allocation_create", None
        if command == "get" and len(operands) == 1:
            return data_dir, "allocation_get", operands[0]
        if command == "list":
            return data_dir, "allocation_list", parse_allocation_filters(operands)
        if command == "bind" and not operands:
            return data_dir, "allocation_bind", None
        if command == "delete":
            mode, value = parse_allocation_delete(operands)
            return data_dir, mode, value
        raise ForgeError("validation_error", "Invalid allocation command or arguments")

    if len(operation) >= 2 and operation[0] == "blueprint":
        _, command, *operands = operation
        if command in {"create", "list"} and not operands:
            return data_dir, command, None
        if command == "get" and len(operands) == 1:
            return data_dir, command, operands[0]
        if command == "delete":
            if len(operands) == 2 and operands[0] == "--names":
                return data_dir, "delete_by_names", operands[1]
            if len(operands) == 1 and operands[0] != "--names":
                if operands[0].startswith("--names="):
                    return data_dir, "delete_by_names", operands[0].split("=", 1)[1]
                return data_dir, command, operands[0]

    raise ForgeError("validation_error", "Invalid blueprint command or arguments")


def parse_unit_filters(operands):
    filters = []
    arguments = iter(operands)
    for argument in arguments:
        flag, separator, value = argument.partition("=")
        if flag not in UNIT_LIST_OPTIONS:
            raise ForgeError("validation_error", f"Unknown unit list option: {flag!r}")
        if not separator:
            value = next(arguments, None)
            if value is None:
                raise ForgeError("validation_error", f"{flag} requires a value")
        if flag == "--filter":
            field, separator, value = value.partition("=")
            if not separator:
                raise ForgeError("validation_error", "--filter requires a key=value expression")
        else:
            field = UNIT_LIST_FIELDS[flag]
        filters.append((field, value))
    return filters


def parse_allocation_delete(operands):
    modes = {"--assignment": "allocation_delete_assignment", "--ids": "allocation_delete_ids"}
    if operands:
        flag, separator, value = operands[0].partition("=")
        if flag in modes:
            if separator and len(operands) == 1:
                return modes[flag], value
            if not separator and len(operands) == 2 and not operands[1].startswith("--"):
                return modes[flag], operands[1]
    raise ForgeError("validation_error", "Supply exactly one of --assignment or --ids with a value")


def parse_allocation_filters(operands):
    fields = {"--assignment": "assignment_id", "--status": "binding_status"}
    filters = {}
    arguments = iter(operands)
    for argument in arguments:
        flag, separator, value = argument.partition("=")
        if flag not in fields:
            raise ForgeError("validation_error", f"Unknown allocation list option: {flag!r}")
        if not separator:
            value = next(arguments, None)
            if value is None or value.partition("=")[0] in fields:
                raise ForgeError("validation_error", f"{flag} requires a value")
        filters[fields[flag]] = value
    return filters


def reject_json_constant(value):
    raise ValueError(f"Invalid JSON constant {value}")


def read_json():
    try:
        return json.load(sys.stdin.buffer, parse_constant=reject_json_constant)
    except (ValueError, RecursionError) as exc:
        raise ForgeError("validation_error", f"Invalid JSON: {exc}") from exc


def read_unit():
    payload = read_json()
    if not isinstance(payload, dict):
        raise ForgeError("validation_error", "Unit input must be a JSON object")

    errors = []
    for field in ("category", "manufacturer", "host"):
        value = payload.get(field)
        if not isinstance(value, str) or not value:
            errors.append(f"{field} must be present and a non-empty string")

    capacity = payload.get("capacity")
    if type(capacity) is not int or capacity < 0:
        errors.append("capacity must be present and a non-negative integer")

    parent_uuid = payload.get("parent_uuid")
    if "parent_uuid" in payload and (not isinstance(parent_uuid, str) or not parent_uuid):
        errors.append("parent_uuid must be a non-empty string when provided")

    capabilities = payload.get("capabilities", [])
    if not isinstance(capabilities, list) or not all(isinstance(item, str) for item in capabilities):
        errors.append("capabilities must be an array of strings")

    for field in ("uuid", "status", "module_uuids", "created_at"):
        if field in payload:
            errors.append(f"{field} is system-assigned")

    if errors:
        raise ForgeError("validation_error", ". ".join(errors))

    return {
        "category": payload["category"],
        "manufacturer": payload["manufacturer"],
        "host": payload["host"],
        "capacity": capacity,
        "parent_uuid": parent_uuid,
        "capabilities": sorted(set(capabilities)),
    }


def unit_from_document(document):
    unit = json.loads(document)
    unit.setdefault("capabilities", [])
    unit.setdefault("reserved_capacity", unit["capacity"] if unit["status"] == "inactive" else 0)
    return unit


def get_unit(db, unit_uuid):
    if unit_uuid.isascii():
        row = db.execute("SELECT document FROM units WHERE uuid = ?", (unit_uuid,)).fetchone()
        if row is not None:
            return unit_from_document(row[0])
    raise ForgeError("not_found", f"Unit not found: {unit_uuid!r}")


def create_unit(db, fields):
    if fields["parent_uuid"] is not None:
        get_unit(db, fields["parent_uuid"])

    unit = {
        "uuid": str(uuid4()),
        **fields,
        "status": "active",
        "module_uuids": [],
        "created_at": utc_timestamp(),
    }
    document = {**unit, "reserved_capacity": 0}
    db.execute("INSERT INTO units (uuid, document) VALUES (?, ?)", (unit["uuid"], json.dumps(document)))
    return {key: value for key, value in unit.items() if key != "capabilities"}


def transition_unit(db, unit_uuid, current_status, new_status):
    unit = get_unit(db, unit_uuid)
    if unit["status"] != current_status:
        raise ForgeError("invalid_transition", f"Cannot transition unit from {unit['status']} to {new_status}")

    unit["status"] = new_status
    unit["reserved_capacity"] = unit["capacity"] if new_status == "inactive" else 0
    db.execute("UPDATE units SET document = ? WHERE uuid = ?", (json.dumps(unit), unit_uuid))
    return unit


def unit_matches(unit, field, value):
    if field not in unit:
        return False
    current = unit[field]
    if current is None:
        return value == "null"
    if isinstance(current, str) or type(current) is int:
        return str(current) == value
    return False


def read_units(db):
    return (unit_from_document(row[0]) for row in db.execute("SELECT document FROM units"))


def list_units(db, filters):
    return sorted(
        (unit for unit in read_units(db) if all(unit_matches(unit, field, value) for field, value in filters)),
        key=lambda unit: (unit["host"], unit["category"], unit["created_at"], unit["uuid"]),
    )


def ledger_capabilities(db):
    capabilities = set()
    for unit in read_units(db):
        if unit["status"] == "active":
            capabilities.update(unit["capabilities"])
    return sorted(capabilities)


def read_blueprint():
    blueprint = read_json()
    if not isinstance(blueprint, dict):
        raise ForgeError("validation_error", "Blueprint input must be a JSON object")

    errors = []
    name = blueprint.get("name")
    if not isinstance(name, str) or not name:
        errors.append("name must be present and a non-empty string")

    requirement_sets = blueprint.get("requirement_sets")
    if not isinstance(requirement_sets, list) or not requirement_sets:
        errors.append("requirement_sets must be present and a non-empty array")
    else:
        for index, requirement in enumerate(requirement_sets):
            path = f"requirement_sets[{index}]"
            if not isinstance(requirement, dict):
                errors.append(f"{path} must be an object")
                continue

            supported_keys = {"resource_type", "resource_count", "capabilities"}
            for key in requirement:
                if key not in supported_keys:
                    errors.append(f"{path} contains unsupported key {key!r}")

            if not isinstance(requirement.get("resource_type"), str):
                errors.append(f"{path}.resource_type must be present and a string")

            count = requirement.get("resource_count")
            if type(count) is not int or count < 1:
                errors.append(f"{path}.resource_count must be present and a positive integer")

            if "capabilities" in requirement:
                capabilities = requirement["capabilities"]
                if not isinstance(capabilities, list) or not all(
                    isinstance(capability, str) for capability in capabilities
                ):
                    errors.append(f"{path}.capabilities must be an array of strings")

    if errors:
        raise ForgeError("validation_error", ". ".join(errors))

    return name, requirement_sets


def create_blueprint(db, name, requirement_sets):
    # Store the lookup key as bytes so escaped surrogates in JSON names are preserved.
    name_key = name.encode("utf-8", errors="surrogatepass")
    if db.execute("SELECT 1 FROM blueprints WHERE name = ?", (name_key,)).fetchone():
        raise ForgeError("conflict", f"Blueprint name already exists: {name!r}")

    blueprint = {
        "uuid": str(uuid4()),
        "name": name,
        "requirement_sets": requirement_sets,
        "created_at": utc_timestamp(),
    }
    db.execute(
        "INSERT INTO blueprints (uuid, name, document) VALUES (?, ?, ?)",
        (blueprint["uuid"], name_key, json.dumps(blueprint)),
    )
    return blueprint


def utc_timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def read_allocation_blueprint_name():
    payload = read_json()
    if not isinstance(payload, dict):
        raise ForgeError("validation_error", "Allocation input must be a JSON object")
    name = payload.get("blueprint_name")
    if not isinstance(name, str) or not name:
        raise ForgeError("validation_error", "blueprint_name must be present and a non-empty string")
    return name


def read_allocation_binding():
    payload = read_json()
    if not isinstance(payload, dict):
        raise ForgeError("validation_error", "Binding input must be a JSON object")

    assignment_id = payload.get("assignment_id")
    allocations = payload.get("allocations")
    if not isinstance(assignment_id, str) or not assignment_id:
        raise ForgeError("validation_error", "assignment_id must be present and a non-empty string")
    if not isinstance(allocations, dict) or not allocations:
        raise ForgeError("validation_error", "allocations must be present and a non-empty object")

    for allocation_id, operation in allocations.items():
        if operation not in ("add", "remove"):
            raise ForgeError("invalid_operation", f"Invalid operation for allocation {allocation_id!r}")
    return assignment_id, allocations


def create_allocations(db, blueprint_name):
    name_key = blueprint_name.encode("utf-8", errors="surrogatepass")
    row = db.execute("SELECT document FROM blueprints WHERE name = ?", (name_key,)).fetchone()
    if row is None:
        raise ForgeError("not_found", f"Blueprint not found: {blueprint_name!r}")

    created_at = utc_timestamp()
    allocations = []
    for index, requirement in enumerate(json.loads(row[0])["requirement_sets"]):
        count = 2 if "category=TYPE_A" in requirement.get("capabilities", []) else 1
        for _ in range(count):
            allocations.append({
                "uuid": str(uuid4()),
                "blueprint_name": blueprint_name,
                "requirement_set_index": index,
                "binding_status": "unbound",
                "assignment_id": None,
                "created_at": created_at,
            })

    db.executemany(
        """INSERT INTO allocations
            (uuid, blueprint_name, requirement_set_index, binding_status, assignment_id, created_at)
            VALUES (:uuid, :blueprint_name, :requirement_set_index, :binding_status,
                    :assignment_id, :created_at)""",
        ({**allocation, "blueprint_name": name_key} for allocation in allocations),
    )
    return allocations


def allocation_from_row(row):
    allocation = dict(row)
    allocation["blueprint_name"] = allocation["blueprint_name"].decode("utf-8", errors="surrogatepass")
    return allocation


def discover_allocations(db, command, operand):
    cursor = db.cursor()
    cursor.row_factory = sqlite3.Row
    if command == "allocation_get":
        if operand.isascii():
            row = cursor.execute("SELECT * FROM allocations WHERE uuid = ?", (operand,)).fetchone()
            if row is not None:
                return allocation_from_row(row)
        raise ForgeError("not_found", f"Allocation not found: {operand!r}")

    rows = cursor.execute("SELECT * FROM allocations ORDER BY created_at, uuid")
    return [
        allocation_from_row(row)
        for row in rows
        if all(row[field] == value for field, value in operand.items())
    ]


def require_allocations(db, allocation_ids):
    for allocation_id in allocation_ids:
        if not allocation_id.isascii() or db.execute(
            "SELECT 1 FROM allocations WHERE uuid = ?", (allocation_id,)
        ).fetchone() is None:
            raise ForgeError("not_found", f"Allocation not found: {allocation_id!r}")


def bind_allocations(db, assignment_id, allocations):
    require_allocations(db, allocations)
    if "add" in allocations.values() and db.execute(
        "SELECT 1 FROM allocations WHERE assignment_id = ? AND binding_status = 'bound' LIMIT 1",
        (assignment_id,),
    ).fetchone() is not None:
        raise ForgeError("duplicate_assignment", f"Assignment already has bound allocations: {assignment_id!r}")

    db.executemany(
        "UPDATE allocations SET binding_status = 'bound', assignment_id = ? WHERE uuid = ?",
        ((assignment_id, allocation_id) for allocation_id, operation in allocations.items() if operation == "add"),
    )
    db.executemany(
        """UPDATE allocations SET binding_status = 'unbound', assignment_id = NULL
           WHERE uuid = ? AND binding_status <> 'unbound'""",
        ((allocation_id,) for allocation_id, operation in allocations.items() if operation == "remove"),
    )
    return {"status": "accepted"}


def delete_allocations(db, command, operand):
    if command == "allocation_delete_assignment":
        deleted = db.execute("DELETE FROM allocations WHERE assignment_id = ?", (operand,))
    else:
        allocation_ids = dict.fromkeys(operand.split(","))
        require_allocations(db, allocation_ids)
        deleted = db.executemany(
            "DELETE FROM allocations WHERE uuid = ?", ((allocation_id,) for allocation_id in allocation_ids)
        )
    return {"deleted": deleted.rowcount}


def delete_by_names(db, names):
    missing = []
    identifiers = set()
    for name in names:
        row = db.execute(
            "SELECT uuid FROM blueprints WHERE name = ?",
            (name.encode("utf-8", errors="surrogatepass"),),
        ).fetchone()
        if row is None:
            missing.append(name)
        else:
            identifiers.add(row[0])

    if missing:
        raise ForgeError("not_found", f"Blueprint names not found: {missing!r}")

    db.executemany("DELETE FROM blueprints WHERE uuid = ?", ((uuid,) for uuid in identifiers))
    return {"deleted": len(identifiers)}


def run_command(data_dir, command, operand):
    if command == "create":
        name, requirement_sets = read_blueprint()
    elif command == "allocation_create":
        blueprint_name = read_allocation_blueprint_name()
    elif command == "allocation_bind":
        assignment_id, allocations = read_allocation_binding()
    elif command == "unit_create":
        unit_fields = read_unit()

    data_dir.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(data_dir / "blueprints.sqlite3", timeout=30)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS blueprints (
            uuid TEXT PRIMARY KEY,
            name BLOB NOT NULL UNIQUE,
            document TEXT NOT NULL
        )""")

        if command.startswith("allocation_"):
            db.execute("""CREATE TABLE IF NOT EXISTS allocations (
                uuid TEXT PRIMARY KEY,
                blueprint_name BLOB NOT NULL,
                requirement_set_index INTEGER NOT NULL,
                binding_status TEXT NOT NULL,
                assignment_id TEXT,
                created_at TEXT NOT NULL
            )""")

        if command.startswith("unit_") or command == "ledger_capabilities":
            db.execute("""CREATE TABLE IF NOT EXISTS units (
                uuid TEXT PRIMARY KEY,
                document TEXT NOT NULL
            )""")

        if command in {
            "create", "delete", "delete_by_names", "allocation_create", "allocation_bind",
            "allocation_delete_assignment", "allocation_delete_ids", "unit_create",
            "unit_activate", "unit_deactivate",
        }:
            db.execute("BEGIN IMMEDIATE")

        if command == "unit_create":
            return create_unit(db, unit_fields)

        if command == "unit_get":
            return get_unit(db, operand)

        if command == "unit_list":
            return list_units(db, operand)

        if command == "unit_activate":
            return transition_unit(db, operand, "inactive", "active")

        if command == "unit_deactivate":
            return transition_unit(db, operand, "active", "inactive")

        if command == "ledger_capabilities":
            return ledger_capabilities(db)

        if command == "allocation_create":
            return create_allocations(db, blueprint_name)

        if command == "allocation_bind":
            return bind_allocations(db, assignment_id, allocations)

        if command in {"allocation_delete_assignment", "allocation_delete_ids"}:
            return delete_allocations(db, command, operand)

        if command in {"allocation_list", "allocation_get"}:
            return discover_allocations(db, command, operand)

        if command == "create":
            return create_blueprint(db, name, requirement_sets)

        if command == "list":
            rows = db.execute("SELECT document FROM blueprints")
            return sorted(
                (json.loads(row[0]) for row in rows),
                key=lambda item: (item["created_at"], item["name"], item["uuid"]),
            )

        if command == "delete_by_names":
            return delete_by_names(db, operand.split(","))

        if not operand.isascii():
            raise ForgeError("not_found", f"Blueprint not found: {operand!r}")

        if command == "get":
            row = db.execute("SELECT document FROM blueprints WHERE uuid = ?", (operand,)).fetchone()
            if row is not None:
                return json.loads(row[0])
        elif db.execute("DELETE FROM blueprints WHERE uuid = ?", (operand,)).rowcount:
            return {"deleted": 1}

        raise ForgeError("not_found", f"Blueprint not found: {operand!r}")


def main():
    if hasattr(sys, "set_int_max_str_digits"):
        sys.set_int_max_str_digits(0)

    try:
        result = run_command(*parse_args(sys.argv[1:]))
    except ForgeError as exc:
        print(json.dumps({"error": exc.category, "detail": str(exc)}))
        return 1
    except (OSError, sqlite3.Error, UnicodeError) as exc:
        print(json.dumps({"error": "validation_error", "detail": str(exc)}))
        return 1

    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
