"""Command-line entry point for Forge."""

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Any, NoReturn

import allocations
import storage
from blueprints import ForgeError, new_blueprint


class ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise ForgeError("validation_error", message)


def parse_args() -> argparse.Namespace:
    parser = ArgumentParser(description="Manage cluster resource blueprints and allocations.")
    parser.add_argument("--data-dir", required=True, type=Path)
    resources = parser.add_subparsers(required=True, dest="resource")
    blueprint = resources.add_parser("blueprint", help="Manage blueprints")
    commands = blueprint.add_subparsers(required=True, dest="command")
    commands.add_parser("create", help="Create a blueprint from JSON on stdin")
    commands.add_parser("list", help="List all blueprints")
    commands.add_parser("get", help="Get a blueprint by UUID").add_argument("uuid")
    delete = commands.add_parser("delete", help="Delete blueprints by UUID or names")
    target = delete.add_mutually_exclusive_group(required=True)
    target.add_argument("uuid", nargs="?")
    target.add_argument("--names", help="Comma-separated blueprint names")

    allocation = resources.add_parser("allocation", help="Manage allocations")
    commands = allocation.add_subparsers(required=True, dest="command")
    commands.add_parser("create", help="Create allocations from JSON on stdin")
    listing = commands.add_parser("list", help="List allocations")
    listing.add_argument("--assignment", help="Filter by assignment ID")
    listing.add_argument("--status", help="Filter by binding status")
    commands.add_parser("get", help="Get an allocation by UUID").add_argument("uuid")
    return parser.parse_args()


def reject_json_constant(value: str) -> NoReturn:
    raise ValueError(f"{value} is not a JSON value")


def read_json() -> Any:
    try:
        return json.load(sys.stdin.buffer, parse_constant=reject_json_constant)
    except (ValueError, RecursionError) as error:
        raise ForgeError("validation_error", f"Could not parse JSON. {error}") from error


def run(args: argparse.Namespace) -> dict[str, Any] | list[dict[str, Any]]:
    if args.resource == "allocation":
        return run_allocation(args)

    blueprint = new_blueprint(read_json()) if args.command == "create" else None
    with closing(storage.connect(args.data_dir)) as connection, connection:
        storage.initialize(connection)
        if blueprint is not None:
            return storage.create(connection, blueprint)
        if args.command == "list":
            return storage.list_all(connection)
        if args.command == "get":
            return storage.get(connection, args.uuid)
        if args.names is not None:
            return storage.delete_names(connection, args.names.split(","))
        return storage.delete(connection, args.uuid)


def run_allocation(args: argparse.Namespace) -> dict[str, Any] | list[dict[str, Any]]:
    name = allocations.blueprint_name(read_json()) if args.command == "create" else None
    with closing(storage.connect(args.data_dir)) as connection, connection:
        allocations.initialize(connection)
        if name is not None:
            storage.initialize(connection)
            return allocations.create(connection, storage.get_by_name(connection, name))
        if args.command == "list":
            return allocations.list_all(connection, args.assignment, args.status)
        return allocations.get(connection, args.uuid)


def main() -> int:
    # The blueprint schema places no upper limit on resource counts.
    sys.set_int_max_str_digits(0)
    try:
        result = run(parse_args())
    except ForgeError as error:
        print(json.dumps({"error": error.category, "detail": str(error)}))
        return 1
    except (OSError, sqlite3.Error) as error:
        print(json.dumps({"error": "validation_error", "detail": str(error)}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
