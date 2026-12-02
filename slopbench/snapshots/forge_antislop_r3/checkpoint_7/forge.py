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
from forge_modules import ModuleRecord, ModuleStore
from forge_revisions import (
    MAX_REVISION,
    MIN_REVISION,
    RevisionParser,
    require_revision,
    supports_revision,
)
from forge_store import BlueprintStore
from forge_tags import TagStore
from forge_units import UnitStore
from forge_validation import (
    LOWERCASE_UUID,
    UNIT_TEXT_FIELDS,
    read_allocation_binding,
    read_allocation_blueprint_name,
    read_blueprint,
    read_filters,
    read_module,
    read_tag,
    read_unit,
)


COLLECTION_KEYS = {
    "blueprint": "blueprints",
    "allocation": "allocations",
    "unit": "units",
    "module": "modules",
    "tag": "tags",
    "ledger": "capabilities",
}


class ForgeParser(argparse.ArgumentParser):
    """Report invalid invocations through the JSON error handler."""

    def error(self, message: str) -> None:
        raise ForgeError("validation_error", message)


def add_module_and_tag_commands(resources: argparse._SubParsersAction) -> None:
    module = resources.add_parser("module", help="Manage hardware modules")
    commands = module.add_subparsers(dest="command", required=True)
    commands.add_parser("create", help="Create a module from JSON on stdin")
    listing = commands.add_parser("list", help="List modules")
    listing.add_argument("--unit", action="append", default=[], help="Filter by unit UUID")
    listing.add_argument("--filter", action="append", default=[], help="Filter by key=value")
    commands.add_parser("get", help="Get a module by UUID").add_argument("uuid")
    flash = commands.add_parser("flash", help="Flash a module with a firmware image")
    flash.add_argument("uuid")
    flash.add_argument("--image", required=True, help="Firmware image UUID")

    tag = resources.add_parser("tag", help="Manage module tags")
    commands = tag.add_subparsers(dest="command", required=True, metavar="{create,list,get,delete}")
    commands.add_parser("create", help="Create a tag from JSON on stdin")
    listing = commands.add_parser("list", help="List tags")
    listing.add_argument("--module", help="Filter by module UUID")
    listing.add_argument("--key", help="Filter by tag key")
    commands.add_parser("get", help="Get a tag by UUID").add_argument("uuid")
    commands.add_parser("delete", help="Delete a tag by UUID").add_argument("uuid")
    commands.add_parser("update", add_help=False)


def parse_args(argv: list[str], revision_parser: RevisionParser) -> argparse.Namespace:
    parser = ForgeParser(
        description="Manage hardware blueprints, allocations, units, modules, and tags.",
        parents=[revision_parser],
    )
    parser.add_argument("--data-dir", type=Path, help="Persistent data directory")
    resources = parser.add_subparsers(dest="resource", required=True)
    resources.add_parser("version", help="Show the supported revision range")
    blueprint = resources.add_parser("blueprint", help="Manage blueprints")
    commands = blueprint.add_subparsers(dest="command", required=True)
    commands.add_parser("create", help="Create a blueprint from JSON on stdin")
    commands.add_parser("list", help="List all blueprints")
    commands.add_parser("get", help="Get a blueprint by UUID or name").add_argument("identifier")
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
    bind = commands.add_parser("bind", help="Bind or unbind allocations from JSON on stdin")
    delete = commands.add_parser("delete", help="Delete allocations by assignment or UUIDs")
    selector = delete.add_mutually_exclusive_group(required=True)
    selector.add_argument("--assignment", help="Assignment ID")
    selector.add_argument("--ids", help="Comma-separated allocation UUIDs")
    for command in (bind, delete):
        command.add_argument(
            "--data-dir", type=Path, default=argparse.SUPPRESS, help="Persistent data directory"
        )

    unit = resources.add_parser("unit", help="Manage hardware units")
    commands = unit.add_subparsers(dest="command", required=True)
    commands.add_parser("create", help="Create a unit from JSON on stdin")
    listing = commands.add_parser("list", help="List units")
    for field in UNIT_TEXT_FIELDS:
        listing.add_argument(f"--{field}", action="append", default=[], help=f"Filter by {field}")
    listing.add_argument("--filter", action="append", default=[], help="Filter by key=value")
    commands.add_parser("get", help="Get a unit by UUID").add_argument("uuid")
    commands.add_parser("activate", help="Activate a unit by UUID").add_argument("uuid")
    commands.add_parser("deactivate", help="Deactivate a unit by UUID").add_argument("uuid")

    add_module_and_tag_commands(resources)

    ledger = resources.add_parser("ledger", help="Inspect cluster-wide availability")
    commands = ledger.add_subparsers(dest="command", required=True)
    commands.add_parser("capabilities", help="List capabilities contributed by active units")

    args, extras = parser.parse_known_args(argv)
    if args.resource == "tag" and args.command == "update":
        raise ForgeError("unknown_command", "Unknown command: tag update")
    if extras:
        parser.error(f"unrecognized arguments: {' '.join(extras)}")
    if args.resource != "version" and args.data_dir is None:
        parser.error("the following arguments are required: --data-dir")
    return args


def open_database(data_dir: Path) -> sqlite3.Connection:
    data_dir.mkdir(parents=True, exist_ok=True)
    return sqlite3.connect(data_dir / "forge.sqlite3")


def execute(args: argparse.Namespace) -> dict[str, Any] | list[dict[str, Any]] | list[str]:
    if args.resource == "allocation":
        return execute_allocation(args)
    if args.resource == "unit":
        return execute_unit(args)
    if args.resource == "module":
        return execute_module(args)
    if args.resource == "tag":
        return execute_tag(args)
    if args.resource == "ledger":
        with closing(open_database(args.data_dir)) as connection:
            return UnitStore(connection).available_capabilities()
    return execute_blueprint(args)


def execute_blueprint(args: argparse.Namespace) -> dict[str, Any] | list[dict[str, Any]]:
    definition = read_blueprint(sys.stdin) if args.command == "create" else None
    lookup_by_name = args.command == "get" and not LOWERCASE_UUID.fullmatch(args.identifier)
    if lookup_by_name:
        require_revision(args.revision, "1.2", "blueprint get-by-name")
    with closing(open_database(args.data_dir)) as connection:
        store = BlueprintStore(connection)
        if definition is not None:
            return store.create(definition)
        match args.command:
            case "list":
                return store.list_all()
            case "get":
                if lookup_by_name:
                    return store.get_by_name(args.identifier)
                return store.get(args.identifier)
            case "delete":
                if args.names is not None:
                    return {"deleted": store.delete_names(args.names.split(","))}
                return {"deleted": store.delete(args.uuid)}


def execute_allocation(args: argparse.Namespace) -> dict[str, Any] | list[dict[str, Any]]:
    blueprint_name = (
        read_allocation_blueprint_name(sys.stdin) if args.command == "create" else None
    )
    binding = read_allocation_binding(sys.stdin, args.revision) if args.command == "bind" else None
    with closing(open_database(args.data_dir)) as connection:
        store = AllocationStore(connection, show_tenant_id=supports_revision(args.revision, "1.1"))
        if blueprint_name is not None:
            return store.create(blueprint_name)
        if binding is not None:
            store.bind(*binding)
            return {"status": "accepted"}
        match args.command:
            case "list":
                return store.list_all(args.assignment, args.status)
            case "get":
                return store.get(args.uuid)
            case "delete":
                if args.assignment is not None:
                    return {"deleted": store.delete_assignment(args.assignment)}
                return {"deleted": store.delete_ids(args.ids.split(","))}


def execute_unit(args: argparse.Namespace) -> dict[str, Any] | list[dict[str, Any]]:
    definition = read_unit(sys.stdin) if args.command == "create" else None
    filters = read_filters(args.filter, "Unit") if args.command == "list" else []
    with closing(open_database(args.data_dir)) as connection:
        store = UnitStore(connection)
        if definition is not None:
            return store.create(definition)
        match args.command:
            case "get":
                return store.get(args.uuid)
            case "activate":
                return store.transition(args.uuid, "active")
            case "deactivate":
                return store.transition(args.uuid, "inactive")
            case "list":
                filters.extend(
                    (field, value) for field in UNIT_TEXT_FIELDS for value in getattr(args, field)
                )
                return store.list_all(filters)


def execute_module(args: argparse.Namespace) -> ModuleRecord | list[ModuleRecord]:
    definition = read_module(sys.stdin) if args.command == "create" else None
    filters = read_filters(args.filter, "Module") if args.command == "list" else []
    with closing(open_database(args.data_dir)) as connection:
        store = ModuleStore(connection)
        if definition is not None:
            return store.create(*definition)
        match args.command:
            case "get":
                return store.get(args.uuid)
            case "flash":
                return store.flash(args.uuid, args.image)
            case "list":
                filters.extend(("unit_uuid", value) for value in args.unit)
                return store.list_all(filters)


def execute_tag(args: argparse.Namespace) -> dict[str, Any] | list[dict[str, Any]]:
    definition = read_tag(sys.stdin) if args.command == "create" else None
    with closing(open_database(args.data_dir)) as connection:
        store = TagStore(connection)
        if definition is not None:
            return store.create(*definition)
        match args.command:
            case "get":
                return store.get(args.uuid)
            case "list":
                return store.list_all(args.module, args.key)
            case "delete":
                return {"deleted": store.delete(args.uuid)}


def main(argv: list[str] | None = None) -> int:
    # Resource counts and unit capacities have no specified maximum.
    if hasattr(sys, "set_int_max_str_digits"):
        sys.set_int_max_str_digits(0)

    revision = MIN_REVISION
    revision_parser = RevisionParser()
    try:
        revision_args, command_args = revision_parser.parse_known_args(
            sys.argv[1:] if argv is None else argv
        )
        revision = revision_args.revision
        args = parse_args(command_args, revision_parser)
        args.revision = revision
        if args.resource == "version":
            print(json.dumps({"max_revision": MAX_REVISION, "min_revision": MIN_REVISION}))
            return 0
        result = execute(args)
    except ForgeError as error:
        print(json.dumps({"error": error.category, "detail": str(error), "revision": revision}))
        return 1
    except (OSError, sqlite3.Error) as error:
        print(json.dumps({"error": "validation_error", "detail": str(error), "revision": revision}))
        return 1

    if isinstance(result, list):
        result = {COLLECTION_KEYS[args.resource]: result}
    print(json.dumps({**result, "revision": revision}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
