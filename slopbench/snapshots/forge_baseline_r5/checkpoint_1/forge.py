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
    parser.add_argument("--data-dir", required=True, type=Path)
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
    return parser.parse_args(argv)


def reject_json_constant(value):
    raise ValueError(f"Invalid JSON constant {value}")


def read_blueprint():
    try:
        document = json.loads(sys.stdin.buffer.read(), parse_constant=reject_json_constant)
    except (ValueError, RecursionError) as exc:
        raise ForgeError("validation_error", f"Invalid JSON: {exc}") from exc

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


def create_blueprint(connection, name, requirement_sets):
    blueprint = {
        "uuid": str(uuid4()),
        "name": name,
        "requirement_sets": requirement_sets,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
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


def run(args):
    if args.command == "create":
        name, requirement_sets = read_blueprint()

    args.data_dir.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(args.data_dir / "forge.sqlite3")) as connection, connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS blueprints ("
            "uuid TEXT NOT NULL PRIMARY KEY, name TEXT NOT NULL UNIQUE, document TEXT NOT NULL)"
        )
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
    except (OSError, sqlite3.Error) as exc:
        print(json.dumps({"error": "validation_error", "detail": str(exc)}))
        return 1

    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
