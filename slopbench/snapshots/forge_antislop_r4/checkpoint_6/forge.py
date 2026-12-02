"""Manage hardware requirement blueprints, allocations, units, modules, and tags."""

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import NoReturn

from forge_errors import ForgeError
from forge_metadata import ModuleStore, TagStore
from forge_store import AllocationStore, BlueprintStore, UnitStore
from forge_validation import (
    parse_filters,
    read_allocation_binding,
    read_allocation_blueprint_name,
    read_blueprint,
    read_module,
    read_tag,
    read_unit,
    validate_image,
)

UNIT_FILTER_FIELDS = ("category", "manufacturer", "host")


class JSONArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise ForgeError("validation_error", message)


def build_parser() -> argparse.ArgumentParser:
    parser = JSONArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--data-dir", type=Path, help="directory for Forge state")
    resources = parser.add_subparsers(dest="resource", required=True)
    blueprint = resources.add_parser("blueprint", help="manage blueprints")
    commands = blueprint.add_subparsers(dest="command", required=True)
    commands.add_parser("create", help="create a blueprint from JSON on stdin")
    commands.add_parser("list", help="list all blueprints")
    commands.add_parser("get", help="get a blueprint by UUID").add_argument("uuid")

    delete = commands.add_parser("delete", help="delete blueprints", allow_abbrev=False)
    targets = delete.add_mutually_exclusive_group(required=True)
    targets.add_argument("uuid", nargs="?", help="UUID of the blueprint to delete")
    targets.add_argument("--names", help="comma-separated blueprint names")

    allocation = resources.add_parser("allocation", help="manage allocations")
    commands = allocation.add_subparsers(dest="command", required=True)
    commands.add_parser("create", help="create allocations from a blueprint named on stdin")
    listing = commands.add_parser("list", help="list allocations", allow_abbrev=False)
    listing.add_argument("--assignment", help="match an assignment ID")
    listing.add_argument("--status", help="match a binding status")
    commands.add_parser("get", help="get an allocation by UUID").add_argument("uuid")

    bind = commands.add_parser(
        "bind", help="bind or unbind allocations from JSON on stdin", allow_abbrev=False
    )
    delete = commands.add_parser("delete", help="delete allocations", allow_abbrev=False)
    for command in (bind, delete):
        command.add_argument(
            "--data-dir", type=Path, default=argparse.SUPPRESS, help="directory for Forge state"
        )
    targets = delete.add_mutually_exclusive_group(required=True)
    targets.add_argument("--assignment", help="delete all allocations for an assignment ID")
    targets.add_argument("--ids", help="comma-separated allocation UUIDs to delete")

    unit = resources.add_parser("unit", help="manage hardware units")
    commands = unit.add_subparsers(dest="command", required=True)
    commands.add_parser("create", help="create a unit from JSON on stdin")
    listing = commands.add_parser("list", help="list units", allow_abbrev=False)
    for field in UNIT_FILTER_FIELDS:
        listing.add_argument(f"--{field}", action="append", default=[], help=f"match the unit's {field}")
    listing.add_argument("--filter", action="append", default=[], metavar="KEY=VALUE")
    commands.add_parser("get", help="get a unit by UUID").add_argument("uuid")
    commands.add_parser("activate", help="activate an inactive unit").add_argument("uuid")
    commands.add_parser("deactivate", help="deactivate an active unit").add_argument("uuid")

    module = resources.add_parser("module", help="manage hardware modules")
    commands = module.add_subparsers(dest="command", required=True)
    commands.add_parser("create", help="create a module from JSON on stdin")
    listing = commands.add_parser("list", help="list modules", allow_abbrev=False)
    listing.add_argument("--unit", action="append", default=[], help="match the parent unit UUID")
    listing.add_argument("--filter", action="append", default=[], metavar="KEY=VALUE")
    commands.add_parser("get", help="get a module by UUID").add_argument("uuid")
    flash = commands.add_parser("flash", help="flash a firmware image", allow_abbrev=False)
    flash.add_argument("uuid")
    flash.add_argument("--image", required=True, help="firmware image UUID")

    tag = resources.add_parser("tag", help="manage module metadata tags")
    commands = tag.add_subparsers(dest="command", required=True, metavar="{create,list,get,delete}")
    commands.add_parser("create", help="create a tag from JSON on stdin")
    listing = commands.add_parser("list", help="list tags", allow_abbrev=False)
    listing.add_argument("--module", help="match the parent module UUID")
    listing.add_argument("--key", help="match the tag key")
    commands.add_parser("get", help="get a tag by UUID").add_argument("uuid")
    commands.add_parser("delete", help="delete a tag by UUID").add_argument("uuid")
    commands.add_parser("update", add_help=False)

    ledger = resources.add_parser("ledger", help="query the cluster ledger")
    commands = ledger.add_subparsers(dest="command", required=True)
    commands.add_parser("capabilities", help="list capabilities available from active units")
    return parser


def run_command(args: argparse.Namespace) -> dict | list:
    if args.data_dir is None:
        raise ForgeError("validation_error", "--data-dir is required")
    if args.resource == "allocation":
        return run_allocation_command(args)
    if args.resource == "unit":
        return run_unit_command(args)
    if args.resource == "module":
        return run_module_command(args)
    if args.resource == "tag":
        return run_tag_command(args)
    if args.resource == "ledger":
        return UnitStore(args.data_dir).list_capabilities()

    store = BlueprintStore(args.data_dir)
    match args.command:
        case "create":
            name, requirements = read_blueprint()
            return store.create(name, requirements)
        case "list":
            return store.list_blueprints()
        case "get":
            return store.get(args.uuid)
        case "delete":
            if args.names is not None:
                return {"deleted": store.delete_names(args.names.split(","))}
            return {"deleted": store.delete(args.uuid)}
        case _:
            raise ForgeError("validation_error", f"Unknown command: {args.command}")


def run_allocation_command(args: argparse.Namespace) -> dict | list:
    store = AllocationStore(args.data_dir)
    match args.command:
        case "create":
            return store.create(read_allocation_blueprint_name())
        case "list":
            return store.list_allocations(args.assignment, args.status)
        case "get":
            return store.get(args.uuid)
        case "bind":
            assignment_id, operations = read_allocation_binding()
            store.bind(assignment_id, operations)
            return {"status": "accepted"}
        case "delete":
            if args.assignment is not None:
                return {"deleted": store.delete_assignment(args.assignment)}
            return {"deleted": store.delete_ids(args.ids.split(","))}
        case _:
            raise ForgeError("validation_error", f"Unknown command: {args.command}")


def run_unit_command(args: argparse.Namespace) -> dict | list:
    store = UnitStore(args.data_dir)
    match args.command:
        case "create":
            unit = store.create(*read_unit())
            # Keep the existing create response shape.
            del unit["capabilities"], unit["reserved_capacity"]
            return unit
        case "list":
            filters = parse_filters(args.filter)
            filters.extend(
                (field, value)
                for field in UNIT_FILTER_FIELDS
                for value in getattr(args, field)
            )
            return store.list_units(filters)
        case "get":
            return store.get(args.uuid)
        case "activate":
            return store.transition(args.uuid, "inactive", "active")
        case "deactivate":
            return store.transition(args.uuid, "active", "inactive")
        case _:
            raise ForgeError("validation_error", f"Unknown command: {args.command}")


def run_module_command(args: argparse.Namespace) -> dict | list:
    store = ModuleStore(args.data_dir)
    match args.command:
        case "create":
            return store.create(*read_module())
        case "list":
            filters = parse_filters(args.filter)
            filters.extend(("unit_uuid", unit_uuid) for unit_uuid in args.unit)
            return store.list_modules(filters)
        case "get":
            return store.get(args.uuid)
        case "flash":
            return store.flash(args.uuid, validate_image(args.image))
        case _:
            raise ForgeError("validation_error", f"Unknown command: {args.command}")


def run_tag_command(args: argparse.Namespace) -> dict | list:
    store = TagStore(args.data_dir)
    match args.command:
        case "create":
            return store.create(*read_tag())
        case "list":
            return store.list_tags(args.module, args.key)
        case "get":
            return store.get(args.uuid)
        case "delete":
            return {"deleted": store.delete(args.uuid)}
        case _:
            raise ForgeError("unknown_command", f"Unknown command: {args.command}")


def main() -> int:
    # Blueprint counts and unit capacities have no specified upper bound.
    sys.set_int_max_str_digits(0)
    try:
        parser = build_parser()
        args, extras = parser.parse_known_args()
        if (args.resource, args.command) == ("tag", "update"):
            raise ForgeError("unknown_command", "Unknown command: tag update")
        if extras:
            parser.error(f"unrecognized arguments: {' '.join(extras)}")
        result = run_command(args)
    except ForgeError as exc:
        print(json.dumps({"error": exc.category, "detail": exc.detail}))
        return 1
    except (OSError, sqlite3.Error) as exc:
        print(json.dumps({"error": "validation_error", "detail": f"Storage or input error: {exc}"}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
