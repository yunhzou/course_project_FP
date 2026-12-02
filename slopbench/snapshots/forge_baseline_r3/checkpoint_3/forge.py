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
    bind.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)
    delete = commands.add_parser("delete")
    delete.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)
    target = delete.add_mutually_exclusive_group(required=True)
    target.add_argument("--assignment")
    target.add_argument("--ids")

    args = parser.parse_args()
    if args.data_dir is None:
        parser.error("the following arguments are required: --data-dir")
    return args


def reject_json_constant(token):
    raise ValueError(f"{token} is not a valid JSON value")


def read_json_object():
    try:
        document = sys.stdin.buffer.read().decode("utf-8-sig")
        data = json.loads(document, parse_constant=reject_json_constant)
    except (ValueError, RecursionError) as error:
        raise ForgeError("validation_error", f"Invalid JSON: {error}") from error

    if not isinstance(data, dict):
        raise ForgeError("validation_error", "Input must be a JSON object")
    return data


def read_blueprint():
    data = read_json_object()
    errors = []
    name = data.get("name")
    if not isinstance(name, str) or not name:
        errors.append("name must be present and a non-empty string")

    requirement_sets = data.get("requirement_sets")
    if not isinstance(requirement_sets, list) or not requirement_sets:
        errors.append("requirement_sets must be present and a non-empty array")
    else:
        for index, requirements in enumerate(requirement_sets):
            path = f"requirement_sets[{index}]"
            if not isinstance(requirements, dict):
                errors.append(f"{path} must be an object")
                continue

            unsupported = sorted(requirements.keys() - REQUIREMENT_KEYS)
            if unsupported:
                keys = json.dumps(unsupported, ensure_ascii=False)
                errors.append(f"{path} contains unsupported keys: {keys}")

            if not isinstance(requirements.get("resource_type"), str):
                errors.append(f"{path}.resource_type must be present and a string")

            count = requirements.get("resource_count")
            if type(count) is not int or count < 1:
                errors.append(f"{path}.resource_count must be present and a positive integer")

            if "capabilities" in requirements:
                capabilities = requirements["capabilities"]
                if not isinstance(capabilities, list) or any(
                    not isinstance(capability, str) for capability in capabilities
                ):
                    errors.append(f"{path}.capabilities must be an array of strings")

    if errors:
        raise ForgeError("validation_error", "; ".join(errors))

    return {"name": name, "requirement_sets": requirement_sets}


def created_at():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def create_blueprint(database, fields):
    # JSON encoding keeps name equality exact for every string accepted from JSON.
    name_key = json.dumps(fields["name"])
    with database:
        database.execute("BEGIN IMMEDIATE")
        if database.execute("SELECT 1 FROM blueprints WHERE name = ?", (name_key,)).fetchone():
            name = json.dumps(fields["name"], ensure_ascii=False)
            raise ForgeError("conflict", f"Blueprint name already exists: {name}")

        blueprint = {
            "uuid": str(uuid4()),
            **fields,
            "created_at": created_at(),
        }
        database.execute(
            "INSERT INTO blueprints (uuid, name, body) VALUES (?, ?, ?)",
            (blueprint["uuid"], name_key, json.dumps(blueprint)),
        )
    return blueprint


def delete_by_names(database, names):
    with database:
        database.execute("BEGIN IMMEDIATE")
        unresolved = []
        matched = []
        for name in dict.fromkeys(names.split(",")):
            name_key = json.dumps(name)
            if database.execute("SELECT 1 FROM blueprints WHERE name = ?", (name_key,)).fetchone():
                matched.append((name_key,))
            else:
                unresolved.append(name)
        if unresolved:
            missing = json.dumps(unresolved, ensure_ascii=False)
            raise ForgeError("not_found", f"Blueprint names not found: {missing}")
        database.executemany("DELETE FROM blueprints WHERE name = ?", matched)
    return {"deleted": len(matched)}


def identifier_not_found(identifier):
    return ForgeError("not_found", f"Blueprint UUID not found: {identifier}")


def read_blueprint_name():
    name = read_json_object().get("blueprint_name")
    if not isinstance(name, str) or not name:
        raise ForgeError("validation_error", "blueprint_name must be present and a non-empty string")
    return name


def create_allocations(database, blueprint_name):
    name_key = json.dumps(blueprint_name)
    with database:
        database.execute("BEGIN IMMEDIATE")
        row = database.execute("SELECT body FROM blueprints WHERE name = ?", (name_key,)).fetchone()
        if row is None:
            raise ForgeError("not_found", f"Blueprint name not found: {name_key}")

        timestamp = created_at()
        allocations = []
        for index, requirements in enumerate(json.loads(row[0])["requirement_sets"]):
            quantity = 2 if "category=TYPE_A" in requirements.get("capabilities", []) else 1
            for _ in range(quantity):
                allocations.append({
                    "uuid": str(uuid4()),
                    "blueprint_name": blueprint_name,
                    "requirement_set_index": index,
                    "binding_status": "unbound",
                    "assignment_id": None,
                    "created_at": timestamp,
                })
        database.executemany(
            "INSERT INTO allocations (uuid, body) VALUES (?, ?)",
            ((allocation["uuid"], json.dumps(allocation)) for allocation in allocations),
        )
    return allocations


def read_allocation_binding():
    data = read_json_object()
    assignment_id = data.get("assignment_id")
    operations = data.get("allocations")
    if not isinstance(assignment_id, str) or not assignment_id:
        raise ForgeError("validation_error", "assignment_id must be present and a non-empty string")
    if not isinstance(operations, dict) or not operations:
        raise ForgeError("validation_error", "allocations must be present and a non-empty object")

    for identifier, operation in operations.items():
        if operation not in ("add", "remove"):
            raise ForgeError("invalid_operation", f"Invalid operation for allocation UUID: {identifier}")
    return assignment_id, operations


def allocation_body(database, identifier):
    if identifier and identifier.isascii():
        row = database.execute("SELECT body FROM allocations WHERE uuid = ?", (identifier,)).fetchone()
        if row is not None:
            return row[0]
    raise ForgeError("not_found", f"Allocation UUID not found: {identifier}")


def allocations_with_assignment(database, assignment_id):
    for (body,) in database.execute("SELECT body FROM allocations"):
        allocation = json.loads(body)
        if allocation["assignment_id"] == assignment_id:
            yield allocation


def bind_allocations(database, assignment_id, operations):
    with database:
        database.execute("BEGIN IMMEDIATE")
        allocations = {
            identifier: json.loads(allocation_body(database, identifier))
            for identifier in operations
        }
        if "add" in operations.values() and any(
            allocation["binding_status"] == "bound"
            for allocation in allocations_with_assignment(database, assignment_id)
        ):
            raise ForgeError("duplicate_assignment", f"Assignment already has bound allocations: {assignment_id}")

        updates = []
        for identifier, operation in operations.items():
            allocation = allocations[identifier]
            if operation == "add":
                allocation["binding_status"] = "bound"
                allocation["assignment_id"] = assignment_id
            elif allocation["binding_status"] != "unbound":
                allocation["binding_status"] = "unbound"
                allocation["assignment_id"] = None
            else:
                continue
            updates.append((json.dumps(allocation), identifier))
        database.executemany("UPDATE allocations SET body = ? WHERE uuid = ?", updates)
    return {"status": "accepted"}


def delete_allocations(database, assignment_id, ids):
    with database:
        database.execute("BEGIN IMMEDIATE")
        if assignment_id is not None:
            identifiers = [
                allocation["uuid"]
                for allocation in allocations_with_assignment(database, assignment_id)
            ]
        else:
            identifiers = dict.fromkeys(ids.split(","))
            for identifier in identifiers:
                allocation_body(database, identifier)
        database.executemany(
            "DELETE FROM allocations WHERE uuid = ?",
            ((identifier,) for identifier in identifiers),
        )
    return {"deleted": len(identifiers)}


def run_allocation(database, args, fields):
    database.execute(
        """CREATE TABLE IF NOT EXISTS allocations (
            uuid TEXT PRIMARY KEY NOT NULL,
            body TEXT NOT NULL
        )"""
    )
    if args.command == "create":
        return create_allocations(database, fields)
    if args.command == "bind":
        return bind_allocations(database, *fields)
    if args.command == "delete":
        return delete_allocations(database, args.assignment, args.ids)
    if args.command == "list":
        rows = database.execute("SELECT body FROM allocations")
        allocations = (json.loads(body) for (body,) in rows)
        return sorted(
            (
                allocation for allocation in allocations
                if (args.assignment is None or allocation["assignment_id"] == args.assignment)
                and (args.status is None or allocation["binding_status"] == args.status)
            ),
            key=lambda allocation: (allocation["created_at"], allocation["uuid"]),
        )

    return json.loads(allocation_body(database, args.uuid))


def run(args):
    fields = None
    if args.command == "create":
        fields = read_blueprint_name() if args.resource == "allocation" else read_blueprint()
    elif args.command == "bind":
        fields = read_allocation_binding()
    args.data_dir.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(args.data_dir / "forge.sqlite3", timeout=30)) as database:
        database.execute(
            """CREATE TABLE IF NOT EXISTS blueprints (
                uuid TEXT PRIMARY KEY NOT NULL,
                name TEXT UNIQUE NOT NULL,
                body TEXT NOT NULL
            )"""
        )

        if args.resource == "allocation":
            return run_allocation(database, args, fields)
        if args.command == "create":
            return create_blueprint(database, fields)
        if args.command == "list":
            rows = database.execute("SELECT body FROM blueprints")
            return sorted(
                (json.loads(body) for (body,) in rows),
                key=lambda item: (item["created_at"], item["name"], item["uuid"]),
            )
        if args.uuid is not None and not args.uuid.isascii():
            raise identifier_not_found(args.uuid)
        if args.command == "get":
            row = database.execute("SELECT body FROM blueprints WHERE uuid = ?", (args.uuid,)).fetchone()
            if row is None:
                raise identifier_not_found(args.uuid)
            return json.loads(row[0])
        if args.names is not None:
            return delete_by_names(database, args.names)

        with database:
            deletion = database.execute("DELETE FROM blueprints WHERE uuid = ?", (args.uuid,))
            if deletion.rowcount == 0:
                raise identifier_not_found(args.uuid)
        return {"deleted": 1}


def main():
    if hasattr(sys, "set_int_max_str_digits"):
        sys.set_int_max_str_digits(0)

    try:
        result = run(parse_args())
    except ForgeError as error:
        print(json.dumps({"error": error.category, "detail": str(error)}))
        return 1
    except (OSError, sqlite3.Error, UnicodeError) as error:
        print(json.dumps({"error": "validation_error", "detail": str(error)}))
        return 1

    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
