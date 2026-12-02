"""Command-line interface for Forge (Python 3.11+)."""

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from allocation import read_allocation_binding, read_allocation_blueprint_name
from allocation_store import open_allocation_store
from blueprint import read_blueprint
from blueprint_store import open_store
from forge_access import authorize_blueprint, check_rules_file
from forge_config import load_configuration
from forge_input import ForgeError, LOWERCASE_UUID, parse_filters
from forge_revision import MAX_REVISION, MIN_REVISION, Revision, negotiate_revision
from forge_schema import init_schema, schema_version, upgrade_schema
from module import read_module
from module_store import open_module_store
from tag import read_tag
from tag_store import open_tag_store
from unit import read_unit
from unit_store import open_unit_store


class ArgumentParser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, add_help=False, allow_abbrev=False, **kwargs)

    def error(self, message: str) -> None:
        raise ForgeError("validation_error", message)


def parse_args(argv: list[str]) -> argparse.Namespace:
    global_options = ArgumentParser()
    global_options.add_argument("--rules-file", type=Path)
    global_options.add_argument("--role")
    global_options.add_argument("--scope", choices=("project", "system"), default="project")
    options, argv = global_options.parse_known_args(argv)

    parser = ArgumentParser(description="Manage blueprints, allocations, and hardware inventory.")
    parser.add_argument("--data-dir", type=Path)

    resources = parser.add_subparsers(dest="resource", required=True)
    resources.add_parser("version")

    blueprint = resources.add_parser("blueprint")
    blueprint.set_defaults(run=run_blueprint_command)
    commands = blueprint.add_subparsers(dest="command", required=True)
    commands.add_parser("create")
    commands.add_parser("list")
    commands.add_parser("get").add_argument("identifier")

    delete = commands.add_parser("delete")
    target = delete.add_mutually_exclusive_group(required=True)
    target.add_argument("uuid", nargs="?")
    target.add_argument("--names")

    allocation = resources.add_parser("allocation")
    allocation.set_defaults(run=run_allocation_command)
    commands = allocation.add_subparsers(dest="command", required=True)
    commands.add_parser("create")
    listing = commands.add_parser("list")
    listing.add_argument("--assignment")
    listing.add_argument("--status")
    commands.add_parser("get").add_argument("uuid")
    bind = commands.add_parser("bind")
    delete = commands.add_parser("delete")
    for command in (bind, delete):
        command.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)
    target = delete.add_mutually_exclusive_group(required=True)
    target.add_argument("--assignment")
    target.add_argument("--ids")

    unit = resources.add_parser("unit")
    unit.set_defaults(run=run_unit_command)
    commands = unit.add_subparsers(dest="command", required=True)
    commands.add_parser("create")
    listing = commands.add_parser("list")
    for flag in ("category", "manufacturer", "host", "filter"):
        listing.add_argument(f"--{flag}", action="append", default=[])
    for command in ("get", "activate", "deactivate"):
        commands.add_parser(command).add_argument("uuid")

    module = resources.add_parser("module")
    module.set_defaults(run=run_module_command)
    commands = module.add_subparsers(dest="command", required=True)
    commands.add_parser("create")
    listing = commands.add_parser("list")
    listing.add_argument("--unit")
    listing.add_argument("--filter", action="append", default=[])
    commands.add_parser("get").add_argument("uuid")
    flash = commands.add_parser("flash")
    flash.add_argument("uuid")
    flash.add_argument("--image", required=True)

    tag = resources.add_parser("tag")
    tag.set_defaults(run=run_tag_command)
    commands = tag.add_subparsers(dest="command", required=True)
    commands.add_parser("create")
    listing = commands.add_parser("list")
    listing.add_argument("--module")
    listing.add_argument("--key")
    for command in ("get", "delete"):
        commands.add_parser(command).add_argument("uuid")
    commands.add_parser("update")

    ledger = resources.add_parser("ledger")
    commands = ledger.add_subparsers(required=True)
    commands.add_parser("capabilities").set_defaults(run=run_ledger_capabilities)

    check = resources.add_parser("check")
    commands = check.add_subparsers(required=True)
    readiness = commands.add_parser("readiness")
    readiness.set_defaults(run=run_readiness)
    readiness.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)

    schema = resources.add_parser("schema")
    commands = schema.add_subparsers(required=True)
    for command, operation in (
        ("init", init_schema), ("version", schema_version), ("upgrade", upgrade_schema)
    ):
        lifecycle = commands.add_parser(command)
        lifecycle.set_defaults(run=run_schema_command, operation=operation)
        lifecycle.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)

    args, extra = parser.parse_known_args(argv, namespace=options)
    if args.resource == "tag" and args.command == "update":
        raise ForgeError("unknown_command", "Unknown command 'tag update'")
    if extra:
        parser.error(f"unrecognized arguments: {' '.join(extra)}")
    if args.resource not in {"version", "check"} and args.data_dir is None:
        parser.error("the following arguments are required: --data-dir")
    return args


def run_blueprint_command(args: argparse.Namespace):
    if args.command in {"create", "delete"}:
        authorize_blueprint(args.command, args.scope, args.role, args.rules_file)

    if args.command == "create":
        name, requirement_sets = read_blueprint(sys.stdin.buffer)
        with open_store(args.data_dir) as store:
            return store.create(name, requirement_sets)

    if args.command == "get" and not LOWERCASE_UUID.fullmatch(args.identifier):
        args.revision.require(Revision.V1_2, "blueprint get-by-name")
        with open_store(args.data_dir) as store:
            return store.get_by_name(args.identifier)

    with open_store(args.data_dir) as store:
        match args.command:
            case "list":
                return {"blueprints": store.list_blueprints()}
            case "get":
                return store.get(args.identifier)
            case "delete":
                if args.names is not None:
                    return {"deleted": store.delete_names(args.names.split(","))}
                store.delete(args.uuid)
                return {"deleted": 1}


def run_allocation_command(args: argparse.Namespace):
    if args.command == "create":
        blueprint_name = read_allocation_blueprint_name(sys.stdin.buffer)
        with open_allocation_store(args.data_dir) as store:
            return {"allocations": store.create(blueprint_name)}

    if args.command == "bind":
        assignment_id, operations, tenant_id = read_allocation_binding(sys.stdin.buffer, args.revision)
        with open_allocation_store(args.data_dir) as store:
            store.bind(assignment_id, operations, tenant_id)
        return {"status": "accepted"}

    include_tenant = args.revision >= Revision.V1_1
    with open_allocation_store(args.data_dir) as store:
        match args.command:
            case "list":
                return {"allocations": store.list_allocations(
                    args.assignment, args.status, include_tenant=include_tenant
                )}
            case "get":
                return store.get(args.uuid, include_tenant=include_tenant)
            case "delete":
                if args.assignment is not None:
                    return {"deleted": store.delete_assignment(args.assignment)}
                return {"deleted": store.delete_ids(args.ids.split(","))}


def run_unit_command(args: argparse.Namespace):
    if args.command == "create":
        fields = read_unit(sys.stdin.buffer)
        with open_unit_store(args.data_dir) as store:
            return store.create(fields)

    if args.command == "list":
        filters = parse_filters(args.filter)
        filters.extend(("category", value) for value in args.category)
        filters.extend(("manufacturer", value) for value in args.manufacturer)
        filters.extend(("host", value) for value in args.host)
        with open_unit_store(args.data_dir) as store:
            return {"units": store.list_units(filters)}

    with open_unit_store(args.data_dir) as store:
        match args.command:
            case "get":
                return store.get(args.uuid)
            case "activate":
                return store.transition(args.uuid, "inactive", "active")
            case "deactivate":
                return store.transition(args.uuid, "active", "inactive")


def run_module_command(args: argparse.Namespace):
    if args.command == "create":
        fields = read_module(sys.stdin.buffer)
        with open_module_store(args.data_dir) as store:
            return store.create(fields)

    if args.command == "list":
        filters = parse_filters(args.filter)
        if args.unit is not None:
            filters.append(("unit_uuid", args.unit))
        with open_module_store(args.data_dir) as store:
            return {"modules": store.list_modules(filters)}

    with open_module_store(args.data_dir) as store:
        match args.command:
            case "get":
                return store.get(args.uuid)
            case "flash":
                return store.flash(args.uuid, args.image)


def run_tag_command(args: argparse.Namespace):
    if args.command == "create":
        fields = read_tag(sys.stdin.buffer)
        with open_tag_store(args.data_dir) as store:
            return store.create(fields)

    with open_tag_store(args.data_dir) as store:
        match args.command:
            case "list":
                return {"tags": store.list_tags(args.module, args.key)}
            case "get":
                return store.get(args.uuid)
            case "delete":
                store.delete(args.uuid)
                return {"deleted": 1}


def run_ledger_capabilities(args: argparse.Namespace) -> dict[str, list[str]]:
    with open_unit_store(args.data_dir) as store:
        return {"capabilities": store.active_capabilities()}


def run_readiness(args: argparse.Namespace) -> dict[str, object]:
    passed, detail = check_rules_file(args.rules_file)
    status = "pass" if passed else "fail"
    return {"status": status, "checks": [
        {"detail": detail, "name": "rules_file_format", "result": status},
    ]}


def run_schema_command(args: argparse.Namespace) -> dict[str, str]:
    return args.operation(args.data_dir)


def load_startup_options(argv: list[str]) -> tuple[Path | None, list[str]]:
    # Configuration is validated before revision negotiation, including on commands
    # that do not use plugins.
    parser = ArgumentParser()
    parser.add_argument("--config", type=Path)
    options, remaining = parser.parse_known_args(argv)
    if options.config is None:
        return None, remaining
    parser = ArgumentParser()
    parser.add_argument("--data-dir", type=Path)
    data_options, _ = parser.parse_known_args(remaining)
    return load_configuration(options.config, data_options.data_dir), remaining


def main() -> int:
    # The blueprint format places no digit limit on resource counts.
    sys.set_int_max_str_digits(0)
    revision = None
    try:
        configured_rules_file, argv = load_startup_options(sys.argv[1:])
        revision = MIN_REVISION
        revision, argv = negotiate_revision(argv)
        args = parse_args(argv)
        args.revision = revision
        if args.rules_file is None:
            args.rules_file = configured_rules_file
        if args.resource == "version":
            result = {"max_revision": str(MAX_REVISION), "min_revision": str(MIN_REVISION)}
        else:
            result = {"revision": str(revision), **args.run(args)}
    except ForgeError as error:
        result = {"error": error.category, "detail": error.detail}
    except (OSError, sqlite3.Error) as error:
        result = {
            "error": "validation_error",
            "detail": f"Unable to complete the operation ({error})",
        }
    else:
        print(json.dumps(result))
        return int(args.resource == "check" and result["status"] == "fail")

    if revision is not None:
        result = {"revision": str(revision), **result}
    print(json.dumps(result))
    return 1


if __name__ == "__main__":
    sys.exit(main())
