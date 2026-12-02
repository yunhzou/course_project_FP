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


def parse_args(arguments):
    if arguments and arguments[0].startswith("--data-dir="):
        arguments = ["--data-dir", arguments[0].split("=", 1)[1], *arguments[1:]]
    if len(arguments) < 2 or arguments[0] != "--data-dir" or not arguments[1]:
        raise ForgeError("validation_error", "The --data-dir flag requires a path")

    _, data_dir, *operation = arguments
    data_dir = Path(data_dir)
    if len(operation) >= 2 and operation[0] == "allocation":
        _, command, *operands = operation
        if command == "create" and not operands:
            return data_dir, "allocation_create", None
        if command == "get" and len(operands) == 1:
            return data_dir, "allocation_get", operands[0]
        if command == "list":
            return data_dir, "allocation_list", parse_allocation_filters(operands)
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

        if command in {"create", "delete", "delete_by_names", "allocation_create"}:
            db.execute("BEGIN IMMEDIATE")

        if command == "allocation_create":
            return create_allocations(db, blueprint_name)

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
    except (OSError, sqlite3.Error) as exc:
        print(json.dumps({"error": "validation_error", "detail": str(exc)}))
        return 1

    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
