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
    parser.add_argument("--data-dir", type=Path, required=True)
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


def reject_json_constant(value):
    raise ValueError(f"Invalid JSON constant {value}")


def read_blueprint():
    try:
        data = json.load(sys.stdin.buffer, parse_constant=reject_json_constant)
    except (ValueError, RecursionError) as error:
        raise ForgeError("validation_error", f"Invalid JSON: {error}") from error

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


def create_blueprint(database, name, requirement_sets):
    identifier = str(uuid4())
    created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    created_at = created_at.removesuffix("+00:00") + "Z"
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


def run(args):
    if args.command == "create":
        name, requirement_sets = read_blueprint()
    args.data_dir.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(args.data_dir / "forge.sqlite3")) as database:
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
