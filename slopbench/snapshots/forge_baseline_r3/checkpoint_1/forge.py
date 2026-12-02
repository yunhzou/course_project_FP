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
    return parser.parse_args()


def reject_json_constant(token):
    raise ValueError(f"{token} is not a valid JSON value")


def read_blueprint():
    try:
        document = sys.stdin.buffer.read().decode("utf-8-sig")
        data = json.loads(document, parse_constant=reject_json_constant)
    except (ValueError, RecursionError) as error:
        raise ForgeError("validation_error", f"Invalid JSON: {error}") from error

    if not isinstance(data, dict):
        raise ForgeError("validation_error", "Input must be a JSON object")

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
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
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


def run(args):
    fields = read_blueprint() if args.command == "create" else None
    args.data_dir.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(args.data_dir / "forge.sqlite3", timeout=30)) as database:
        database.execute(
            """CREATE TABLE IF NOT EXISTS blueprints (
                uuid TEXT PRIMARY KEY NOT NULL,
                name TEXT UNIQUE NOT NULL,
                body TEXT NOT NULL
            )"""
        )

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
