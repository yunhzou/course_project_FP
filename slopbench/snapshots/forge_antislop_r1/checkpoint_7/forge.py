"""Command-line entry point for Forge."""

import argparse
import json
import re
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Any, NoReturn

import allocations
import modules
import revisions
import storage
import tags
import units
from blueprints import ForgeError, new_blueprint

BLUEPRINT_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


class ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise ForgeError("validation_error", message)


def parse_args(arguments: list[str]) -> argparse.Namespace:
    parser = ArgumentParser(
        description="Manage cluster resources and hardware inventory.",
        epilog="All commands accept --revision VALUE (default: 1.0). Use latest for 1.2.",
    )
    parser.add_argument("--data-dir", type=Path)
    resources = parser.add_subparsers(required=True, dest="resource")
    resources.add_parser("version", help="Show the supported revision range")
    blueprint = resources.add_parser("blueprint", help="Manage blueprints")
    commands = blueprint.add_subparsers(required=True, dest="command")
    commands.add_parser("create", help="Create a blueprint from JSON on stdin")
    commands.add_parser("list", help="List all blueprints")
    commands.add_parser("get", help="Get a blueprint by UUID or name").add_argument("identifier")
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
    bind = commands.add_parser("bind", help="Bind or unbind allocations from JSON on stdin")
    delete = commands.add_parser("delete", help="Delete allocations by assignment or UUIDs")
    for command in (bind, delete):
        command.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)
    target = delete.add_mutually_exclusive_group(required=True)
    target.add_argument("--assignment", help="Delete all allocations with this assignment ID")
    target.add_argument("--ids", help="Comma-separated allocation UUIDs")

    unit = resources.add_parser("unit", help="Manage units")
    commands = unit.add_subparsers(required=True, dest="command")
    create = commands.add_parser("create", help="Create a unit from JSON on stdin")
    listing = commands.add_parser("list", help="List units")
    for field in units.REQUIRED_TEXT_FIELDS:
        listing.add_argument(f"--{field}", action="append", default=[], help=f"Filter by {field}")
    listing.add_argument("--filter", action="append", default=[], help="Filter by field=value")
    get = commands.add_parser("get", help="Get a unit by UUID")
    activate = commands.add_parser("activate", help="Activate an inactive unit")
    deactivate = commands.add_parser("deactivate", help="Deactivate an active unit")
    for command in (get, activate, deactivate):
        command.add_argument("uuid")

    ledger = resources.add_parser("ledger", help="Inspect available cluster capabilities")
    commands = ledger.add_subparsers(required=True, dest="command")
    capabilities = commands.add_parser("capabilities", help="List capabilities of active units")
    for command in (create, listing, get, activate, deactivate, capabilities):
        command.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)

    add_module_commands(resources.add_parser("module", help="Manage hardware modules"))
    add_tag_commands(resources.add_parser("tag", help="Manage module metadata"))

    args, extra = parser.parse_known_args(arguments)
    if args.resource == "tag" and args.command == "update":
        raise ForgeError("unknown_command", "Tag update is not supported")
    if extra:
        parser.error(f"unrecognized arguments: {' '.join(extra)}")
    if args.resource != "version" and args.data_dir is None:
        parser.error("the following arguments are required: --data-dir")
    return args


def add_module_commands(parser: argparse.ArgumentParser) -> None:
    commands = parser.add_subparsers(required=True, dest="command")
    create = commands.add_parser("create", help="Create a module from JSON on stdin")
    listing = commands.add_parser("list", help="List modules")
    listing.add_argument("--unit", help="Filter by parent unit UUID")
    listing.add_argument("--filter", action="append", default=[], help="Filter by field=value")
    get = commands.add_parser("get", help="Get a module by UUID")
    flash = commands.add_parser("flash", help="Flash a firmware image onto a module")
    get.add_argument("uuid")
    flash.add_argument("uuid")
    flash.add_argument("--image", required=True, help="Firmware image UUID")
    for command in (create, listing, get, flash):
        command.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)


def add_tag_commands(parser: argparse.ArgumentParser) -> None:
    commands = parser.add_subparsers(required=True, dest="command", metavar="{create,list,get,delete}")
    create = commands.add_parser("create", help="Create a tag from JSON on stdin")
    listing = commands.add_parser("list", help="List tags")
    listing.add_argument("--module", help="Filter by parent module UUID")
    listing.add_argument("--key", help="Filter by tag key")
    get = commands.add_parser("get", help="Get a tag by UUID")
    delete = commands.add_parser("delete", help="Delete a tag by UUID")
    get.add_argument("uuid")
    delete.add_argument("uuid")
    for command in (create, listing, get, delete):
        command.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)
    commands.add_parser("update", add_help=False)


def reject_json_constant(value: str) -> NoReturn:
    raise ValueError(f"{value} is not a JSON value")


def read_json() -> Any:
    try:
        return json.load(sys.stdin.buffer, parse_constant=reject_json_constant)
    except (ValueError, RecursionError) as error:
        raise ForgeError("validation_error", f"Could not parse JSON. {error}") from error


def run(
    args: argparse.Namespace, revision: revisions.Revision
) -> dict[str, Any] | list[dict[str, Any]] | list[str]:
    if args.resource == "allocation":
        return run_allocation(args, revision)
    if args.resource in ("unit", "ledger"):
        return run_inventory(args)
    if args.resource == "module":
        return run_module(args)
    if args.resource == "tag":
        return run_tag(args)

    lookup = storage.get
    if args.command == "get" and BLUEPRINT_UUID.fullmatch(args.identifier) is None:
        revisions.require(revision, (1, 2), "blueprint get-by-name")
        lookup = storage.get_by_name

    blueprint = new_blueprint(read_json()) if args.command == "create" else None
    with closing(storage.connect(args.data_dir)) as connection, connection:
        storage.initialize(connection)
        if blueprint is not None:
            return storage.create(connection, blueprint)
        if args.command == "list":
            return storage.list_all(connection)
        if args.command == "get":
            return lookup(connection, args.identifier)
        if args.names is not None:
            return storage.delete_names(connection, args.names.split(","))
        return storage.delete(connection, args.uuid)


def run_allocation(
    args: argparse.Namespace, revision: revisions.Revision
) -> dict[str, Any] | list[dict[str, Any]]:
    name = allocations.blueprint_name(read_json()) if args.command == "create" else None
    show_tenant = revision >= allocations.TENANT_ID_REVISION
    with closing(storage.connect(args.data_dir)) as connection, connection:
        allocations.initialize(connection)
        if name is not None:
            storage.initialize(connection)
            return allocations.create(connection, storage.get_by_name(connection, name))
        if args.command == "list":
            return allocations.list_all(connection, args.assignment, args.status, show_tenant)
        if args.command == "bind":
            return allocations.bind(connection, read_json(), revision)
        if args.command == "delete":
            if args.ids is not None:
                return allocations.delete_ids(connection, args.ids.split(","))
            return allocations.delete_assignment(connection, args.assignment)
        return allocations.get(connection, args.uuid, show_tenant)


def run_inventory(args: argparse.Namespace) -> dict[str, Any] | list[dict[str, Any]] | list[str]:
    unit = units.new_unit(read_json()) if args.command == "create" else None
    with closing(storage.connect(args.data_dir)) as connection, connection:
        units.initialize(connection)
        if unit is not None:
            return units.create(connection, unit)
        if args.command == "capabilities":
            return units.available_capabilities(connection)
        if args.command in ("activate", "deactivate"):
            return units.transition(
                connection, args.uuid, "active" if args.command == "activate" else "inactive"
            )
        if args.command == "list":
            filters = [
                (field, value)
                for field in units.REQUIRED_TEXT_FIELDS
                for value in getattr(args, field)
            ]
            return units.list_all(connection, filters + units.parse_filters(args.filter))
        return units.get(connection, args.uuid)


def run_module(args: argparse.Namespace) -> dict[str, Any] | list[dict[str, Any]]:
    with closing(storage.connect(args.data_dir)) as connection, connection:
        units.initialize(connection)
        modules.initialize(connection)
        if args.command == "create":
            return modules.create(connection, read_json())
        if args.command == "list":
            filters = units.parse_filters(args.filter)
            if args.unit is not None:
                filters.append(("unit_uuid", args.unit))
            return modules.list_all(connection, filters)
        if args.command == "flash":
            return modules.flash(connection, args.uuid, args.image)
        return modules.get(connection, args.uuid)


def run_tag(args: argparse.Namespace) -> dict[str, Any] | list[dict[str, str]]:
    with closing(storage.connect(args.data_dir)) as connection, connection:
        modules.initialize(connection)
        tags.initialize(connection)
        if args.command == "create":
            return tags.create(connection, read_json())
        if args.command == "list":
            return tags.list_all(connection, args.module, args.key)
        if args.command == "delete":
            return tags.delete(connection, args.uuid)
        return tags.get(connection, args.uuid)


def main() -> int:
    # Resource counts and capacities have no specified upper limit.
    sys.set_int_max_str_digits(0)
    revision = revisions.MIN_REVISION
    try:
        revision, arguments = revisions.negotiate(sys.argv[1:])
        args = parse_args(arguments)
        if args.resource == "version":
            print(json.dumps({
                "max_revision": revisions.format_revision(revisions.MAX_REVISION),
                "min_revision": revisions.format_revision(revisions.MIN_REVISION),
            }))
            return 0
        result = run(args, revision)
        if isinstance(result, list):
            key = "capabilities" if args.resource == "ledger" else f"{args.resource}s"
            result = {key: result}
    except ForgeError as error:
        result = {"error": error.category, "detail": str(error)}
    except (OSError, sqlite3.Error) as error:
        result = {"error": "validation_error", "detail": str(error)}
    print(json.dumps({**result, "revision": revisions.format_revision(revision)}))
    return int("error" in result)


if __name__ == "__main__":
    sys.exit(main())
