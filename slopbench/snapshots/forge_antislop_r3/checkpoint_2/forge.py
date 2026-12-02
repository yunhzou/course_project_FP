"""Command-line entry point for Forge."""

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

from forge_allocations import AllocationStore
from forge_errors import ForgeError
from forge_store import BlueprintStore
from forge_validation import read_allocation_blueprint_name, read_blueprint


class ForgeParser(argparse.ArgumentParser):
    """Report invalid invocations through the JSON error handler."""

    def error(self, message: str) -> None:
        raise ForgeError("validation_error", message)


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = ForgeParser(description="Manage hardware resource blueprints and allocations.")
    parser.add_argument("--data-dir", required=True, type=Path, help="Persistent data directory")
    resources = parser.add_subparsers(dest="resource", required=True)
    blueprint = resources.add_parser("blueprint", help="Manage blueprints")
    commands = blueprint.add_subparsers(dest="command", required=True)
    commands.add_parser("create", help="Create a blueprint from JSON on stdin")
    commands.add_parser("list", help="List all blueprints")
    commands.add_parser("get", help="Get a blueprint by UUID").add_argument("uuid")
    delete = commands.add_parser("delete", help="Delete blueprints by UUID or names")
    selector = delete.add_mutually_exclusive_group(required=True)
    selector.add_argument("uuid", nargs="?")
    selector.add_argument("--names", help="Comma-separated names")

    allocation = resources.add_parser("allocation", help="Manage allocations")
    commands = allocation.add_subparsers(dest="command", required=True)
    commands.add_parser("create", help="Create allocations from JSON on stdin")
    listing = commands.add_parser("list", help="List allocations")
    listing.add_argument("--assignment", help="Filter by assignment ID")
    listing.add_argument("--status", help="Filter by binding status")
    commands.add_parser("get", help="Get an allocation by UUID").add_argument("uuid")
    return parser.parse_args(argv)


def open_database(data_dir: Path) -> sqlite3.Connection:
    data_dir.mkdir(parents=True, exist_ok=True)
    return sqlite3.connect(data_dir / "forge.sqlite3")


def execute(args: argparse.Namespace) -> dict[str, Any] | list[dict[str, Any]]:
    if args.resource == "allocation":
        return execute_allocation(args)

    definition = read_blueprint(sys.stdin) if args.command == "create" else None
    with closing(open_database(args.data_dir)) as connection:
        store = BlueprintStore(connection)
        if definition is not None:
            return store.create(definition)
        match args.command:
            case "list":
                return store.list_all()
            case "get":
                return store.get(args.uuid)
            case "delete":
                if args.names is not None:
                    return {"deleted": store.delete_names(args.names.split(","))}
                return {"deleted": store.delete(args.uuid)}


def execute_allocation(args: argparse.Namespace) -> dict[str, Any] | list[dict[str, Any]]:
    blueprint_name = (
        read_allocation_blueprint_name(sys.stdin) if args.command == "create" else None
    )
    with closing(open_database(args.data_dir)) as connection:
        store = AllocationStore(connection)
        if blueprint_name is not None:
            return store.create(blueprint_name)
        if args.command == "list":
            return store.list_all(args.assignment, args.status)
        return store.get(args.uuid)


def main(argv: list[str] | None = None) -> int:
    # Resource counts have no maximum in the blueprint format.
    if hasattr(sys, "set_int_max_str_digits"):
        sys.set_int_max_str_digits(0)

    try:
        result = execute(parse_args(argv))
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
