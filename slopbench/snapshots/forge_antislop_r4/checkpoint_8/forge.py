"""Manage hardware requirement blueprints, allocations, units, modules, and tags."""

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import NoReturn

from forge_config import authorize_blueprint, load_config, validate_plugins
from forge_database import initialize_schema, schema_version
from forge_errors import ForgeError
from forge_metadata import ModuleStore, TagStore
from forge_readiness import check_readiness
from forge_revision import (
    BLUEPRINT_NAME_REVISION,
    MAX_REVISION,
    MIN_REVISION,
    TENANT_ID_REVISION,
    Revision,
    format_revision,
    parse_revision,
    require_revision,
)
from forge_store import AllocationStore, BlueprintStore, UnitStore
from forge_validation import (
    LOWERCASE_UUID,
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


def build_parser(global_options: argparse.ArgumentParser) -> argparse.ArgumentParser:
    parser = JSONArgumentParser(description=__doc__, allow_abbrev=False, parents=[global_options])
    parser.add_argument("--data-dir", type=Path, help="directory for Forge state")
    resources = parser.add_subparsers(dest="resource", required=True)
    resources.add_parser("version", help="show the supported revision range")
    blueprint = resources.add_parser("blueprint", help="manage blueprints")
    commands = blueprint.add_subparsers(dest="command", required=True)
    commands.add_parser("create", help="create a blueprint from JSON on stdin")
    commands.add_parser("list", help="list all blueprints")
    commands.add_parser("get", help="get a blueprint by UUID or name").add_argument("identifier")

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

    check = resources.add_parser("check", help="check operational configuration")
    commands = check.add_subparsers(dest="command", required=True)
    commands.add_parser("readiness", help="check whether Forge is ready")

    schema = resources.add_parser("schema", help="manage the store schema")
    commands = schema.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="initialize the store schema")
    commands.add_parser("version", help="report the current schema version")
    commands.add_parser("upgrade", help="upgrade the store schema to the head")
    return parser


def run_command(args: argparse.Namespace) -> dict:
    if args.resource == "check":
        return check_readiness(args.rules_file)
    if args.resource == "blueprint" and args.command in {"create", "delete"}:
        authorize_blueprint(f"blueprint:{args.command}", args.scope, args.role, args.rules_file)
    if args.data_dir is None:
        raise ForgeError("validation_error", "--data-dir is required")
    if args.resource == "schema":
        if args.command == "init":
            return initialize_schema(args.data_dir)
        return schema_version(args.data_dir, upgrade=args.command == "upgrade")
    if args.resource == "allocation":
        return run_allocation_command(args)
    if args.resource == "unit":
        return run_unit_command(args)
    if args.resource == "module":
        return run_module_command(args)
    if args.resource == "tag":
        return run_tag_command(args)
    if args.resource == "ledger":
        return {"capabilities": UnitStore(args.data_dir).list_capabilities()}

    store = BlueprintStore(args.data_dir)
    match args.command:
        case "create":
            name, requirements = read_blueprint()
            return store.create(name, requirements)
        case "list":
            return {"blueprints": store.list_blueprints()}
        case "get":
            by_name = LOWERCASE_UUID.fullmatch(args.identifier) is None
            if by_name:
                require_revision(args.revision, BLUEPRINT_NAME_REVISION, "blueprint get-by-name")
            return store.get(args.identifier, by_name=by_name)
        case "delete":
            if args.names is not None:
                return {"deleted": store.delete_names(args.names.split(","))}
            return {"deleted": store.delete(args.uuid)}
        case _:
            raise ForgeError("validation_error", f"Unknown command: {args.command}")


def run_allocation_command(args: argparse.Namespace) -> dict:
    store = AllocationStore(args.data_dir)
    match args.command:
        case "create":
            return {"allocations": store.create(read_allocation_blueprint_name())}
        case "list":
            return {
                "allocations": store.list_allocations(
                    args.assignment, args.status, include_tenant=args.revision >= TENANT_ID_REVISION
                )
            }
        case "get":
            return store.get(args.uuid, include_tenant=args.revision >= TENANT_ID_REVISION)
        case "bind":
            store.bind(*read_allocation_binding(args.revision))
            return {"status": "accepted"}
        case "delete":
            if args.assignment is not None:
                return {"deleted": store.delete_assignment(args.assignment)}
            return {"deleted": store.delete_ids(args.ids.split(","))}
        case _:
            raise ForgeError("validation_error", f"Unknown command: {args.command}")


def run_unit_command(args: argparse.Namespace) -> dict:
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
            return {"units": store.list_units(filters)}
        case "get":
            return store.get(args.uuid)
        case "activate":
            return store.transition(args.uuid, "inactive", "active")
        case "deactivate":
            return store.transition(args.uuid, "active", "inactive")
        case _:
            raise ForgeError("validation_error", f"Unknown command: {args.command}")


def run_module_command(args: argparse.Namespace) -> dict:
    store = ModuleStore(args.data_dir)
    match args.command:
        case "create":
            return store.create(*read_module())
        case "list":
            filters = parse_filters(args.filter)
            filters.extend(("unit_uuid", unit_uuid) for unit_uuid in args.unit)
            return {"modules": store.list_modules(filters)}
        case "get":
            return store.get(args.uuid)
        case "flash":
            return store.flash(args.uuid, validate_image(args.image))
        case _:
            raise ForgeError("validation_error", f"Unknown command: {args.command}")


def run_tag_command(args: argparse.Namespace) -> dict:
    store = TagStore(args.data_dir)
    match args.command:
        case "create":
            return store.create(*read_tag())
        case "list":
            return {"tags": store.list_tags(args.module, args.key)}
        case "get":
            return store.get(args.uuid)
        case "delete":
            return {"deleted": store.delete(args.uuid)}
        case _:
            raise ForgeError("unknown_command", f"Unknown command: {args.command}")


def main() -> int:
    # Blueprint counts and unit capacities have no specified upper bound.
    sys.set_int_max_str_digits(0)
    revision: Revision | None = None
    config_options = argparse.ArgumentParser(add_help=False, allow_abbrev=False, exit_on_error=False)
    config_options.add_argument("--config", type=Path, help="YAML configuration file")
    global_options = argparse.ArgumentParser(
        add_help=False, allow_abbrev=False, exit_on_error=False, parents=[config_options]
    )
    global_options.add_argument("--rules-file", type=Path, help="YAML access rules file")
    global_options.add_argument("--role", help="caller's assigned role")
    global_options.add_argument("--scope", default="project", help="authorization scope (project or system)")
    global_options.add_argument(
        "--revision",
        action="append",
        type=parse_revision,
        metavar="REVISION",
        help=f"behavior revision as <major>.<minor> or latest (default: {format_revision(MIN_REVISION)})",
    )
    try:
        startup, command_line = config_options.parse_known_args()
        config = load_config(startup.config)
        if config.enabled_plugins:
            data_options = argparse.ArgumentParser(add_help=False, allow_abbrev=False, exit_on_error=False)
            data_options.add_argument("--data-dir", type=Path)
            data, _ = data_options.parse_known_args(command_line)
            validate_plugins(config.enabled_plugins, data.data_dir)

        # Negotiate before parsing the command so its argument errors use the requested revision.
        revision = MIN_REVISION
        options, command_line = global_options.parse_known_args(command_line)
        if options.revision:
            revision = options.revision[-1]
        if options.scope not in {"project", "system"}:
            raise ForgeError("validation_error", f"Unrecognized scope: {options.scope!r}")
        parser = build_parser(global_options)
        args, extras = parser.parse_known_args(command_line, namespace=options)
        if args.resource == "tag" and args.command == "update":
            raise ForgeError("unknown_command", "Unknown command: tag update")
        if extras:
            parser.error(f"unrecognized arguments: {' '.join(extras)}")
        if args.resource == "version":
            print(json.dumps({
                "max_revision": format_revision(MAX_REVISION),
                "min_revision": format_revision(MIN_REVISION),
            }))
            return 0
        args.revision = revision
        if args.rules_file is None:
            args.rules_file = config.rules_file
        result = {"revision": format_revision(revision), **run_command(args)}
    except argparse.ArgumentError as exc:
        print(json.dumps({
            "revision": format_revision(MIN_REVISION),
            "error": "parse_error",
            "detail": str(exc),
        }))
        return 1
    except ForgeError as exc:
        error = {}
        if revision is not None:
            error["revision"] = format_revision(revision)
        print(json.dumps({**error, "error": exc.category, "detail": exc.detail}))
        return 1
    except (OSError, sqlite3.Error) as exc:
        print(json.dumps({
            "revision": format_revision(revision or MIN_REVISION),
            "error": "validation_error",
            "detail": f"Storage or input error: {exc}",
        }))
        return 1
    print(json.dumps(result))
    return int(args.resource == "check" and result["status"] == "fail")


if __name__ == "__main__":
    sys.exit(main())
