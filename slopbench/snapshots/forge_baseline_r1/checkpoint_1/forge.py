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
    parser.add_argument("--data-dir", required=True, type=Path)
    resources = parser.add_subparsers(required=True)
    blueprint = resources.add_parser("blueprint")
    commands = blueprint.add_subparsers(dest="command", required=True)
    commands.add_parser("create")
    commands.add_parser("list")
    commands.add_parser("get").add_argument("uuid")
    delete = commands.add_parser("delete")
    target = delete.add_mutually_exclusive_group(required=True)
    target.add_argument("uuid", nargs="?")
    target.add_argument("--names")
    return parser.parse_args()


def encode_json(value):
    return json.dumps(value, separators=(",", ":"))


def reject_json_constant(value):
    raise ValueError(f"{value} is not a JSON value")


def read_blueprint():
    try:
        source = sys.stdin.buffer.read().decode("utf-8-sig")
        data = json.loads(source, parse_constant=reject_json_constant)
    except (ValueError, RecursionError) as error:
        raise ForgeError("validation_error", f"Invalid JSON ({error}).") from error

    if not isinstance(data, dict):
        raise ForgeError("validation_error", "The input must be a JSON object.")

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
    created_at = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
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


def run(args):
    if args.command == "create":
        name, requirement_sets = read_blueprint()

    args.data_dir.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(args.data_dir / "blueprints.sqlite3", timeout=30)) as db:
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
