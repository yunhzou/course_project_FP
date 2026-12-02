"""Command-line entry point for Forge."""

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from allocation_store import AllocationStore
from allocations import Allocation, read_allocation_blueprint_name
from blueprint_store import BlueprintStore, open_database
from blueprints import Blueprint, read_blueprint
from forge_input import ForgeError


class ForgeParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ForgeError("validation_error", message)


def parse_arguments() -> argparse.Namespace:
    parser = ForgeParser(description="Manage cluster resource blueprints and allocations.")
    parser.add_argument("--data-dir", required=True, type=Path)
    resources = parser.add_subparsers(dest="resource", required=True)
    blueprint = resources.add_parser("blueprint")
    commands = blueprint.add_subparsers(dest="command", required=True)
    commands.add_parser("create", help="Create a blueprint from JSON on stdin.")
    commands.add_parser("list", help="List all blueprints.")
    commands.add_parser("get", help="Get a blueprint by UUID.").add_argument("uuid")
    delete = commands.add_parser("delete", help="Delete blueprints by UUID or names.")
    target = delete.add_mutually_exclusive_group(required=True)
    target.add_argument("uuid", nargs="?")
    target.add_argument("--names", help="Comma-separated blueprint names.")

    allocation = resources.add_parser("allocation")
    commands = allocation.add_subparsers(dest="command", required=True)
    commands.add_parser("create", help="Create allocations for a blueprint named on stdin.")
    listing = commands.add_parser("list", help="List allocations.")
    listing.add_argument("--assignment", help="Filter by assignment ID.")
    listing.add_argument("--status", help="Filter by binding status.")
    commands.add_parser("get", help="Get an allocation by UUID.").add_argument("uuid")
    return parser.parse_args()


def run_blueprint(args: argparse.Namespace) -> Blueprint | list[Blueprint] | dict[str, int]:
    data = read_blueprint(sys.stdin.buffer) if args.command == "create" else None
    with closing(open_database(args.data_dir)) as connection:
        store = BlueprintStore(connection)
        if data is not None:
            return store.create(data)
        if args.command == "list":
            return store.list_all()
        if args.command == "get":
            return store.get(args.uuid)
        count = (
            store.delete_names(args.names.split(","))
            if args.names is not None
            else store.delete(args.uuid)
        )
        return {"deleted": count}


def run_allocation(args: argparse.Namespace) -> Allocation | list[Allocation]:
    name = (
        read_allocation_blueprint_name(sys.stdin.buffer) if args.command == "create" else None
    )
    with closing(open_database(args.data_dir)) as connection:
        store = AllocationStore(connection)
        if name is not None:
            return store.create(name)
        if args.command == "list":
            return store.list_all(assignment=args.assignment, status=args.status)
        return store.get(args.uuid)


def main() -> int:
    try:
        args = parse_arguments()
        result = run_blueprint(args) if args.resource == "blueprint" else run_allocation(args)
    except ForgeError as error:
        print(json.dumps({"error": error.category, "detail": str(error)}))
        return 1
    except (OSError, sqlite3.Error) as error:
        print(json.dumps({"error": "validation_error", "detail": str(error)}))
        return 1

    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    # The blueprint format places no upper bound on resource counts.
    sys.set_int_max_str_digits(0)
    sys.exit(main())
