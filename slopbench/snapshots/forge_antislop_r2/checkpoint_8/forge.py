"""Command-line entry point for Forge."""

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from access_control import authorize_blueprint, check_readiness
from allocation_store import AllocationStore
from allocations import Allocation, read_allocation_blueprint_name, read_binding_request
from blueprint_store import BlueprintStore, open_database
from blueprints import Blueprint, read_blueprint
from forge_config import load_configuration, validate_plugins
from forge_input import LOWERCASE_UUID, ForgeError, parse_filters
from module_store import ModuleStore
from modules import Module, read_module, validate_image
from revisions import MAX_REVISION, MIN_REVISION, Revision, negotiate_revision, require_revision
from schema import run_schema
from tag_store import TagStore
from tags import Tag, read_tag
from unit_store import UnitStore
from units import UNIT_NAMED_FILTERS, Unit, read_unit


class ForgeParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ForgeError("validation_error", message)


CONFIG_OPTIONS = ForgeParser(add_help=False, allow_abbrev=False)
CONFIG_OPTIONS.add_argument("--config", type=Path, help="Load configuration from a YAML file.")

POLICY_OPTIONS = ForgeParser(add_help=False, allow_abbrev=False)
POLICY_OPTIONS.add_argument("--rules-file", type=Path, help="Use this access rules file.")
POLICY_OPTIONS.add_argument("--role", help="The caller's assigned role.")
POLICY_OPTIONS.add_argument("--scope", choices=("project", "system"), default="project")

# Plugin validation needs the data directory before the command parser runs.
DATA_DIR_OPTION = ForgeParser(add_help=False, allow_abbrev=False)
DATA_DIR_OPTION.add_argument("--data-dir", type=Path, nargs="?")


def parse_arguments(argv: list[str]) -> argparse.Namespace:
    policy, argv = POLICY_OPTIONS.parse_known_args(argv)
    parser = ForgeParser(
        description="Manage cluster resource blueprints, allocations, units, modules, and tags.",
        epilog=f"Use --revision VALUE to select a revision (default: {MIN_REVISION}).",
        parents=[CONFIG_OPTIONS, POLICY_OPTIONS],
    )
    parser.add_argument("--data-dir", type=Path)
    resources = parser.add_subparsers(dest="resource", required=True)
    resources.add_parser("version", help="Show the supported revision range.")

    check = resources.add_parser("check", help="Check operational configuration.")
    commands = check.add_subparsers(dest="command", required=True)
    commands.add_parser("readiness", help="Check whether Forge is ready.")

    schema = resources.add_parser("schema", help="Manage the data store schema.")
    commands = schema.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="Initialize the data store schema.")
    commands.add_parser("version", help="Show the current schema version.")
    commands.add_parser("upgrade", help="Upgrade the data store schema.")

    blueprint = resources.add_parser("blueprint")
    commands = blueprint.add_subparsers(dest="command", required=True)
    commands.add_parser("create", help="Create a blueprint from JSON on stdin.")
    commands.add_parser("list", help="List all blueprints.")
    commands.add_parser("get", help="Get a blueprint by UUID or name.").add_argument("identifier")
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

    module = resources.add_parser("module")
    commands = module.add_subparsers(dest="command", required=True)
    commands.add_parser("create", help="Create a module from JSON on stdin.")
    listing = commands.add_parser("list", help="List modules.")
    listing.add_argument("--unit", action="append", default=[], help="Filter by unit UUID.")
    listing.add_argument("--filter", action="append", default=[], metavar="KEY=VALUE")
    commands.add_parser("get", help="Get a module by UUID.").add_argument("uuid")
    flash = commands.add_parser("flash", help="Flash a module with a known firmware image.")
    flash.add_argument("uuid")
    flash.add_argument("--image", required=True)

    tag = resources.add_parser("tag")
    commands = tag.add_subparsers(dest="command", required=True, metavar="{create,list,get,delete}")
    commands.add_parser("create", help="Create a tag from JSON on stdin.")
    listing = commands.add_parser("list", help="List tags.")
    listing.add_argument("--module", help="Filter by module UUID.")
    listing.add_argument("--key", help="Filter by tag key.")
    commands.add_parser("get", help="Get a tag by UUID.").add_argument("uuid")
    commands.add_parser("delete", help="Delete a tag by UUID.").add_argument("uuid")
    # Recognize the command name so it gets the same error regardless of its arguments.
    commands.add_parser("update", add_help=False)

    ledger = resources.add_parser("ledger")
    commands = ledger.add_subparsers(dest="command", required=True)
    commands.add_parser("capabilities", help="List capabilities available across active units.")

    args, extra = parser.parse_known_args(argv, namespace=policy)
    if args.resource == "tag" and args.command == "update":
        raise ForgeError("unknown_command", "Unknown command: tag update")
    if extra:
        parser.error(f"unrecognized arguments: {' '.join(extra)}")
    if args.resource not in ("version", "check") and args.data_dir is None:
        parser.error("the following arguments are required: --data-dir")
    return args


def run_blueprint(
    args: argparse.Namespace, revision: Revision
) -> Blueprint | list[Blueprint] | dict[str, int]:
    lookup_by_name = args.command == "get" and not LOWERCASE_UUID.fullmatch(args.identifier)
    if lookup_by_name:
        require_revision(revision, Revision.V1_2, "blueprint get-by-name")

    data = read_blueprint(sys.stdin.buffer) if args.command == "create" else None
    with closing(open_database(args.data_dir)) as connection:
        store = BlueprintStore(connection)
        if data is not None:
            return store.create(data)
        if args.command == "list":
            return store.list_all()
        if args.command == "get":
            if lookup_by_name:
                return store.get_by_name(args.identifier)
            return store.get(args.identifier)
        count = (
            store.delete_names(args.names.split(","))
            if args.names is not None
            else store.delete(args.uuid)
        )
        return {"deleted": count}


def run_allocation(
    args: argparse.Namespace, revision: Revision
) -> Allocation | list[Allocation] | dict[str, str | int]:
    name = (
        read_allocation_blueprint_name(sys.stdin.buffer) if args.command == "create" else None
    )
    binding = read_binding_request(sys.stdin.buffer, revision) if args.command == "bind" else None
    include_tenant = revision >= Revision.V1_1
    with closing(open_database(args.data_dir)) as connection:
        store = AllocationStore(connection)
        if name is not None:
            return store.create(name)
        if binding is not None:
            store.bind(binding)
            return {"status": "accepted"}
        if args.command == "list":
            return store.list_all(
                assignment=args.assignment, status=args.status, include_tenant=include_tenant
            )
        if args.command == "delete":
            count = (
                store.delete_ids(args.ids.split(","))
                if args.ids is not None
                else store.delete_assignment(args.assignment)
            )
            return {"deleted": count}
        return store.get(args.uuid, include_tenant=include_tenant)


def run_unit(args: argparse.Namespace) -> Unit | list[Unit]:
    data = read_unit(sys.stdin.buffer) if args.command == "create" else None
    filters = []
    if args.command == "list":
        filters = parse_filters(args.filter, "Unit")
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


def run_module(args: argparse.Namespace) -> Module | list[Module]:
    data = read_module(sys.stdin.buffer) if args.command == "create" else None
    image = validate_image(args.image) if args.command == "flash" else None
    filters = []
    if args.command == "list":
        filters = parse_filters(args.filter, "Module")
        filters.extend(("unit_uuid", unit_uuid) for unit_uuid in args.unit)

    with closing(open_database(args.data_dir)) as connection:
        store = ModuleStore(connection)
        if data is not None:
            return store.create(data)
        if image is not None:
            return store.flash(args.uuid, image)
        if args.command == "list":
            return store.list_all(filters)
        return store.get(args.uuid)


def run_tag(args: argparse.Namespace) -> Tag | list[Tag] | dict[str, int]:
    data = read_tag(sys.stdin.buffer) if args.command == "create" else None
    with closing(open_database(args.data_dir)) as connection:
        store = TagStore(connection)
        if data is not None:
            return store.create(data)
        if args.command == "list":
            return store.list_all(module_uuid=args.module, key=args.key)
        if args.command == "delete":
            return {"deleted": store.delete(args.uuid)}
        return store.get(args.uuid)


def main() -> int:
    try:
        options, argv = CONFIG_OPTIONS.parse_known_args(sys.argv[1:])
        configuration = load_configuration(options.config)
        if configuration.enabled_plugins:
            options, _ = DATA_DIR_OPTION.parse_known_args(argv)
            validate_plugins(configuration.enabled_plugins, options.data_dir)
    except ForgeError as error:
        print(json.dumps({"error": error.category, "detail": str(error)}))
        return 1
    except OSError as error:
        print(json.dumps({"error": "configuration_error", "detail": str(error)}))
        return 1

    revision = MIN_REVISION
    exit_code = 0
    try:
        revision, argv = negotiate_revision(argv)
        args = parse_arguments(argv)
        if args.resource == "version":
            print(json.dumps({"max_revision": str(MAX_REVISION), "min_revision": str(MIN_REVISION)}))
            return 0

        handlers = {
            "unit": run_unit,
            "module": run_module,
            "tag": run_tag,
            "ledger": run_ledger,
        }
        rules_file = args.rules_file or configuration.rules_file
        if args.resource == "blueprint":
            authorize_blueprint(args.command, args.scope, args.role, rules_file)
            result = run_blueprint(args, revision)
        elif args.resource == "allocation":
            result = run_allocation(args, revision)
        elif args.resource == "check":
            result = check_readiness(rules_file)
            exit_code = 1 if result["status"] == "fail" else 0
        elif args.resource == "schema":
            result = run_schema(args.command, args.data_dir)
        else:
            result = handlers[args.resource](args)
    except ForgeError as error:
        response = {"error": error.category, "detail": str(error)}
    except (OSError, sqlite3.Error) as error:
        response = {"error": "validation_error", "detail": str(error)}
    else:
        if isinstance(result, list):
            key = "capabilities" if args.resource == "ledger" else f"{args.resource}s"
            envelope = {key: result}
        else:
            envelope = result
        print(json.dumps({**envelope, "revision": str(revision)}))
        return exit_code

    print(json.dumps({**response, "revision": str(revision)}))
    return 1


if __name__ == "__main__":
    # Resource counts and unit capacities have no upper bound.
    sys.set_int_max_str_digits(0)
    sys.exit(main())
