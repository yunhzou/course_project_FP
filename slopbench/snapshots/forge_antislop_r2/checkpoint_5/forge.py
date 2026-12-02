"""Command-line entry point for Forge."""

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from allocation_store import AllocationStore
from allocations import Allocation, read_allocation_blueprint_name, read_binding_request
from blueprint_store import BlueprintStore, open_database
from blueprints import Blueprint, read_blueprint
from forge_input import ForgeError
from unit_store import UnitStore
from units import UNIT_NAMED_FILTERS, Unit, parse_unit_filters, read_unit


class ForgeParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ForgeError("validation_error", message)


def parse_arguments() -> argparse.Namespace:
    parser = ForgeParser(
        description="Manage cluster resource blueprints, allocations, and units."
    )
    parser.add_argument("--data-dir", type=Path)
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
    bind = commands.add_parser("bind", help="Bind or unbind allocations from JSON on stdin.")
    bind.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)
    delete = commands.add_parser("delete", help="Delete allocations by assignment or UUIDs.")
    delete.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)
    target = delete.add_mutually_exclusive_group(required=True)
    target.add_argument("--assignment", help="Assignment ID.")
    target.add_argument("--ids", help="Comma-separated allocation UUIDs.")

    unit = resources.add_parser("unit")
    commands = unit.add_subparsers(dest="command", required=True)
    commands.add_parser("create", help="Create a unit from JSON on stdin.")
    listing = commands.add_parser("list", help="List units.")
    for field in UNIT_NAMED_FILTERS:
        listing.add_argument(
            f"--{field}", action="append", default=[], help=f"Filter by {field}."
        )
    listing.add_argument("--filter", action="append", default=[], metavar="KEY=VALUE")
    commands.add_parser("get", help="Get a unit by UUID.").add_argument("uuid")
    commands.add_parser("activate", help="Activate a unit by UUID.").add_argument("uuid")
    commands.add_parser("deactivate", help="Deactivate a unit by UUID.").add_argument("uuid")

    ledger = resources.add_parser("ledger")
    commands = ledger.add_subparsers(dest="command", required=True)
    commands.add_parser("capabilities", help="List capabilities available across active units.")

    args = parser.parse_args()
    if args.data_dir is None:
        parser.error("the following arguments are required: --data-dir")
    return args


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


def run_allocation(args: argparse.Namespace) -> Allocation | list[Allocation] | dict[str, str | int]:
    name = (
        read_allocation_blueprint_name(sys.stdin.buffer) if args.command == "create" else None
    )
    binding = read_binding_request(sys.stdin.buffer) if args.command == "bind" else None
    with closing(open_database(args.data_dir)) as connection:
        store = AllocationStore(connection)
        if name is not None:
            return store.create(name)
        if binding is not None:
            store.bind(binding)
            return {"status": "accepted"}
        if args.command == "list":
            return store.list_all(assignment=args.assignment, status=args.status)
        if args.command == "delete":
            count = (
                store.delete_ids(args.ids.split(","))
                if args.ids is not None
                else store.delete_assignment(args.assignment)
            )
            return {"deleted": count}
        return store.get(args.uuid)


def run_unit(args: argparse.Namespace) -> Unit | list[Unit]:
    data = read_unit(sys.stdin.buffer) if args.command == "create" else None
    filters = []
    if args.command == "list":
        filters = parse_unit_filters(args.filter)
        filters.extend(
            (field, value) for field in UNIT_NAMED_FILTERS for value in getattr(args, field)
        )

    with closing(open_database(args.data_dir)) as connection:
        store = UnitStore(connection)
        if data is not None:
            return store.create(data)
        if args.command == "list":
            return store.list_all(filters)
        if args.command == "activate":
            return store.transition(args.uuid, "active")
        if args.command == "deactivate":
            return store.transition(args.uuid, "inactive")
        return store.get(args.uuid)


def run_ledger(args: argparse.Namespace) -> list[str]:
    with closing(open_database(args.data_dir)) as connection:
        return UnitStore(connection).available_capabilities()


def main() -> int:
    try:
        args = parse_arguments()
        handlers = {
            "blueprint": run_blueprint,
            "allocation": run_allocation,
            "unit": run_unit,
            "ledger": run_ledger,
        }
        result = handlers[args.resource](args)
    except ForgeError as error:
        print(json.dumps({"error": error.category, "detail": str(error)}))
        return 1
    except (OSError, sqlite3.Error) as error:
        print(json.dumps({"error": "validation_error", "detail": str(error)}))
        return 1

    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    # Resource counts and unit capacities have no upper bound.
    sys.set_int_max_str_digits(0)
    sys.exit(main())
